"""Transport-agnostic download progress streaming service and subscriber queue."""

from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.services.logging.sanitizing import sanitize_text

if TYPE_CHECKING:
    from dunamodmanager.core.downloader import DownloadJob, DownloadManager

logger = logging.getLogger(__name__)

DOWNLOAD_STREAM_SCHEMA_VERSION = 1
DEFAULT_SUBSCRIBER_QUEUE_SIZE = 64
_MAX_TRACKED_REVISIONS = 4096

ACTIVE_DOWNLOAD_STATUSES = frozenset(
    {
        DownloadStatus.QUEUED,
        DownloadStatus.DOWNLOADING,
        DownloadStatus.PAUSED,
        str(DownloadStatus.QUEUED),
        str(DownloadStatus.DOWNLOADING),
        str(DownloadStatus.PAUSED),
    }
)

EventKind = Literal["snapshot", "job_updated", "job_removed", "shutdown"]
ObserverCallback = Callable[[str, "DownloadJobSnapshot", int], None]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_optional_domain(game_domain: str | None) -> str | None:
    if game_domain is None:
        return None
    stripped = game_domain.strip()
    if not stripped:
        return None
    return normalize_game_domain(stripped)


@dataclass(frozen=True)
class DownloadJobSnapshot:
    """Immutable, sanitized external representation of a download job."""

    request_id: str
    game_domain: str
    mod_uid: str
    file_id: str
    source: str
    title: str
    filename: str | None
    status: str
    downloaded_bytes: int
    total_bytes: int
    progress: float | None
    speed_bytes_per_sec: float
    elapsed_seconds: float
    eta_seconds: float | None
    error: str | None = None

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_DOWNLOAD_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "game_domain": self.game_domain,
            "mod_uid": self.mod_uid,
            "file_id": self.file_id,
            "source": self.source,
            "title": self.title,
            "filename": self.filename,
            "status": self.status,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "progress": self.progress,
            "speed_bytes_per_sec": self.speed_bytes_per_sec,
            "elapsed_seconds": self.elapsed_seconds,
            "eta_seconds": self.eta_seconds,
            "error": self.error,
        }


def snapshot_from_job(job: DownloadJob) -> DownloadJobSnapshot:
    """Capture an immutable, sanitized snapshot from a DownloadJob."""
    status_str = str(job.status)
    downloaded = max(0, int(job.downloaded_bytes))
    total = max(0, int(job.total_bytes))
    speed = (
        max(0.0, float(job.speed_bytes_per_sec))
        if status_str == DownloadStatus.DOWNLOADING
        else 0.0
    )
    elapsed = max(0.0, float(job.elapsed_seconds))
    progress: float | None = None
    if total > 0:
        progress = min(1.0, max(0.0, downloaded / total))
    eta_seconds: float | None = None
    if status_str == DownloadStatus.DOWNLOADING and total > 0 and speed > 0.0:
        eta_seconds = max(0.0, (total - downloaded) / speed)
    filename = job.file_path.name if job.file_path is not None else job.expected_filename
    error = (
        sanitize_text(job.error_msg)
        if status_str == DownloadStatus.ERROR and job.error_msg
        else None
    )
    return DownloadJobSnapshot(
        request_id=job.request_id,
        game_domain=job.game_domain,
        mod_uid=job.mod_uid,
        file_id=job.file_id,
        source=str(job.source),
        title=job.title,
        filename=filename,
        status=status_str,
        downloaded_bytes=downloaded,
        total_bytes=total,
        progress=progress,
        speed_bytes_per_sec=speed,
        elapsed_seconds=elapsed,
        eta_seconds=eta_seconds,
        error=error,
    )


