"""Read and atomically persist troubleshooting recovery checkpoints."""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from dunamodmanager.core.config import config
from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
from dunamodmanager.core.troubleshooting.session import (
    TroubleshootingSessionManager,
    validate_checkpoint_consistency,
)
from dunamodmanager.core.troubleshooting.state import BisectorState
from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

_PERSISTENCE_LOCK = threading.RLock()
SESSION_FILENAME = "troubleshooting_session.json"
_GAME_SESSION_PREFIX = "troubleshooting_session_"


class TroubleshootingCheckpointError(OSError):
    """Raised when a troubleshooting checkpoint cannot be read due to an I/O or permission error."""


class CheckpointAvailability(StrEnum):
    """Read availability for a game's troubleshooting checkpoint."""

    ABSENT = "absent"
    AVAILABLE = "available"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class CheckpointReadStatus:
    """Result of checking a game's troubleshooting checkpoint on disk."""

    game_id: str
    availability: CheckpointAvailability
    path: Path | None = None
    data: dict[str, Any] | None = None
    error: str | None = None


def _ensure_checkpoint_readable(path: Path) -> None:
    """Verify an existing checkpoint file can be opened and read before replacing or clearing it."""
    try:
        with path.open("rb") as stream:
            stream.read(1)
    except FileNotFoundError:
        return
    except OSError as err:
        logger.error("Troubleshooting checkpoint at %s is unreadable: %s", path, err)
        raise TroubleshootingCheckpointError(
            err.errno or 0,
            f"Troubleshooting checkpoint is unreadable ({path.name}): {err}",
        ) from err


def get_session_file_path(game_id: str | None = None) -> Path:
    """Return the filesystem path to the persistent troubleshooting session file."""
    if game_id:
        return config.config_dir / f"{_GAME_SESSION_PREFIX}{game_id}.json"
    return config.config_dir / SESSION_FILENAME


def save_troubleshooting_session(
    session: TroubleshootingSessionManager,
    bisector: BisectorEngine | None = None,
    *,
    config_dir: Path | None = None,
    expected_revision: int | None = None,
) -> bool:
    """Persist the checkpoint, raising on failure or returning False for a stale revision."""
    with _PERSISTENCE_LOCK:
        if expected_revision is not None and expected_revision != session.persistence_revision:
            return False
        gid = session.game_id or (bisector.game_id if bisector else "")
        if not session.is_active and not bisector and not session.state.get("restore_pending"):
            if gid:
                clear_troubleshooting_session(gid, session=session, config_dir=config_dir)
            return True
        if not gid:
            raise ValueError("Cannot save a troubleshooting session without a game")

        path = get_session_file_path(gid)
        if config_dir is not None:
            path = config_dir / path.name
        _ensure_checkpoint_readable(path)
        payload: dict[str, Any] = {
            "version": 1,
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "game_id": gid,
            "session": session.to_dict(),
            "bisector": bisector.to_dict() if bisector else None,
        }
        atomic_write_json(path, payload, lock=_PERSISTENCE_LOCK)
        logger.debug("Saved troubleshooting session to %s", path)
        return True


def _quarantine(path: Path, error: Exception) -> None:
    """Move malformed data aside without overwriting earlier recovery evidence."""
    quarantine = path.with_name(f"{path.name}.{uuid4().hex}.corrupt")
    try:
        path.rename(quarantine)
    except OSError:
        logger.exception("Could not quarantine troubleshooting session at %s", path)
    else:
        logger.warning("Preserved malformed troubleshooting session at %s: %s", quarantine, error)


def _read_payload(path: Path, *, raise_on_io_error: bool = False) -> dict[str, Any] | None:
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or not isinstance(data.get("game_id"), str):
            raise ValueError("Expected a troubleshooting session with a game ID")
        if not data["game_id"]:
            raise ValueError("Empty troubleshooting game ID")
        return data
    except (ValueError, RecursionError) as error:
        _quarantine(path, error)
    except FileNotFoundError:
        return None
    except OSError as err:
        logger.exception("Could not read troubleshooting session at %s", path)
        if raise_on_io_error:
            raise TroubleshootingCheckpointError(
                err.errno or 0,
                f"Could not read troubleshooting checkpoint ({path.name}): {err}",
            ) from err
    return None


def _is_resumable(data: dict[str, Any]) -> bool:
    session_state = data["session"].get("state", {})
    bisector = data.get("bisector")
    return (
        session_state.get("restore_pending") is True
        or session_state.get("cleanup_pending") is True
        or session_state.get("reconciliation_required") is True
        or (
            isinstance(bisector, dict)
            and bisector.get("stage") not in (BisectorStage.COMPLETE, BisectorStage.ABORTED)
        )
    )


