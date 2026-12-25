"""Shared provider download queueing and completion event dispatch."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import DownloadCompleted, event_bus
from dunamodmanager.core.models import ProviderModReference


def queue_provider_download(
    dl: Any,
    *,
    db: DatabaseManager,
    download_dir: Path,
    game_domain: str,
    mod_uid: str,
    file_id: str,
    download_url: str,
    title: str,
    expected_filename: str | None,
    reference: ProviderModReference,
    is_premium: bool = True,
    on_progress: Callable[[Any], None] | None = None,
    on_complete: Callable[[Any], None] | None = None,
    on_error: Callable[[Any], None] | None = None,
    on_queued: Callable[[], None] | None = None,
    on_after_publish: Callable[[Any], None] | None = None,
    on_accepted: Callable[[Any], None] | None = None,
) -> Any:
    """Queue a provider download and publish DownloadCompleted on completion."""
    with db.get_connection() as conn:
        has_prior_archive = (
            conn.execute(
                "SELECT 1 FROM downloaded_archives WHERE game_id = ? AND mod_uid = ? "
                "AND file_id != ? AND COALESCE(status, 'Completed') = 'Completed' LIMIT 1",
                (game_domain, mod_uid, file_id),
            ).fetchone()
            is not None
        )
        has_prior_local = (
            conn.execute(
                "SELECT 1 FROM local_files WHERE game_id = ? AND mod_uid = ? LIMIT 1",
                (game_domain, mod_uid),
            ).fetchone()
            is not None
        )
    is_update = has_prior_archive or has_prior_local

    def handle_complete(job: Any) -> None:
        if not job.file_path:
            return
        event_bus.publish(
            DownloadCompleted(
                game_domain=game_domain,
                mod_uid=mod_uid,
                file_id=file_id,
                file_name=job.file_path.name,
                file_path=job.file_path,
                title=title,
                is_update=is_update,
                deferred_information=job.deferred_information,
            )
        )
        if on_after_publish:
            on_after_publish(job)
        if on_complete:
            on_complete(job)

    def handle_progress(job: Any) -> None:
        if on_progress:
            on_progress(job)

    def handle_error(job: Any) -> None:
        if on_error:
            on_error(job.error_msg)

    admission = {"on_accepted": on_accepted} if on_accepted is not None else {}
    job = dl.queue_download(
        game_domain,
        mod_uid,
        file_id,
        download_url,
        title=title,
        expected_filename=expected_filename,
        on_progress=handle_progress,
        on_complete=handle_complete,
        on_error=handle_error,
        is_premium=is_premium,
        reference=reference,
        database=db,
        download_dir=download_dir,
        **admission,
    )
    if on_queued:
        on_queued()
    return job
