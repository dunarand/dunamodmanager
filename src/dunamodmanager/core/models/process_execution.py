"""Observable state of an owned operating-system process, including launch wrappers."""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from uuid import uuid4


class ProcessState(StrEnum):
    DISPATCHED = "dispatched"
    RUNNING = "running"
    EXITED = "exited"
    FAILED = "failed"


@dataclass(frozen=True)
class ProcessSnapshot:
    process_key: str
    state: ProcessState
    log_path: Path
    pid: int | None = None
    returncode: int | None = None
    error: str | None = None
    log_error: str | None = None
    tracking_scope: str = "dispatched_process"
    execution_id: str = field(default_factory=lambda: str(uuid4()))
