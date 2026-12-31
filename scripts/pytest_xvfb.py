"""Run pytest with Xvfb in a Bubblewrap sandbox."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from scripts import test_display


def _run_pytest_child() -> int:
    host_tmp, host_network, display, *pytest_args = sys.argv[1:]
    try:
        test_display.use_parent_namespaced_xvfb(host_tmp, host_network, display)
    except (OSError, RuntimeError) as exc:
        print(f"Isolated Xvfb is unavailable: {exc}", file=sys.stderr)
        return 4

    import pytest

    return pytest.main(pytest_args)


def _run_inside() -> int:
    host_tmp, host_network, *pytest_args = sys.argv[1:]
    try:
        test_display.enable_namespaced_xvfb(host_tmp, host_network)
        # Keep Xvfb owned by this supervisor process so the pytest child completes
        # Python/GTK/Xlib finalization before the X server is terminated.
        with test_display.headless_display():
            display = os.environ["DISPLAY"]
            # Require pytest child and xdist worker processes to fail closed rather
            # than falling back to Broadway if Xvfb handoff is ever missing, without
            # blocking non-pytest child processes that invoke headless_display().
            child_env = {**os.environ, "DMM_PYTEST_REQUIRE_XVFB": "1"}
            completed = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from scripts.pytest_xvfb import _run_pytest_child; "
                    "raise SystemExit(_run_pytest_child())",
                    host_tmp,
                    host_network,
                    display,
                    *pytest_args,
                ],
                env=child_env,
                check=False,
            )
            return 128 - completed.returncode if completed.returncode < 0 else completed.returncode
    except (OSError, RuntimeError) as exc:
        print(f"Isolated Xvfb is unavailable: {exc}", file=sys.stderr)
        return 4


def _qa_report_mount() -> list[str]:
    if not os.environ.get("DMM_QA_PYTEST_PROFILE") or not (
        report := os.environ.get("DMM_QA_JUNIT")
    ):
        return []
    path = Path(report)
    # QA owns this fresh report directory. Share only it, including when it lives
    # under the host's /tmp or elsewhere outside the writable checkout.
    sandbox_dir = Path("/tmp/dmm-xvfb-runtime/qa-report")
    return [
        "--bind",
        str(path.parent.resolve(strict=True)),
        str(sandbox_dir),
        "--setenv",
        "DMM_QA_JUNIT",
        str(sandbox_dir / path.name),
    ]


def main() -> int:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        print(
            "Isolated Xvfb requires Bubblewrap (bwrap) on PATH. "
            "Use just test-broadway for the slower GUI backend without namespaces.",
            file=sys.stderr,
        )
        return 4
    if not shutil.which("Xvfb"):
        print("Isolated GUI tests require Xvfb on PATH.", file=sys.stderr)
        return 4

    checkout = Path(__file__).resolve().parents[1]
    if checkout == Path("/tmp") or checkout.is_relative_to("/tmp/.X11-unix"):
        print(
            "Run isolated Xvfb from a checkout outside the X11 socket directory.", file=sys.stderr
        )
        return 4
    try:
        host_tmp, host_network = test_display.display_namespace_ids()
        # A new PID namespace and proc mount also hide paths into host process roots.
        os.execv(
            bwrap,
            [
                bwrap,
                "--unshare-user",
                "--unshare-net",
                "--unshare-pid",
                "--die-with-parent",
                "--ro-bind",
                "/",
                "/",
                "--proc",
                "/proc",
                "--dev-bind",
                "/dev",
                "/dev",
                "--perms",
                "1777",
                "--tmpfs",
                "/tmp",
                "--perms",
                "1777",
                "--dir",
                "/tmp/.X11-unix",
                "--perms",
                "0700",
                "--dir",
                "/tmp/dmm-xvfb-runtime",
                "--bind",
                str(checkout),
                str(checkout),
                "--chdir",
                str(checkout),
                "--setenv",
                "TMPDIR",
                "/tmp",
                "--setenv",
                "XDG_RUNTIME_DIR",
                "/tmp/dmm-xvfb-runtime",
                "--unsetenv",
                "DISPLAY",
                "--unsetenv",
                "XAUTHORITY",
                "--unsetenv",
                "WAYLAND_DISPLAY",
                "--unsetenv",
                "WAYLAND_SOCKET",
                "--unsetenv",
                "BROADWAY_DISPLAY",
                "--unsetenv",
                "DBUS_SESSION_BUS_ADDRESS",
                "--unsetenv",
                "DMM_TEST_DISPLAY",
                "--unsetenv",
                "DMM_PYTEST_REQUIRE_XVFB",
                "--unsetenv",
                "APPIMAGE",
                "--unsetenv",
                "APPDIR",
                "--unsetenv",
                "OWD",
                "--unsetenv",
                "DMM_APPIMAGE",
                "--unsetenv",
                "FLATPAK_ID",
                "--unsetenv",
                "SNAP",
                "--unsetenv",
                "SNAP_NAME",
                *_qa_report_mount(),
                "--",
                sys.executable,
                "-c",
                "from scripts.pytest_xvfb import _run_inside; raise SystemExit(_run_inside())",
                host_tmp,
                host_network,
                *sys.argv[1:],
            ],
        )
    except OSError as exc:
        print(f"Could not start isolated Xvfb: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
