"""Preflight checks for WebKitGTK Bubblewrap sandbox availability."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from enum import StrEnum

REQUIRED_SANDBOX_TOOLS: tuple[str, ...] = ("/usr/bin/bwrap", "/usr/bin/xdg-dbus-proxy")
_BWRAP_PROBE_TIMEOUT_SECONDS = 5


class SandboxPreflightStatus(StrEnum):
    """Outcome of checking whether WebKitGTK's Bubblewrap sandbox can run."""

    AVAILABLE = "available"
    MISSING_TOOLS = "missing_tools"
    USERNS_BLOCKED = "userns_blocked"
    CHECK_FAILED = "check_failed"


@dataclass(frozen=True, slots=True)
class SandboxPreflightResult:
    """Result of the WebKitGTK sandbox preflight check."""

    status: SandboxPreflightStatus
    detail: str = ""

    @property
    def is_available(self) -> bool:
        return self.status is SandboxPreflightStatus.AVAILABLE


def check_webkit_sandbox() -> SandboxPreflightResult:
    """Verify required sandbox tools and unprivileged user-namespace support."""
    if os.environ.get("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS") == "1":
        return SandboxPreflightResult(SandboxPreflightStatus.AVAILABLE)

    missing = [tool for tool in REQUIRED_SANDBOX_TOOLS if not os.access(tool, os.X_OK)]
    if missing:
        return SandboxPreflightResult(
            SandboxPreflightStatus.MISSING_TOOLS,
            detail=", ".join(missing),
        )

    try:
        completed = subprocess.run(
            ["/usr/bin/bwrap", "--unshare-user", "--ro-bind", "/", "/", "--", "true"],
            capture_output=True,
            text=True,
            timeout=_BWRAP_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return SandboxPreflightResult(
            SandboxPreflightStatus.CHECK_FAILED,
            detail=str(exc),
        )

    if completed.returncode == 0:
        return SandboxPreflightResult(SandboxPreflightStatus.AVAILABLE)

    detail = (completed.stderr or completed.stdout or "").strip()
    return SandboxPreflightResult(
        SandboxPreflightStatus.USERNS_BLOCKED,
        detail=detail,
    )
