"""Synthetic dev scenarios use the same isolated state and display as application tests."""

from collections.abc import Generator
from pathlib import Path

import pytest
from setproctitle import getproctitle, getthreadtitle, setproctitle, setthreadtitle


@pytest.fixture(autouse=True, scope="session")
def entrypoint_display_double() -> Generator[None, None, None]:
    """Provide an executable double for child entrypoint broadway probes.

    Prevents entrypoint GUI translation tests and background probes from
    launching an unmanaged daemon that overwrites the session Broadway socket.
    """
    import os
    import shutil
    import stat
    import sys
    import tempfile

    real_broadway = shutil.which("gtk4-broadwayd") or "/usr/bin/gtk4-broadwayd"
    with tempfile.TemporaryDirectory(prefix="dmm-broadway-double-") as tmpdir:
        bin_dir = Path(tmpdir) / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        double_path = bin_dir / "gtk4-broadwayd"
        double_path.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, socket, sys\n"
            f"real_broadway = {str(real_broadway)!r}\n"
            "if '--unixsocket' in sys.argv:\n"
            "    if os.path.exists(real_broadway):\n"
            "        os.execv(real_broadway, sys.argv)\n"
            "    sys.exit(127)\n"
            "if '--port' not in sys.argv:\n"
            "    sys.exit(127)\n"
            "port = 0\n"
            "if '--port' in sys.argv:\n"
            "    port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "sock.bind(('127.0.0.1', port))\n"
            "sock.listen()\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "while True:\n"
            "    try:\n"
            "        conn, _ = sock.accept()\n"
            "        conn.close()\n"
            "    except Exception:\n"
            "        break\n",
            encoding="utf-8",
        )
        double_path.chmod(double_path.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{old_path}"
        try:
            yield
        finally:
            os.environ["PATH"] = old_path


@pytest.fixture(autouse=True)
def restore_process_identity() -> Generator[None, None, None]:
    """Desktop launches must not leave the test runner identifying itself as DMM."""
    process_title = getproctitle()
    thread_title = getthreadtitle()
    try:
        yield
    finally:
        setproctitle(process_title)
        setthreadtitle(thread_title)


def pytest_collection_modifyitems(items):
    for item in items:
        if item.path.parent == Path(__file__).parent and item.path.name in {
            "test_dev_benchmark_suites.py",
            "test_scenario_provisioning_and_runtime.py",
            "test_dev_synthetic_covers.py",
            "test_threat_fixtures_and_verdicts.py",
            "test_benchmark_semantics_and_modes.py",
        }:
            item.add_marker(pytest.mark.gui)


@pytest.fixture(autouse=True)
def isolated_dev_environment(monkeypatch, tmp_path, test_plugin):
    # Any synthetic seeding in these tests is explicitly confined to scratch HOME.
    monkeypatch.setenv("HOME", str(tmp_path))
    from dunamodmanager.core.config import config

    config.state.active_game_id = test_plugin.game_id


@pytest.fixture
def allow_host_dev_scripts(monkeypatch, isolated_dev_environment):
    """Allow dev scripts only with the isolated scratch home fixture."""
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")


@pytest.fixture(autouse=True)
def clean_dev_harness() -> Generator[None, None, None]:
    """Ensure dev harness environment flags and singleton overrides are reset around each test."""
    from dunamodmanager.core.dev import dev_harness

    with pytest.MonkeyPatch.context() as mp:
        for key in (
            "DMM_DEV_FAKE_DOWNLOADS",
            "DMM_DEV_TEST_NXM",
            "DMM_DEV_FAKE_ACTIVITY",
            "DMM_DEV_FAKE_UPDATE",
            "DMM_FAKE_UPDATE",
            "DMM_DEV_FAKE_API",
            "DMM_DEV_FAKE_ARCHIVES",
            "DMM_DEV_STRESS_MODS",
            "DMM_DEV_FAKE_CONFLICTS",
            "DMM_DEV_MOCK_PROTON",
            "DMM_DEV_FAKE_TROUBLESHOOT",
            "DMM_DEV_SLOW_IO_MS",
        ):
            mp.delenv(key, raising=False)

        dev_harness.reset()
        try:
            yield
        finally:
            dev_harness.reset()