@dataclass(frozen=True)
class DownloadQueueSummary:
    """Aggregate metrics across active download jobs."""

    active_count: int = 0
    downloading_count: int = 0
    queued_count: int = 0
    paused_count: int = 0
    total_speed_bytes_per_sec: float = 0.0
    total_downloaded_bytes: int = 0
    total_bytes: int = 0
    has_unknown_total: bool = False
    progress: float | None = None
    eta_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_count": self.active_count,
            "downloading_count": self.downloading_count,
            "queued_count": self.queued_count,
            "paused_count": self.paused_count,
            "total_speed_bytes_per_sec": self.total_speed_bytes_per_sec,
            "total_downloaded_bytes": self.total_downloaded_bytes,
            "total_bytes": self.total_bytes,
            "has_unknown_total": self.has_unknown_total,
            "progress": self.progress,
            "eta_seconds": self.eta_seconds,
        }


def summarize_jobs(jobs: Iterable[DownloadJobSnapshot]) -> DownloadQueueSummary:
    """Compute aggregate queue progress and speed from active job snapshots."""
    active_count = 0
    downloading_count = 0
    queued_count = 0
    paused_count = 0
    total_speed = 0.0
    total_downloaded = 0
    total_bytes = 0
    has_unknown_total = False

    for job in jobs:
        if not job.is_active:
            continue
        active_count += 1
        if job.status == DownloadStatus.DOWNLOADING:
            downloading_count += 1
            total_speed += job.speed_bytes_per_sec
        elif job.status == DownloadStatus.QUEUED:
            queued_count += 1
        elif job.status == DownloadStatus.PAUSED:
            paused_count += 1
        total_downloaded += job.downloaded_bytes
        if job.total_bytes <= 0:
            has_unknown_total = True
        else:
            total_bytes += job.total_bytes

    progress: float | None = None
    eta_seconds: float | None = None
    if active_count > 0 and not has_unknown_total and total_bytes > 0:
        progress = min(1.0, max(0.0, total_downloaded / total_bytes))
        if total_speed > 0.0:
            eta_seconds = max(0.0, (total_bytes - total_downloaded) / total_speed)

    return DownloadQueueSummary(
        active_count=active_count,
        downloading_count=downloading_count,
        queued_count=queued_count,
        paused_count=paused_count,
        total_speed_bytes_per_sec=total_speed,
        total_downloaded_bytes=total_downloaded,
        total_bytes=total_bytes,
        has_unknown_total=has_unknown_total,
        progress=progress,
        eta_seconds=eta_seconds,
    )


@dataclass(frozen=True)
class DownloadProgressEvent:
    """Versioned stream envelope emitted to subscribers."""

    event: EventKind
    seq: int
    timestamp: str
    summary: DownloadQueueSummary
    running: bool = True
    jobs: tuple[DownloadJobSnapshot, ...] | None = None
    job: DownloadJobSnapshot | None = None
    request_id: str | None = None
    game_domain: str | None = None
    schema_version: int = DOWNLOAD_STREAM_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "seq": self.seq,
            "timestamp": self.timestamp,
            "event": self.event,
            "running": self.running,
            "summary": self.summary.to_dict(),
        }
        if self.jobs is not None:
            payload["jobs"] = [item.to_dict() for item in self.jobs]
        if self.job is not None:
            payload["job"] = self.job.to_dict()
        if self.request_id is not None:
            payload["request_id"] = self.request_id
        if self.game_domain is not None:
            payload["game_domain"] = self.game_domain
        return payload

    def to_json_line(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, allow_nan=False) + "\n"


def _invoke_wakeups(wakeups: list[Callable[[], None]]) -> None:
    for wakeup in wakeups:
        try:
            wakeup()
        except Exception:
            logger.debug("Download progress subscriber wakeup failed", exc_info=True)