def _read_session(
    path: Path, data: dict[str, Any], game_id: str
) -> TroubleshootingSessionManager | None:
    try:
        session = TroubleshootingSessionManager.from_dict(data["session"])
        if data["game_id"] != game_id or session.game_id not in (None, game_id):
            raise ValueError("Troubleshooting session belongs to a different game")
        if session.snapshot is not None and session.snapshot.game_id != game_id:
            raise ValueError("Troubleshooting snapshot belongs to a different game")
        bisector_state: BisectorState | None = None
        bisector_data = data.get("bisector")
        if bisector_data is not None:
            if not isinstance(bisector_data, dict) or bisector_data.get("game_id") not in (
                None,
                "",
                game_id,
            ):
                raise ValueError("Invalid troubleshooting bisector data")
            if "stage" in bisector_data:
                BisectorStage(bisector_data["stage"])
            bisector_state = BisectorState.from_dict(bisector_data)
        consistency_issues = validate_checkpoint_consistency(session, bisector_state)
        if consistency_issues:
            logger.warning(
                "Troubleshooting checkpoint for %s has consistency issues; "
                "preserving file for reconciliation: %s",
                game_id,
                consistency_issues,
            )
            session.state["reconciliation_required"] = True
            session.state["consistency_issues"] = consistency_issues
            data_session = data.get("session")
            if isinstance(data_session, dict):
                data_state = data_session.setdefault("state", {})
                if isinstance(data_state, dict):
                    data_state["reconciliation_required"] = True
                    data_state["consistency_issues"] = list(consistency_issues)
        session.game_id = game_id
        return session
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ) as error:
        _quarantine_session(path, game_id, error)
        return None


def _quarantine_session(path: Path, game_id: str, error: Exception) -> None:
    legacy_path = get_session_file_path()
    if path != legacy_path:
        legacy_data = _read_payload(legacy_path)
        if legacy_data is not None and legacy_data["game_id"] == game_id:
            _quarantine(legacy_path, error)
    _quarantine(path, error)


def _session_records(
    game_id: str | None = None,
    *,
    raise_on_unreadable: bool = False,
) -> list[tuple[Path, dict[str, Any], TroubleshootingSessionManager]]:
    legacy_path = get_session_file_path()
    if game_id:
        paths = [(get_session_file_path(game_id), game_id)]
    else:
        paths = [
            (path, path.stem.removeprefix(_GAME_SESSION_PREFIX))
            for path in sorted(config.config_dir.glob(f"{_GAME_SESSION_PREFIX}*.json"))
        ]

    records = []
    seen_games: set[str] = set()
    for path, gid in paths:
        if path == legacy_path:
            continue
        if path.exists():
            seen_games.add(gid)
        data = _read_payload(path, raise_on_io_error=raise_on_unreadable and bool(game_id))
        if data is None:
            if gid in seen_games and not path.exists():
                # The malformed primary was quarantined. Its old mirror is unsafe to replay.
                legacy_data = _read_payload(
                    legacy_path, raise_on_io_error=raise_on_unreadable and bool(game_id)
                )
                if legacy_data is not None and legacy_data["game_id"] == gid:
                    _quarantine(legacy_path, ValueError("Authoritative checkpoint is malformed"))
            continue
        if session := _read_session(path, data, gid):
            records.append((path, data, session))

    legacy_data = _read_payload(
        legacy_path, raise_on_io_error=raise_on_unreadable and bool(game_id)
    )
    if legacy_data is not None:
        gid = legacy_data["game_id"]
        if (game_id is None or gid == game_id) and gid not in seen_games:
            if session := _read_session(legacy_path, legacy_data, gid):
                records.append((legacy_path, legacy_data, session))

    records.sort(key=lambda record: str(record[1].get("saved_at", "")), reverse=True)
    return records


def get_troubleshooting_session_status(game_id: str) -> CheckpointReadStatus:
    """Inspect a game's checkpoint, distinguishing absent from unreadable."""
    with _PERSISTENCE_LOCK:
        primary = get_session_file_path(game_id)
        try:
            records = _session_records(game_id, raise_on_unreadable=True)
        except TroubleshootingCheckpointError as err:
            return CheckpointReadStatus(
                game_id=game_id,
                availability=CheckpointAvailability.UNREADABLE,
                path=primary,
                error=str(err),
            )
        if not records:
            return CheckpointReadStatus(
                game_id=game_id,
                availability=CheckpointAvailability.ABSENT,
                path=primary,
            )
        path, data, _ = records[0]
        return CheckpointReadStatus(
            game_id=game_id,
            availability=CheckpointAvailability.AVAILABLE,
            path=path,
            data=data,
        )


