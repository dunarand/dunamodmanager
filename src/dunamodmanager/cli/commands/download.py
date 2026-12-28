"""Read-only download progress inspection and live streaming CLI commands."""

from __future__ import annotations

import json
import logging
import sys
import time
from argparse import Namespace
from collections.abc import Callable
from pathlib import Path
from typing import Any

from dunamodmanager.cli.output import CommandResult, ExitCode
from dunamodmanager.cli.parser import UsageError
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.services.download_progress_server import (
    fetch_socket_snapshot,
    iter_socket_events,
    offline_snapshot_payload,
)
from dunamodmanager.core.services.download_progress_service import (
    ACTIVE_DOWNLOAD_STATUSES,
    DownloadQueueSummary,
)
from dunamodmanager.core.services.logging.sanitizing import sanitize_text
from dunamodmanager.core.utils.formatting import format_size

_RECONNECT_INTERVAL_SECONDS = 1.0
logger = logging.getLogger(__name__)


def _normalize_filter(game_domain: str | None) -> str | None:
    if game_domain is None:
        return None
    stripped = game_domain.strip()
    if not stripped:
        raise UsageError(translate("cli.inspect.unknown_game"))
    try:
        return normalize_game_domain(stripped)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc


def _summarize_job_dicts(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    active_count = 0
    downloading_count = 0
    queued_count = 0
    paused_count = 0
    total_speed = 0.0
    total_downloaded = 0
    total_bytes = 0
    has_unknown_total = False

    for job in jobs:
        status = str(job.get("status", ""))
        if status not in ACTIVE_DOWNLOAD_STATUSES:
            continue
        active_count += 1
        if status == DownloadStatus.DOWNLOADING:
            downloading_count += 1
            total_speed += max(0.0, float(job.get("speed_bytes_per_sec") or 0.0))
        elif status == DownloadStatus.QUEUED:
            queued_count += 1
        elif status == DownloadStatus.PAUSED:
            paused_count += 1
        downloaded = max(0, int(job.get("downloaded_bytes") or 0))
        total = max(0, int(job.get("total_bytes") or 0))
        total_downloaded += downloaded
        if total <= 0:
            has_unknown_total = True
        else:
            total_bytes += total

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
    ).to_dict()


def _filter_snapshot_frame(frame: dict[str, Any], game_domain: str | None) -> dict[str, Any]:
    if game_domain is None:
        return frame
    jobs = [
        job
        for job in frame.get("jobs", [])
        if isinstance(job, dict) and job.get("game_domain") == game_domain
    ]
    filtered = dict(frame)
    filtered["jobs"] = jobs
    filtered["summary"] = _summarize_job_dicts(jobs)
    return filtered