class DownloadProgressSubscription:
    """Bounded, coalescing per-subscriber stream handle."""

    def __init__(
        self,
        service: DownloadProgressService,
        *,
        game_domain: str | None = None,
        max_queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE,
        on_wakeup: Callable[[], None] | None = None,
    ) -> None:
        self._service = service
        self.game_domain = _normalize_optional_domain(game_domain)
        self._max_queue_size = max(1, int(max_queue_size))
        self._on_wakeup = on_wakeup
        self._condition = threading.Condition()
        self._queue: deque[DownloadProgressEvent] = deque()
        self._resync_needed = False
        self._closed = False

    def matches_domain(self, game_domain: str | None) -> bool:
        if self.game_domain is None:
            return True
        return game_domain == self.game_domain

    def enqueue_locked(self, event: DownloadProgressEvent) -> Callable[[], None] | None:
        """Buffer an event under the subscriber lock and return an optional wakeup callback.

        May be called while holding DownloadProgressService._lock (strict lock order:
        service._lock -> subscription._condition). The caller invokes the returned wakeup
        callback after releasing service._lock.
        """
        with self._condition:
            if self._closed:
                return None
            if event.event == "shutdown":
                if len(self._queue) >= self._max_queue_size:
                    self._queue.popleft()
                self._queue.append(event)
                self._closed = True
                self._condition.notify_all()
                return self._on_wakeup
            if self._resync_needed:
                self._condition.notify_all()
                return self._on_wakeup
            if not self._coalesce_progress_locked(event):
                if len(self._queue) >= self._max_queue_size:
                    self._queue.clear()
                    self._resync_needed = True
                else:
                    self._queue.append(event)
            self._condition.notify_all()
            return self._on_wakeup

    def enqueue(self, event: DownloadProgressEvent) -> None:
        wakeup = self.enqueue_locked(event)
        if wakeup is not None:
            _invoke_wakeups([wakeup])

    def _coalesce_progress_locked(self, event: DownloadProgressEvent) -> bool:
        if (
            event.event != "job_updated"
            or event.job is None
            or event.job.status != DownloadStatus.DOWNLOADING
        ):
            return False
        target_id = event.job.request_id
        for index in range(len(self._queue) - 1, -1, -1):
            queued = self._queue[index]
            if (
                queued.event == "job_updated"
                and queued.job is not None
                and queued.job.request_id == target_id
                and queued.job.status == DownloadStatus.DOWNLOADING
            ):
                self._queue[index] = event
                return True
        return False

    def _complete_resync(self) -> DownloadProgressEvent:
        snapshot = self._service.get_snapshot(game_domain=self.game_domain)
        # Discard any older non-shutdown events enqueued before the snapshot seq.
        with self._condition:
            if self._queue:
                self._queue = deque(
                    ev for ev in self._queue if ev.event == "shutdown" or ev.seq > snapshot.seq
                )
        return snapshot

    def pop_nowait(self) -> DownloadProgressEvent | None:
        """Return the next buffered event without blocking, or None if empty."""
        need_resync = False
        with self._condition:
            if self._resync_needed and not self._closed:
                self._resync_needed = False
                need_resync = True
            elif self._queue:
                return self._queue.popleft()
            else:
                return None
        if need_resync:
            return self._complete_resync()
        return None

    def get(self, timeout: float | None = None) -> DownloadProgressEvent | None:
        """Wait for the next event, returning None on timeout or closed empty stream."""
        need_resync = False
        with self._condition:
            if not self._queue and not self._resync_needed and not self._closed:
                self._condition.wait(timeout=timeout)
            if self._resync_needed and not self._closed:
                self._resync_needed = False
                need_resync = True
            elif self._queue:
                return self._queue.popleft()
            else:
                return None
        if need_resync:
            return self._complete_resync()
        return None

    def __iter__(self) -> Iterator[DownloadProgressEvent]:
        while True:
            event = self.get()
            if event is None:
                return
            yield event
            if event.event == "shutdown":
                return

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def close(self) -> None:
        """Unsubscribe and unblock any thread waiting on this subscription."""
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        self._service._unsubscribe(self)

    def __enter__(self) -> DownloadProgressSubscription:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> Literal[False]:
        self.close()
        return False