def list_unreadable_troubleshooting_sessions() -> list[CheckpointReadStatus]:
    """Return read-error statuses for any unreadable checkpoint files without affecting others."""
    unreadable: list[CheckpointReadStatus] = []
    with _PERSISTENCE_LOCK:
        legacy_path = get_session_file_path()
        for path in sorted(config.config_dir.glob(f"{_GAME_SESSION_PREFIX}*.json")):
            if path == legacy_path:
                continue
            gid = path.stem.removeprefix(_GAME_SESSION_PREFIX)
            try:
                _read_payload(path, raise_on_io_error=True)
            except TroubleshootingCheckpointError as err:
                unreadable.append(
                    CheckpointReadStatus(
                        game_id=gid,
                        availability=CheckpointAvailability.UNREADABLE,
                        path=path,
                        error=str(err),
                    )
                )
        try:
            _read_payload(legacy_path, raise_on_io_error=True)
        except TroubleshootingCheckpointError as err:
            unreadable.append(
                CheckpointReadStatus(
                    game_id="",
                    availability=CheckpointAvailability.UNREADABLE,
                    path=legacy_path,
                    error=str(err),
                )
            )
    return unreadable


def list_saved_troubleshooting_sessions() -> list[dict[str, Any]]:
    """Return resumable checkpoints per game, newest first, including legacy saves."""
    with _PERSISTENCE_LOCK:
        return [data for _, data, _ in _session_records() if _is_resumable(data)]


def load_troubleshooting_session_data(game_id: str | None = None) -> dict[str, Any] | None:
    """Read a checkpoint, preferring a resumable one when no game is specified."""
    with _PERSISTENCE_LOCK:
        records = _session_records(game_id, raise_on_unreadable=bool(game_id))
        if game_id is None:
            for _, data, _ in records:
                if _is_resumable(data):
                    return data
        return records[0][1] if records else None


def has_saved_troubleshooting_session(game_id: str | None = None) -> bool:
    """Check if an interrupted session can be resumed or recovered."""
    if game_id is None:
        return bool(list_saved_troubleshooting_sessions())
    data = load_troubleshooting_session_data(game_id)
    return data is not None and _is_resumable(data)


def clear_troubleshooting_session(
    game_id: str | None = None,
    *,
    session: TroubleshootingSessionManager | None = None,
    config_dir: Path | None = None,
    allow_unreadable: bool = False,
) -> None:
    """Remove the persistent session file(s) from disk."""
    with _PERSISTENCE_LOCK:
        directory = config_dir if config_dir is not None else config.config_dir
        legacy_path = get_session_file_path()
        if config_dir is not None:
            legacy_path = directory / legacy_path.name
        if game_id:
            game_path = get_session_file_path(game_id)
            if config_dir is not None:
                game_path = directory / game_path.name
            if not allow_unreadable:
                _ensure_checkpoint_readable(game_path)
            # Remove the legacy mirror first so a crash cannot expose it as the latest state.
            legacy_data = _read_payload(legacy_path, raise_on_io_error=not allow_unreadable)
            if legacy_data is not None and legacy_data["game_id"] == game_id:
                legacy_path.unlink(missing_ok=True)
            game_path.unlink(missing_ok=True)
        else:
            if not allow_unreadable:
                _ensure_checkpoint_readable(legacy_path)
                for path in directory.glob(f"{_GAME_SESSION_PREFIX}*.json"):
                    _ensure_checkpoint_readable(path)
            legacy_path.unlink(missing_ok=True)
            for path in directory.glob(f"{_GAME_SESSION_PREFIX}*.json"):
                path.unlink(missing_ok=True)
        if session is not None:
            session.state.pop("restore_pending", None)
            session.state.pop("deployment_in_progress", None)
            session.state.pop("cleanup_pending", None)
            session.persistence_revision += 1
        logger.debug("Cleared persistent troubleshooting session (game_id=%s)", game_id)


def load_troubleshooting_session(
    manager: Any,
    dependency_service: Any = None,
    resolution_hook_fn: Any = None,
    game_id: str | None = None,
) -> tuple[TroubleshootingSessionManager, BisectorEngine | None] | None:
    """Deserialize a saved session and preserve malformed checkpoints for diagnosis."""
    with _PERSISTENCE_LOCK:
        records = _session_records(game_id, raise_on_unreadable=bool(game_id))
        if game_id is None:
            records.sort(key=lambda record: _is_resumable(record[1]), reverse=True)
        for path, data, session in records:
            bisector_data = data.get("bisector")
            if bisector_data is None:
                return session, None
            try:
                bisector = BisectorEngine.from_dict(
                    bisector_data,
                    manager=manager,
                    dependency_service=dependency_service,
                    resolution_hook_fn=resolution_hook_fn,
                )
            except (
                AttributeError,
                KeyError,
                TypeError,
                ValueError,
                OverflowError,
                RecursionError,
            ) as error:
                _quarantine_session(path, data["game_id"], error)
            else:
                return session, bisector
    return None
