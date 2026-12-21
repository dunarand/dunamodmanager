import logging
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import SplitResult
from uuid import uuid4

import requests
from requests.structures import CaseInsensitiveDict

from dunamodmanager.core.api.transport import retry_after_seconds
from dunamodmanager.core.archive import sanitize_archive
from dunamodmanager.core.archive_publication import publish_archive, validate_archive_filename
from dunamodmanager.core.config import config, trim_memory
from dunamodmanager.core.constants import USER_AGENT
from dunamodmanager.core.constants.network import (
    DOWNLOAD_STREAM_TIMEOUT,
    PREMIUM_DOWNLOAD_CHUNK_SIZE,
    STANDARD_DOWNLOAD_CHUNK_SIZE,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.download_destination import (
    resolve_download_redirect,
    validate_download_destination,
)
from dunamodmanager.core.download_resume import (
    lock_partial,
    open_partial,
    read_resume_metadata,
    strong_etag,
    url_identity,
)
from dunamodmanager.core.events import DownloadQueueChanged, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain, normalize_mod_uid
from dunamodmanager.core.services.logging.sanitizing import sanitize_text
from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

_DOWNLOAD_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_DOWNLOAD_REDIRECTS = 10


class GameDownloadInProgressError(RuntimeError):
    """The game's download queue and its configuration are in conflicting use."""

    def __init__(self, game_domain: str = "", message: str | None = None) -> None:
        self.game_domain = game_domain
        if message is None:
            message = (
                f"Downloads are currently blocked for game '{game_domain}'"
                if game_domain
                else "Downloads are currently blocked for this game"
            )
        super().__init__(message)


@dataclass
class DownloadJob:
    game_domain: str
    mod_uid: str
    file_id: str
    url: str
    title: str = ""
    status: DownloadStatus | str = DownloadStatus.QUEUED
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bytes_per_sec: float = 0.0
    file_path: Path | None = None
    part_file_path: Path | None = None
    expected_filename: str | None = None
    error_msg: str = ""
    timestamp: int = 0
    start_time: float = 0.0
    end_time: float = 0.0
    pause_time: float = 0.0
    total_paused_time: float = 0.0
    paused: bool = False
    cancelled: bool = False
    is_premium: bool = False
    reference: ProviderModReference | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _part_metadata_path: Path | None = field(default=None, init=False, repr=False)
    _partial_id: str = field(default_factory=lambda: uuid4().hex, init=False, repr=False)

    # Callbacks
    on_progress: Callable[["DownloadJob"], None] | None = None
    on_complete: Callable[["DownloadJob"], None] | None = None
    on_error: Callable[["DownloadJob"], None] | None = None
    on_accepted: Callable[["DownloadJob"], None] | None = None
    deferred_information: bool = False
    database: DatabaseManager | None = field(default=None, repr=False)
    download_dir: Path | None = None

    def __post_init__(self) -> None:
        self.game_domain = normalize_game_domain(self.game_domain)
        self.mod_uid = normalize_mod_uid(self.mod_uid)
        if self.reference is not None and self.reference.game_domain != self.game_domain:
            raise ValueError("Download reference belongs to a different game")

    @property
    def source(self) -> ModSourceType:
        return self.reference.source if self.reference else ModSourceType.OFFSITE

    @property
    def request_id(self) -> str:
        """Stable identity for this transfer, including retries of the same job."""
        return self._partial_id

    @property
    def provider_mod_id(self) -> str | None:
        return self.reference.provider_mod_id if self.reference else None

    @property
    def elapsed_seconds(self) -> float:
        if self.start_time <= 0:
            return 0.0
        if self.end_time > 0:
            ref_time = self.end_time
        elif self.status == DownloadStatus.PAUSED and self.pause_time > 0:
            ref_time = self.pause_time
        else:
            ref_time = time.time()
        return max(0.0, ref_time - self.start_time - self.total_paused_time)


class DownloadManager:
    """Manages downloading files with pause, resume, queue, and limits."""

    def __init__(
        self,
        max_concurrent: int = 3,
        max_retries: int = 3,
        retry_delay: float = 1.0,
    ) -> None:
        self.max_concurrent = max_concurrent
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.jobs: list[DownloadJob] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._workers: dict[int, tuple[threading.Thread, threading.Event]] = {}
        self._admitting_jobs: dict[int, str] = {}
        self._targets: dict[Path, int] = {}
        self._blocked_games: set[str] = set()

        # Background worker thread to process queue
        self._worker_thread = threading.Thread(target=self._process_queue, daemon=True)
        self._worker_thread.start()

        from dunamodmanager.core.dev import dev_harness

        if dev_harness.fake_downloads:
            dev_harness.inject_fake_downloads(self)

    def _sleep_with_cancel_check(self, delay: float, job: DownloadJob) -> None:
        """Sleep for up to delay seconds, waking early if the job is cancelled/paused or stopped."""
        if delay <= 0.0 or job.cancelled or job.paused or self._stop_event.is_set():
            return
        job.cancel_event.wait(timeout=delay)

    def get_jobs(self) -> list[DownloadJob]:
        with self._lock:
            return list(self.jobs)

    def is_game_blocked(self, game_domain: str) -> bool:
        """Return whether downloads are currently blocked for the given game."""
        normalized = normalize_game_domain(game_domain)
        with self._lock:
            return normalized in self._blocked_games

    def purge_game_jobs(self, game_domain: str) -> int:
        """Remove non-active download jobs for a game and return the count removed."""
        normalized = normalize_game_domain(game_domain)
        removed = 0
        with self._lock:
            remaining: list[DownloadJob] = []
            for job in self.jobs:
                is_active = (
                    id(job) in self._workers
                    or id(job) in self._admitting_jobs
                    or job.status
                    in (
                        DownloadStatus.QUEUED,
                        DownloadStatus.DOWNLOADING,
                        DownloadStatus.PAUSED,
                    )
                )
                if job.game_domain == normalized and not is_active:
                    self._clear_callbacks(job)
                    removed += 1
                else:
                    remaining.append(job)
            self.jobs = remaining
        if removed:
            event_bus.publish(DownloadQueueChanged())
        return removed

    @contextmanager
    def block_game_downloads(self, game_domain: str) -> Iterator[None]:
        """Reserve an idle game's downloads while its files or records are removed."""
        game_domain = normalize_game_domain(game_domain)
        with self._lock:
            busy = any(
                job.game_domain == game_domain
                and (
                    id(job) in self._workers
                    or job.status
                    in (
                        DownloadStatus.QUEUED,
                        DownloadStatus.DOWNLOADING,
                        DownloadStatus.PAUSED,
                    )
                )
                for job in self.jobs
            )
            if (
                busy
                or game_domain in self._blocked_games
                or game_domain in self._admitting_jobs.values()
            ):
                raise GameDownloadInProgressError(game_domain)
            self._blocked_games.add(game_domain)
        try:
            yield
        finally:
            with self._lock:
                self._blocked_games.remove(game_domain)

    def remove_job(self, mod_uid: str, file_id: str, game_domain: str | None = None) -> None:
        """Remove a job from the active jobs list."""
        callbacks: list[tuple[DownloadJob, Callable[[DownloadJob], None]]] = []
        with self._lock:
            remaining = []
            for job in self.jobs:
                if (
                    str(job.mod_uid) == str(mod_uid)
                    and str(job.file_id) == str(file_id)
                    and (game_domain is None or str(job.game_domain) == str(game_domain))
                ):
                    if job.status != DownloadStatus.COMPLETED:
                        job.cancel_event.set()
                        job.cancelled = True
                        if worker := self._workers.get(id(job)):
                            worker[1].set()
                        if job.status not in (
                            DownloadStatus.ERROR,
                            DownloadStatus.CANCELLED,
                        ):
                            job.status = DownloadStatus.CANCELLED
                        if job.on_progress is not None:
                            callbacks.append((job, job.on_progress))
                    self._clear_callbacks(job)
                else:
                    remaining.append(job)
            self.jobs = remaining
        for job, on_progress in callbacks:
            try:
                on_progress(job)
            except Exception:
                logger.debug("Progress callback failed during job removal", exc_info=True)

    @staticmethod
    def _clear_callbacks(job: DownloadJob) -> None:
        job.on_progress = job.on_complete = job.on_error = None
        job.on_accepted = None

    def _discard_cancelled_partial(self, job: DownloadJob, *, locked: bool = False) -> None:
        part_path = job.part_file_path
        if part_path is None:
            return
        metadata_path = job._part_metadata_path or part_path.with_name(part_path.name + ".json")
        if self._targets.get(part_path) not in (None, id(job)):
            return
        try:
            with ExitStack() as stack:
                if not locked and not stack.enter_context(lock_partial(part_path)):
                    return
                if read_resume_metadata(metadata_path).get("partial_id") == job._partial_id:
                    self._discard_partial(part_path, metadata_path)
        except (OSError, ValueError) as error:
            logger.warning("Failed removing cancelled download data at %s: %s", part_path, error)

    @staticmethod
    def _discard_partial(part_path: Path, metadata_path: Path) -> None:
        try:
            part_path.unlink(missing_ok=True)
        finally:
            metadata_path.unlink(missing_ok=True)

    @staticmethod
    def _prepare_resume(
        job: DownloadJob, part_path: Path, metadata_path: Path, url_digest: str
    ) -> tuple[int, dict]:
        candidate = read_resume_metadata(metadata_path)
        legacy = "url" in candidate
        owner = [job.game_domain, job.mod_uid, job.file_id]
        if legacy:
            matches = candidate.get("url") == job.url
        else:
            matches = candidate.get("url_sha256") == url_digest and candidate.get("owner") == owner
        etag = strong_etag(candidate.get("etag"))
        total = candidate.get("total")
        representation = url_digest if legacy else candidate.get("representation_sha256")
        if (
            matches
            and etag is not None
            and isinstance(representation, str)
            and re.fullmatch(r"[0-9a-f]{64}", representation)
            and (total is None or type(total) is int and total >= 0)
            and part_path.is_file()
        ):
            resume_bytes = part_path.stat().st_size
            if resume_bytes > 0 and (total is None or resume_bytes < total):
                metadata = {
                    "url_sha256": url_digest,
                    "representation_sha256": representation,
                    "owner": owner,
                    "partial_id": job._partial_id,
                    "etag": etag,
                    "total": total,
                }
                if candidate != metadata:
                    try:
                        atomic_write_json(metadata_path, metadata)
                    except OSError:
                        if legacy:
                            metadata_path.unlink(missing_ok=True)
                        raise
                return resume_bytes, metadata

        if legacy or (not candidate and metadata_path.exists()):
            # Scrub legacy URLs even if the next request fails before streaming.
            metadata_path.unlink(missing_ok=True)
        return 0, {}

    def _release_worker(self, job: DownloadJob, owned_paths: set[Path]) -> None:
        for path in owned_paths:
            self._targets.pop(path, None)
        self._workers.pop(id(job), None)

    def pause_job(self, mod_uid: str, file_id: str, game_domain: str | None = None) -> None:
        """Pause an active or queued download job."""
        callbacks: list[tuple[DownloadJob, Callable[[DownloadJob], None]]] = []
        with self._lock:
            for job in self.jobs:
                if (
                    str(job.mod_uid) == str(mod_uid)
                    and str(job.file_id) == str(file_id)
                    and (game_domain is None or str(job.game_domain) == str(game_domain))
                    and job.status in (DownloadStatus.DOWNLOADING, DownloadStatus.QUEUED)
                ):
                    job.paused = True
                    if worker := self._workers.get(id(job)):
                        worker[1].set()
                    job.cancel_event.set()
                    job.status = DownloadStatus.PAUSED
                    job.speed_bytes_per_sec = 0.0
                    if job.start_time > 0 and not job.pause_time:
                        job.pause_time = time.time()
                    if job.on_progress:
                        callbacks.append((job, job.on_progress))
                    break
        for job, on_progress in callbacks:
            on_progress(job)

    def resume_job(self, mod_uid: str, file_id: str, game_domain: str | None = None) -> None:
        """Resume a paused or errored download job."""
        callbacks: list[tuple[DownloadJob, Callable[[DownloadJob], None]]] = []
        resumed_from_error: DownloadJob | None = None
        with self._lock:
            for job in self.jobs:
                if (
                    str(job.mod_uid) == str(mod_uid)
                    and str(job.file_id) == str(file_id)
                    and (game_domain is None or str(job.game_domain) == str(game_domain))
                    and job.status in (DownloadStatus.PAUSED, DownloadStatus.ERROR)
                ):
                    if job.game_domain in self._blocked_games:
                        raise GameDownloadInProgressError(job.game_domain)
                    if job.status == DownloadStatus.ERROR:
                        resumed_from_error = job
                    job.paused = False
                    job.cancelled = False
                    if id(job) not in self._workers:
                        job.cancel_event.clear()
                    job.status = DownloadStatus.QUEUED
                    job.error_msg = ""
                    job.end_time = 0.0
                    if job.pause_time > 0:
                        job.total_paused_time += max(0.0, time.time() - job.pause_time)
                        job.pause_time = 0.0
                    if job.on_progress:
                        callbacks.append((job, job.on_progress))
                    break
        if resumed_from_error is not None:
            self._clear_terminal_archive_status(resumed_from_error)
        for job, on_progress in callbacks:
            on_progress(job)

    def pause_all(self) -> None:
        """Pause all active and queued downloads."""
        callbacks: list[tuple[DownloadJob, Callable[[DownloadJob], None]]] = []
        with self._lock:
            now = time.time()
            for job in self.jobs:
                if job.status in (DownloadStatus.DOWNLOADING, DownloadStatus.QUEUED):
                    job.paused = True
                    if worker := self._workers.get(id(job)):
                        worker[1].set()
                    job.cancel_event.set()
                    job.status = DownloadStatus.PAUSED
                    job.speed_bytes_per_sec = 0.0
                    if job.start_time > 0 and not job.pause_time:
                        job.pause_time = now
                    if job.on_progress:
                        callbacks.append((job, job.on_progress))
        for job, on_progress in callbacks:
            on_progress(job)

    def resume_all(self) -> None:
        """Resume all paused downloads."""
        callbacks: list[tuple[DownloadJob, Callable[[DownloadJob], None]]] = []
        with self._lock:
            now = time.time()
            for job in self.jobs:
                if (
                    job.status == DownloadStatus.PAUSED
                    and job.game_domain not in self._blocked_games
                ):
                    job.paused = False
                    job.cancelled = False
                    if id(job) not in self._workers:
                        job.cancel_event.clear()
                    job.status = DownloadStatus.QUEUED
                    job.error_msg = ""
                    if job.pause_time > 0:
                        job.total_paused_time += max(0.0, now - job.pause_time)
                        job.pause_time = 0.0
                    if job.on_progress:
                        callbacks.append((job, job.on_progress))
        for job, on_progress in callbacks:
            on_progress(job)

    def refresh_active_downloads(self) -> None:
        """Pause and resume active downloads preserving queue priority."""
        with self._lock:
            for job in self.jobs:
                if job.status == DownloadStatus.DOWNLOADING:
                    job.paused = True
                    if worker := self._workers.get(id(job)):
                        worker[1].set()
                    job.cancel_event.set()
                    job.status = DownloadStatus.QUEUED
                    job.speed_bytes_per_sec = 0.0

    def cancel_job(self, mod_uid: str, file_id: str, game_domain: str | None = None) -> None:
        """Mark a download job as cancelled."""
        cancelled_job: DownloadJob | None = None
        on_progress: Callable[[DownloadJob], None] | None = None
        with self._lock:
            for job in self.jobs:
                if (
                    str(job.mod_uid) == str(mod_uid)
                    and str(job.file_id) == str(file_id)
                    and (game_domain is None or str(job.game_domain) == str(game_domain))
                    and job.status not in (DownloadStatus.COMPLETED, DownloadStatus.CANCELLED)
                ):
                    job.cancelled = True
                    job.cancel_event.set()
                    if worker := self._workers.get(id(job)):
                        worker[1].set()
                    if (
                        job.status
                        in (DownloadStatus.PAUSED, DownloadStatus.QUEUED, DownloadStatus.ERROR)
                        and id(job) not in self._workers
                    ):
                        self._discard_cancelled_partial(job)
                        job.status = DownloadStatus.CANCELLED
                        job.error_msg = "Cancelled by user"
                        job.speed_bytes_per_sec = 0.0
                        cancelled_job = job
                        on_progress = job.on_progress
                    break
        if cancelled_job is not None:
            self._persist_job_status(cancelled_job, DownloadStatus.CANCELLED)
            if on_progress:
                on_progress(cancelled_job)

    @staticmethod
    @contextmanager
    def _job_database(job: DownloadJob) -> Iterator[DatabaseManager]:
        if job.database is not None:
            yield job.database
        else:
            with closing(DatabaseManager(config.db_path)) as db:
                yield db

    @staticmethod
    def _persist_job_status(
        job: DownloadJob, status: DownloadStatus | str, filename: str | None = None
    ) -> None:
        """Write download history without constructing the application's service graph."""
        status_str = str(status)
        try:
            with DownloadManager._job_database(job) as db:
                db.save_downloaded_archive(
                    game_id=job.game_domain,
                    mod_uid=job.mod_uid,
                    file_id=job.file_id,
                    file_name=filename or job.expected_filename or f"{job.mod_uid}_{job.file_id}",
                    file_size=job.downloaded_bytes,
                    md5_hash="",
                    status=status_str,
                )
        except Exception:
            logger.exception(
                "Failed persisting %s status for download %s/%s",
                status_str,
                job.mod_uid,
                job.file_id,
            )

    @staticmethod
    def _clear_terminal_archive_status(job: DownloadJob) -> None:
        """Clear stale Cancelled/Error archive history once a file is actively queued."""
        if job.database is None:
            return
        try:
            with job.database.get_connection() as conn:
                conn.execute(
                    "DELETE FROM downloaded_archives "
                    "WHERE game_id = ? AND mod_uid = ? AND file_id = ? "
                    "AND status IN ('Cancelled', 'Error')",
                    (job.game_domain, job.mod_uid, job.file_id),
                )
        except Exception:
            logger.debug(
                "Failed clearing stale archive status for %s/%s",
                job.mod_uid,
                job.file_id,
                exc_info=True,
            )

    def _commit_retry_locked(self, job: DownloadJob) -> None:
        job.status = DownloadStatus.QUEUED
        job.error_msg = ""
        job.cancelled = False
        job.paused = False
        job.end_time = 0.0
        job.cancel_event.clear()
        if job not in self.jobs:
            self.jobs.append(job)

    def retry_job(self, job: DownloadJob) -> None:
        """Reset an Error or Cancelled job and put it back in the queue."""
        on_accepted: Callable[[DownloadJob], None] | None = None
        on_progress: Callable[[DownloadJob], None] | None = None
        previous_status: DownloadStatus | str | None = None
        committed = False
        with self._lock:
            if job.game_domain in self._blocked_games:
                raise GameDownloadInProgressError(job.game_domain)
            if (
                job.status in (DownloadStatus.ERROR, DownloadStatus.CANCELLED)
                and id(job) not in self._workers
                and id(job) not in self._admitting_jobs
            ):
                previous_status = job.status
                on_accepted = job.on_accepted
                on_progress = job.on_progress
                if on_accepted is not None:
                    self._admitting_jobs[id(job)] = job.game_domain
                else:
                    self._commit_retry_locked(job)
                    committed = True
        if on_accepted is not None:
            try:
                on_accepted(job)
                with self._lock:
                    if job.game_domain in self._blocked_games:
                        raise GameDownloadInProgressError(job.game_domain)
                    if (
                        job.status == previous_status
                        and id(job) not in self._workers
                        and job.on_accepted is on_accepted
                    ):
                        self._commit_retry_locked(job)
                        committed = True
            finally:
                with self._lock:
                    self._admitting_jobs.pop(id(job), None)
            if not committed and on_progress is not None and job.cancelled:
                try:
                    on_progress(job)
                except Exception:
                    logger.debug(
                        "Progress callback failed cleaning up cancelled retry", exc_info=True
                    )
        if committed:
            self._clear_terminal_archive_status(job)
        event_bus.publish(DownloadQueueChanged())

    def get_total_speed(self) -> float:
        """Return aggregate download speed in bytes per second."""
        with self._lock:
            return sum(
                j.speed_bytes_per_sec for j in self.jobs if j.status == DownloadStatus.DOWNLOADING
            )

    def queue_download(
        self,
        game_domain: str,
        mod_uid: str,
        file_id: str,
        url: str,
        title: str = "",
        expected_filename: str | None = None,
        on_progress: Callable[[DownloadJob], None] | None = None,
        on_complete: Callable[[DownloadJob], None] | None = None,
        on_error: Callable[[DownloadJob], None] | None = None,
        is_premium: bool = False,
        reference: ProviderModReference | None = None,
        *,
        database: DatabaseManager | None = None,
        download_dir: Path | None = None,
        on_accepted: Callable[[DownloadJob], None] | None = None,
    ) -> DownloadJob:
        job = DownloadJob(
            game_domain=game_domain,
            mod_uid=mod_uid,
            reference=reference,
            file_id=file_id,
            url=url,
            title=title,
            expected_filename=expected_filename,
            on_progress=on_progress,
            on_complete=on_complete,
            on_error=on_error,
            on_accepted=on_accepted,
            is_premium=is_premium,
            database=database,
            download_dir=download_dir,
        )
        with self._lock:
            if job.game_domain in self._blocked_games:
                raise GameDownloadInProgressError(job.game_domain)
            if on_accepted is not None:
                self._admitting_jobs[id(job)] = job.game_domain
            else:
                self.jobs.append(job)
        if on_accepted is not None:
            try:
                on_accepted(job)
                with self._lock:
                    if job.game_domain in self._blocked_games:
                        raise GameDownloadInProgressError(job.game_domain)
                    self.jobs.append(job)
            finally:
                with self._lock:
                    self._admitting_jobs.pop(id(job), None)
        self._clear_terminal_archive_status(job)
        event_bus.publish(DownloadQueueChanged())
        return job

    def _process_queue(self) -> None:
        while not self._stop_event.wait(timeout=1.0):
            with self._lock:
                if self._stop_event.is_set():
                    return
                active_count = len(self._workers)

                # Start new jobs if we are below limit
                for job in self.jobs:
                    if active_count >= self.max_concurrent:
                        break
                    if (
                        job.status == DownloadStatus.QUEUED
                        and not job.paused
                        and id(job) not in self._workers
                        and job.game_domain not in self._blocked_games
                    ):
                        job.status = DownloadStatus.DOWNLOADING
                        active_count += 1
                        worker = threading.Thread(
                            target=self._download_worker,
                            args=(job,),
                            daemon=True,
                        )
                        self._workers[id(job)] = (worker, threading.Event())
                        worker.start()

    def stop(self, timeout: float = 1.0) -> None:
        """Stop background worker thread and wait for it to join."""
        self._stop_event.set()
        with self._lock:
            for job in self.jobs:
                job.cancel_event.set()
            for _, event in self._workers.values():
                event.set()
        if self._worker_thread is not threading.current_thread() and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)
        with self._lock:
            workers = list(self._workers.values())
            for _, event in workers:
                event.set()
        deadline = time.monotonic() + timeout
        for thread, _ in workers:
            if thread is not threading.current_thread() and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def shutdown(self, timeout: float = 1.0) -> None:
        """Alias for stop."""
        self.stop(timeout=timeout)

    def reset(self) -> None:
        """Cancel and clear all download jobs and reset state."""
        callbacks: list[tuple[DownloadJob, Callable[[DownloadJob], None]]] = []
        with self._lock:
            for job in self.jobs:
                job.cancel_event.set()
                job.cancelled = True
                if worker := self._workers.get(id(job)):
                    worker[1].set()
                if job.status not in (
                    DownloadStatus.COMPLETED,
                    DownloadStatus.ERROR,
                    DownloadStatus.CANCELLED,
                ):
                    job.status = DownloadStatus.CANCELLED
                if id(job) not in self._workers and job.status != DownloadStatus.COMPLETED:
                    self._discard_cancelled_partial(job)
                if job.status != DownloadStatus.COMPLETED and job.on_progress is not None:
                    callbacks.append((job, job.on_progress))
                self._clear_callbacks(job)
            self.jobs.clear()
        for job, on_progress in callbacks:
            try:
                on_progress(job)
            except Exception:
                logger.debug("Progress callback failed during downloader reset", exc_info=True)

    def _open_download(
        self,
        job: DownloadJob,
        initial: SplitResult,
        headers: dict[str, str],
        interrupt: threading.Event,
    ) -> requests.Response:
        url = initial.geturl()
        # Never send fixture traffic through a proxy configured for external requests.
        proxies = {"http://127.0.0.1": ""} if initial.scheme == "http" else None
        for redirect_count in range(_MAX_DOWNLOAD_REDIRECTS + 1):
            if job.cancelled or job.paused or interrupt.is_set() or self._stop_event.is_set():
                raise InterruptedError("Download interrupted")
            validate_download_destination(url, job.source, initial=initial)
            response = requests.get(
                url,
                stream=True,
                headers=headers,
                timeout=DOWNLOAD_STREAM_TIMEOUT,
                allow_redirects=False,
                proxies=proxies,
            )
            if response.status_code not in _DOWNLOAD_REDIRECT_STATUSES:
                return response
            with response:
                if redirect_count == _MAX_DOWNLOAD_REDIRECTS:
                    break
                location = CaseInsensitiveDict(response.headers).get("Location", "")
                url = resolve_download_redirect(url, location)
        raise ValueError(translate("ui.downloads.errors.too_many_redirects"))

    def _download_worker(self, job: DownloadJob) -> None:
        with self._lock:
            worker = self._workers.get(id(job))
            if worker is not None and worker[0] is not threading.current_thread():
                return
            interrupt = worker[1] if worker else threading.Event()
            self._workers[id(job)] = (threading.current_thread(), interrupt)
            job.cancel_event.clear()
        part_path: Path | None = None
        target_path: Path | None = None
        filename = None
        owned_paths: set[Path] = set()
        stack = ExitStack()
        partial_locked = False
        try:
            if not job.start_time:
                job.start_time = time.time()

            initial = validate_download_destination(job.url, job.source)
            filename = job.expected_filename
            if not filename:
                filename = urllib.parse.unquote(Path(initial.path).name)
            if not filename:
                filename = f"{job.mod_uid}_{job.file_id}_archive.zip"
            validate_archive_filename(filename)

            download_dir = (
                job.download_dir or config.get_game_download_dir(job.game_domain)
            ).resolve()
            download_dir.mkdir(parents=True, exist_ok=True)

            target_path = download_dir / filename
            part_path = download_dir / f"{filename}.part"
            metadata_path = download_dir / f"{filename}.part.json"
            candidate_paths = {target_path, part_path, metadata_path}
            if any(path.is_symlink() for path in candidate_paths):
                raise ValueError("Download paths must not be symbolic links")
            with self._lock:
                if any(path in self._targets for path in candidate_paths):
                    if job.status == DownloadStatus.DOWNLOADING:
                        job.status = DownloadStatus.QUEUED
                    return
                self._targets.update(dict.fromkeys(candidate_paths, id(job)))
                owned_paths = candidate_paths
            partial_locked = stack.enter_context(lock_partial(part_path))
            if not partial_locked:
                with self._lock:
                    if job.status == DownloadStatus.DOWNLOADING:
                        job.status = DownloadStatus.QUEUED
                return
            job.part_file_path = part_path
            job._part_metadata_path = metadata_path
            url_digest = url_identity(job.url)

            for attempt in range(self.max_retries + 1):
                if job.cancelled or job.paused or interrupt.is_set() or self._stop_event.is_set():
                    break

                resume_bytes, resume_metadata = self._prepare_resume(
                    job, part_path, metadata_path, url_digest
                )

                headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
                if resume_bytes > 0:
                    headers["Range"] = f"bytes={resume_bytes}-"
                    headers["If-Range"] = resume_metadata["etag"]

                try:
                    r = self._open_download(job, initial, headers, interrupt)
                except (requests.exceptions.RequestException, OSError) as conn_err:
                    if attempt < self.max_retries and not job.cancelled and not job.paused:
                        delay = min(self.retry_delay * (2**attempt), 10.0)
                        logger.warning(
                            "Download connection error for mod %s (attempt %d/%d): %s. "
                            "Retrying in %.1fs...",
                            job.mod_uid,
                            attempt + 1,
                            self.max_retries,
                            conn_err,
                            delay,
                        )
                        self._sleep_with_cancel_check(delay, job)
                        continue
                    raise

                with r:
                    if r.status_code == 416:
                        # Range not satisfiable (invalid/expired offset)
                        logger.warning(
                            "HTTP 416 Range Not Satisfiable for mod %s at offset %d; "
                            "resetting partial file.",
                            job.mod_uid,
                            resume_bytes,
                        )
                        if resume_bytes:
                            self._discard_partial(part_path, metadata_path)
                        if attempt < self.max_retries and not job.cancelled and not job.paused:
                            continue
                        r.raise_for_status()

                    if r.status_code == 429 or r.status_code >= 500:
                        if attempt < self.max_retries and not job.cancelled and not job.paused:
                            delay = min(self.retry_delay * (2**attempt), 10.0)
                            if r.status_code in (429, 503):
                                delay = retry_after_seconds(r.headers.get("Retry-After")) or delay
                            logger.warning(
                                "HTTP %d for mod %s (attempt %d/%d). Retrying in %.1fs...",
                                r.status_code,
                                job.mod_uid,
                                attempt + 1,
                                self.max_retries,
                                delay,
                            )
                            self._sleep_with_cancel_check(delay, job)
                            continue
                        r.raise_for_status()

                    r.raise_for_status()
                    if r.status_code not in (200, 206):
                        raise ValueError(
                            "Download response does not contain a complete representation"
                        )

                    is_partial = r.status_code == 206
                    representation = url_identity(r.url or job.url)
                    response_headers = CaseInsensitiveDict(r.headers)
                    total_length = response_headers.get("Content-Length")
                    try:
                        expected_size = int(total_length) if total_length is not None else None
                        if expected_size is not None and expected_size < 0:
                            raise ValueError("Invalid download Content-Length")
                        encoding = response_headers.get("Content-Encoding", "identity")
                        if encoding.lower() != "identity":
                            raise ValueError("Encoded download response cannot be verified")
                        if is_partial:
                            content_range = response_headers.get("Content-Range", "")
                            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
                            if not match or not resume_bytes:
                                raise ValueError("Unverifiable partial download response")
                            start, end, total = map(int, match.groups())
                            if (
                                start != resume_bytes
                                or not start <= end < total
                                or end != total - 1
                                or (expected_size is not None and expected_size != end - start + 1)
                                or response_headers.get("ETag") != resume_metadata.get("etag")
                                or representation != resume_metadata.get("representation_sha256")
                                or resume_metadata.get("total") not in (None, total)
                            ):
                                raise ValueError("Partial download representation or range changed")
                            expected_size = total
                    except ValueError:
                        if not is_partial:
                            raise
                        if resume_bytes:
                            self._discard_partial(part_path, metadata_path)
                        if attempt < self.max_retries:
                            continue
                        raise
                    if not is_partial:
                        resume_bytes = 0

                    job.total_bytes = expected_size or 0

                    job.downloaded_bytes = resume_bytes
                    last_reported_time = time.time()
                    bytes_since_last_report = 0

                    open_mode = "ab" if (is_partial and resume_bytes > 0) else "wb"
                    stream_chunk_size = (
                        PREMIUM_DOWNLOAD_CHUNK_SIZE
                        if job.is_premium
                        else STANDARD_DOWNLOAD_CHUNK_SIZE
                    )

                    stream_interrupted = False
                    stream_err: Exception | None = None
                    metadata = {
                        "url_sha256": url_digest,
                        "representation_sha256": representation,
                        "owner": [job.game_domain, job.mod_uid, job.file_id],
                        "partial_id": job._partial_id,
                        "etag": strong_etag(response_headers.get("ETag")),
                        "total": expected_size,
                    }
                    try:
                        with open(part_path, open_mode, opener=open_partial) as f:
                            # Truncate a replaced representation before its identity is saved.
                            # An open failure must leave the old bytes bound to the old validator.
                            atomic_write_json(metadata_path, metadata)
                            for chunk in r.iter_content(chunk_size=stream_chunk_size):
                                if (
                                    job.cancelled
                                    or job.paused
                                    or interrupt.is_set()
                                    or self._stop_event.is_set()
                                ):
                                    break
                                if chunk:
                                    f.write(chunk)
                                    chunk_len = len(chunk)
                                    job.downloaded_bytes += chunk_len
                                    bytes_since_last_report += chunk_len

                                    now = time.time()
                                    if now - last_reported_time >= 0.5:
                                        elapsed = now - last_reported_time
                                        job.speed_bytes_per_sec = bytes_since_last_report / elapsed
                                        last_reported_time = now
                                        bytes_since_last_report = 0

                                        if job.on_progress:
                                            job.on_progress(job)
                            f.flush()
                            os.fsync(f.fileno())
                    except (requests.exceptions.RequestException, OSError) as err:
                        logger.debug("Download stream interrupted for mod %s: %s", job.mod_uid, err)
                        stream_interrupted = True
                        stream_err = err

                    if stream_interrupted:
                        if attempt < self.max_retries and not job.cancelled and not job.paused:
                            delay = min(self.retry_delay * (2**attempt), 10.0)
                            logger.warning(
                                "Download stream interrupted for mod %s at %d bytes "
                                "(attempt %d/%d): %s. Resuming in %.1fs...",
                                job.mod_uid,
                                job.downloaded_bytes,
                                attempt + 1,
                                self.max_retries,
                                stream_err,
                                delay,
                            )
                            self._sleep_with_cancel_check(delay, job)
                            continue
                        if stream_err and not interrupt.is_set() and not self._stop_event.is_set():
                            raise stream_err

                    with self._lock:
                        if job.cancelled:
                            return
                        if job.paused or interrupt.is_set() or self._stop_event.is_set():
                            if job.status != DownloadStatus.PAUSED:
                                job.status = DownloadStatus.QUEUED
                                job.paused = False
                            job.speed_bytes_per_sec = 0.0
                            if (
                                job.status == DownloadStatus.PAUSED
                                and job.start_time > 0
                                and not job.pause_time
                            ):
                                job.pause_time = time.time()
                            on_progress = job.on_progress
                            interrupted = True
                        else:
                            on_progress = None
                            interrupted = False
                    if interrupted:
                        if on_progress:
                            on_progress(job)
                        return

                    if expected_size is not None and job.downloaded_bytes != expected_size:
                        if is_partial:
                            self._discard_partial(part_path, metadata_path)
                            if attempt < self.max_retries:
                                continue
                        raise ValueError("Download length does not match the response")

                if sanitize_archive(part_path) and metadata["etag"] is not None:
                    metadata["etag"] = None
                    atomic_write_json(metadata_path, metadata)

                def check_interruption() -> None:
                    with self._lock:
                        if (
                            interrupt.is_set()
                            or self._stop_event.is_set()
                            or job.cancelled
                            or job.paused
                        ):
                            raise InterruptedError("Download interrupted before publication")

                # The successful interruption check is the point of no return.
                # SQLite and filesystem I/O stay outside the queue lock.
                check_interruption()
                with self._job_database(job) as db:
                    job.file_path = publish_archive(
                        db,
                        job.game_domain,
                        job.mod_uid,
                        job.file_id,
                        part_path,
                        target_path,
                        before_publish=check_interruption,
                    )
                with self._lock:
                    job.status = DownloadStatus.COMPLETED
                    job.end_time = time.time()
                    if job.pause_time > 0:
                        job.total_paused_time += max(0.0, job.end_time - job.pause_time)
                        job.pause_time = 0.0
                break

        except Exception as e:
            with self._lock:
                if interrupt.is_set() or self._stop_event.is_set() or job.cancelled or job.paused:
                    logger.debug("Interrupted download for mod %s exited with: %s", job.mod_uid, e)
                    return
                logger.error("Download failed: %s", e, exc_info=True)
                job.status = DownloadStatus.ERROR
                job.error_msg = sanitize_text(str(e))
                job.speed_bytes_per_sec = 0.0
                on_progress = job.on_progress
                on_error = job.on_error
            self._persist_job_status(job, DownloadStatus.ERROR)
            if on_progress:
                on_progress(job)
            if on_error:
                on_error(job)
        else:
            if job.status == DownloadStatus.COMPLETED:
                try:
                    self._discard_partial(part_path, metadata_path)
                except OSError as error:
                    logger.warning("Failed removing completed download data: %s", error)
                job.speed_bytes_per_sec = 0.0
                for callback in (job.on_progress, job.on_complete):
                    if callback:
                        try:
                            callback(job)
                        except Exception:
                            logger.exception(
                                "Completed download callback failed for %s", job.mod_uid
                            )
        finally:
            try:
                with self._lock:
                    cancelled = job.cancelled and job.status != DownloadStatus.COMPLETED
                    if cancelled:
                        self._discard_cancelled_partial(job, locked=partial_locked)
                        job.status = DownloadStatus.CANCELLED
                        job.error_msg = "Cancelled by user"
                        job.speed_bytes_per_sec = 0.0
                    elif (interrupt.is_set() or self._stop_event.is_set()) and job.status in (
                        DownloadStatus.DOWNLOADING,
                        DownloadStatus.QUEUED,
                    ):
                        job.status = DownloadStatus.QUEUED
                        job.paused = False
                    elif job.status == DownloadStatus.DOWNLOADING:
                        job.status = DownloadStatus.ERROR
                    if (
                        job.status
                        in (
                            DownloadStatus.COMPLETED,
                            DownloadStatus.CANCELLED,
                            DownloadStatus.ERROR,
                        )
                        and job.end_time == 0.0
                    ):
                        job.end_time = time.time()
                        if job.pause_time > 0:
                            job.total_paused_time += max(0.0, job.end_time - job.pause_time)
                            job.pause_time = 0.0
                    if job.status == DownloadStatus.COMPLETED:
                        self._clear_callbacks(job)
                    if not cancelled:
                        self._release_worker(job, owned_paths)
                if cancelled:
                    try:
                        self._persist_job_status(job, DownloadStatus.CANCELLED, filename)
                        on_progress = job.on_progress
                        if on_progress:
                            on_progress(job)
                    finally:
                        with self._lock:
                            self._release_worker(job, owned_paths)
            finally:
                try:
                    stack.close()
                finally:
                    trim_memory()


downloader = DownloadManager()