class DownloadProgressService:
    """Thread-safe publisher that fans out DownloadManager updates to subscribers."""

    def __init__(self, manager: DownloadManager | None = None) -> None:
        self._lock = threading.Lock()
        self._active_jobs: dict[str, DownloadJobSnapshot] = {}
        self._job_revisions: OrderedDict[str, int] = OrderedDict()
        self._subscribers: list[DownloadProgressSubscription] = []
        self._seq = 0
        self._closed = False
        self._unsubscribe_manager: Callable[[], None] | None = None

        if manager is not None:
            self.attach(manager)

    def attach(self, manager: DownloadManager) -> None:
        """Attach to a DownloadManager and atomically seed active jobs."""
        with self._lock:
            if self._closed:
                raise RuntimeError("Cannot attach a closed DownloadProgressService")
            previous = self._unsubscribe_manager
            self._unsubscribe_manager = None
        if previous is not None:
            previous()

        unsub, seeded, seed_revision = manager.register_progress_observer(self._on_manager_event)
        with self._lock:
            if self._closed:
                unsub()
                return
            self._unsubscribe_manager = unsub
            # Only seed jobs that have not already received a newer observer event.
            for snap in seeded:
                if not snap.is_active:
                    continue
                if self._job_revisions.get(snap.request_id, 0) < seed_revision:
                    self._active_jobs[snap.request_id] = snap
                    self._record_revision_locked(snap.request_id, seed_revision)

    def _record_revision_locked(self, request_id: str, revision: int) -> bool:
        """Record a monotonic revision; return False if this update is stale."""
        if revision <= 0:
            return True
        last = self._job_revisions.get(request_id, 0)
        if revision <= last:
            return False
        self._job_revisions[request_id] = revision
        self._job_revisions.move_to_end(request_id)
        while len(self._job_revisions) > _MAX_TRACKED_REVISIONS:
            self._job_revisions.popitem(last=False)
        return True

    def _next_seq_locked(self) -> int:
        self._seq += 1
        return self._seq

    def _filtered_jobs_locked(self, game_domain: str | None) -> tuple[DownloadJobSnapshot, ...]:
        if game_domain is None:
            return tuple(self._active_jobs.values())
        return tuple(job for job in self._active_jobs.values() if job.game_domain == game_domain)

    def get_snapshot(self, *, game_domain: str | None = None) -> DownloadProgressEvent:
        """Build an on-demand snapshot of currently active download jobs."""
        normalized = _normalize_optional_domain(game_domain)
        with self._lock:
            jobs = self._filtered_jobs_locked(normalized)
            seq = self._next_seq_locked()
            running = not self._closed
        return DownloadProgressEvent(
            event="snapshot",
            seq=seq,
            timestamp=_utc_now_iso(),
            running=running,
            summary=summarize_jobs(jobs),
            jobs=jobs,
        )

    def subscribe(
        self,
        *,
        game_domain: str | None = None,
        max_queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE,
        on_wakeup: Callable[[], None] | None = None,
    ) -> DownloadProgressSubscription:
        """Register a subscriber and atomically enqueue an immediate initial snapshot."""
        subscription = DownloadProgressSubscription(
            self,
            game_domain=game_domain,
            max_queue_size=max_queue_size,
            on_wakeup=on_wakeup,
        )
        wakeups: list[Callable[[], None]] = []
        with self._lock:
            jobs = self._filtered_jobs_locked(subscription.game_domain)
            seq = self._next_seq_locked()
            closed = self._closed
            if not closed:
                self._subscribers.append(subscription)
            initial = DownloadProgressEvent(
                event="shutdown" if closed else "snapshot",
                seq=seq,
                timestamp=_utc_now_iso(),
                running=not closed,
                summary=summarize_jobs(() if closed else jobs),
                jobs=() if closed else jobs,
            )
            wakeup = subscription.enqueue_locked(initial)
            if wakeup is not None:
                wakeups.append(wakeup)
        _invoke_wakeups(wakeups)
        return subscription

    def _unsubscribe(self, subscription: DownloadProgressSubscription) -> None:
        with self._lock:
            if subscription in self._subscribers:
                self._subscribers.remove(subscription)

    def _on_manager_event(
        self, event_kind: str, snapshot: DownloadJobSnapshot, revision: int = 0
    ) -> None:
        if event_kind == "job_removed":
            self.publish_job_removed(snapshot.request_id, snapshot.game_domain, revision=revision)
        else:
            self.publish_job_updated(snapshot, revision=revision)

    def publish_job_updated(self, snapshot: DownloadJobSnapshot, *, revision: int = 0) -> None:
        """Record an updated job snapshot and fan out to matching subscribers in seq order."""
        wakeups: list[Callable[[], None]] = []
        now = _utc_now_iso()
        with self._lock:
            if self._closed:
                return
            if not self._record_revision_locked(snapshot.request_id, revision):
                return
            if snapshot.is_active:
                self._active_jobs[snapshot.request_id] = snapshot
            else:
                self._active_jobs.pop(snapshot.request_id, None)
            seq = self._next_seq_locked()
            summaries: dict[str | None, DownloadQueueSummary] = {}
            for sub in self._subscribers:
                if not sub.matches_domain(snapshot.game_domain):
                    continue
                domain_key = sub.game_domain
                summary = summaries.get(domain_key)
                if summary is None:
                    summary = summarize_jobs(self._filtered_jobs_locked(domain_key))
                    summaries[domain_key] = summary
                event = DownloadProgressEvent(
                    event="job_updated",
                    seq=seq,
                    timestamp=now,
                    running=True,
                    summary=summary,
                    job=snapshot,
                )
                wakeup = sub.enqueue_locked(event)
                if wakeup is not None:
                    wakeups.append(wakeup)
        _invoke_wakeups(wakeups)

    def publish_job_removed(
        self, request_id: str, game_domain: str | None = None, *, revision: int = 0
    ) -> None:
        """Remove a job from active tracking and notify matching subscribers in seq order."""
        wakeups: list[Callable[[], None]] = []
        now = _utc_now_iso()
        with self._lock:
            if self._closed:
                return
            if not self._record_revision_locked(request_id, revision):
                return
            previous = self._active_jobs.pop(request_id, None)
            resolved_domain = previous.game_domain if previous is not None else game_domain
            if previous is None and resolved_domain is None:
                return
            seq = self._next_seq_locked()
            summaries: dict[str | None, DownloadQueueSummary] = {}
            for sub in self._subscribers:
                if not sub.matches_domain(resolved_domain):
                    continue
                domain_key = sub.game_domain
                summary = summaries.get(domain_key)
                if summary is None:
                    summary = summarize_jobs(self._filtered_jobs_locked(domain_key))
                    summaries[domain_key] = summary
                event = DownloadProgressEvent(
                    event="job_removed",
                    seq=seq,
                    timestamp=now,
                    running=True,
                    summary=summary,
                    request_id=request_id,
                    game_domain=resolved_domain,
                )
                wakeup = sub.enqueue_locked(event)
                if wakeup is not None:
                    wakeups.append(wakeup)
        _invoke_wakeups(wakeups)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def close(self) -> None:
        """Detach from DownloadManager and atomically enqueue shutdown to all subscribers."""
        now = _utc_now_iso()
        wakeups: list[Callable[[], None]] = []
        with self._lock:
            if self._closed:
                return
            self._closed = True
            unsub = self._unsubscribe_manager
            self._unsubscribe_manager = None
            subscribers = list(self._subscribers)
            self._subscribers.clear()
            self._active_jobs.clear()
            seq = self._next_seq_locked()
            shutdown_event = DownloadProgressEvent(
                event="shutdown",
                seq=seq,
                timestamp=now,
                running=False,
                summary=DownloadQueueSummary(),
                jobs=(),
            )
            for sub in subscribers:
                wakeup = sub.enqueue_locked(shutdown_event)
                if wakeup is not None:
                    wakeups.append(wakeup)
        if unsub is not None:
            unsub()
        _invoke_wakeups(wakeups)