class _DomainFilterState:
    """Tracks active jobs for a single game domain to recompute filtered summaries."""

    def __init__(self, game_domain: str | None) -> None:
        self.game_domain = game_domain
        self._active: dict[str, dict[str, Any]] = {}

    def apply(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        if self.game_domain is None:
            return frame

        event = frame.get("event")
        if event in ("snapshot", "shutdown", "disconnected"):
            self._active.clear()
            filtered = _filter_snapshot_frame(frame, self.game_domain)
            for job in filtered.get("jobs", []):
                req_id = job.get("request_id")
                if (
                    isinstance(req_id, str)
                    and str(job.get("status", "")) in ACTIVE_DOWNLOAD_STATUSES
                ):
                    self._active[req_id] = job
            return filtered

        if event == "job_updated":
            job = frame.get("job")
            if not isinstance(job, dict) or job.get("game_domain") != self.game_domain:
                return None
            req_id = job.get("request_id")
            if isinstance(req_id, str):
                if str(job.get("status", "")) in ACTIVE_DOWNLOAD_STATUSES:
                    self._active[req_id] = job
                else:
                    self._active.pop(req_id, None)
            updated = dict(frame)
            updated["summary"] = _summarize_job_dicts(list(self._active.values()))
            return updated

        if event == "job_removed":
            if frame.get("game_domain") != self.game_domain:
                return None
            req_id = frame.get("request_id")
            if isinstance(req_id, str):
                self._active.pop(req_id, None)
            updated = dict(frame)
            updated["summary"] = _summarize_job_dicts(list(self._active.values()))
            return updated

        return frame


def _format_human_summary(frame: dict[str, Any]) -> str:
    event = frame.get("event")
    if event == "disconnected":
        return translate("cli.download.disconnected")
    if event == "shutdown":
        return translate("cli.download.shutdown")
    if not frame.get("running", False):
        return translate("cli.download.not_running")

    summary = frame.get("summary") or {}
    active = int(summary.get("active_count", 0))
    if active <= 0:
        return translate("cli.download.idle")

    speed = format_size(int(float(summary.get("total_speed_bytes_per_sec") or 0.0)))
    progress = summary.get("progress")
    kwargs = {
        "active": active,
        "downloading": int(summary.get("downloading_count", 0)),
        "queued": int(summary.get("queued_count", 0)),
        "paused": int(summary.get("paused_count", 0)),
        "speed": speed,
    }
    if isinstance(progress, (int, float)):
        return translate(
            "cli.download.summary_line_progress",
            percent=f"{progress * 100:.1f}",
            **kwargs,
        )
    return translate("cli.download.summary_line", **kwargs)


def _format_status_text(frame: dict[str, Any]) -> str:
    lines = [_format_human_summary(frame)]
    jobs = frame.get("jobs") or []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        raw_title = str(job.get("title") or job.get("filename") or job.get("mod_uid") or "")
        title = sanitize_text(raw_title)
        status = sanitize_text(str(job.get("status", "")))
        game = sanitize_text(str(job.get("game_domain", "")))
        downloaded = format_size(int(job.get("downloaded_bytes") or 0))
        total_raw = int(job.get("total_bytes") or 0)
        total = format_size(total_raw) if total_raw > 0 else "?"
        speed = format_size(int(float(job.get("speed_bytes_per_sec") or 0.0)))
        lines.append(f"  [{status}] ({game}) {title}: {downloaded} / {total} ({speed}/s)")
    return "\n".join(lines)


def handle_status(args: Namespace, *, socket_path: Path | None = None) -> CommandResult:
    """Handle `dmm download status`."""
    game_domain = _normalize_filter(getattr(args, "game", None))
    frame = fetch_socket_snapshot(socket_path=socket_path)
    if frame is None:
        frame = offline_snapshot_payload(event="snapshot")
    else:
        frame = _filter_snapshot_frame(frame, game_domain)
    return CommandResult(data=frame, text=_format_status_text(frame), status=ExitCode.OK)


def _emit_watch_frame(frame: dict[str, Any], *, structured: bool) -> None:
    if structured:
        print(
            json.dumps(frame, ensure_ascii=False, allow_nan=False),
            file=sys.stdout,
            flush=True,
        )
    else:
        print(_format_human_summary(frame), file=sys.stdout, flush=True)


def handle_watch(
    args: Namespace,
    *,
    socket_path: Path | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    reconnect_interval: float = _RECONNECT_INTERVAL_SECONDS,
) -> int:
    """Handle `dmm download watch`, streaming frames until EOF, idle, or signal."""
    structured = bool(getattr(args, "json", False))
    until_idle = bool(getattr(args, "until_idle", False))
    reconnect = bool(getattr(args, "reconnect", False))
    game_domain = _normalize_filter(getattr(args, "game", None))
    filter_state = _DomainFilterState(game_domain)

    disconnected_emitted = False

    while True:
        saw_shutdown = False
        try:
            for raw_frame in iter_socket_events(socket_path=socket_path):
                disconnected_emitted = False
                frame = filter_state.apply(raw_frame)
                if frame is None:
                    continue
                _emit_watch_frame(frame, structured=structured)
                if frame.get("event") == "shutdown":
                    saw_shutdown = True
                    if not reconnect:
                        return ExitCode.OK
                    disconnected_emitted = True
                    break
                if until_idle and frame.get("running", False):
                    summary = frame.get("summary") or {}
                    if int(summary.get("active_count", 0)) == 0:
                        return ExitCode.OK
        except (
            FileNotFoundError,
            ConnectionRefusedError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as exc:
            logger.debug("Download progress stream disconnected: %s", exc)

        if not reconnect:
            if not saw_shutdown:
                offline = offline_snapshot_payload(event="disconnected")
                _emit_watch_frame(offline, structured=structured)
            return ExitCode.OK

        if not disconnected_emitted:
            offline = offline_snapshot_payload(event="disconnected")
            _emit_watch_frame(offline, structured=structured)
            disconnected_emitted = True

        sleep_fn(reconnect_interval)
