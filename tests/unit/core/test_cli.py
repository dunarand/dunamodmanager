import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.cli import main
from dunamodmanager.cli.desktop import forward_to_remote_app
from dunamodmanager.core.constants.app import APP_RELEASE_STAGE, APP_VERSION


def test_cli_help(capsys):
    """Test that the CLI can parse the help argument."""
    with patch("sys.argv", ["dmm", "--help"]):
        try:
            main()
        except SystemExit as e:
            assert e.code == 0

    captured = capsys.readouterr()
    assert "dunamodmanager" in captured.out
    assert "--help" in captured.out


def test_forward_to_remote_app_when_remote():
    """Test forwarding to remote instance succeeds without loading GUI."""
    mock_app = MagicMock()
    mock_app.get_is_remote.return_value = True
    mock_app.run.return_value = 0

    with (
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=True),
        patch("gi.repository.Gio.Application.new", return_value=mock_app),
    ):
        res = forward_to_remote_app("nxm://test_game/mods/100/files/200")
        assert res == 0
        mock_app.run.assert_called_once()


def test_forward_to_remote_app_when_not_remote():
    """Test forwarding returns None when no remote instance is active."""
    mock_app = MagicMock()
    mock_app.get_is_remote.return_value = False

    with (
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=True),
        patch("gi.repository.Gio.Application.new", return_value=mock_app),
    ):
        res = forward_to_remote_app("nxm://test_game/mods/100/files/200")
        assert res is None


def test_forward_to_remote_app_when_no_owner():
    """Test forwarding returns None early without registering when no app owns the D-Bus name."""
    with patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=False):
        res = forward_to_remote_app("nxm://test_game/mods/100/files/200")
        assert res is None


@pytest.mark.parametrize(
    "protocol_url",
    ["nxm://test_game/mods/100/files/200", "ror2mm://v1/install/test_author/test_mod/1.0.0"],
)
def test_cli_protocol_fast_forward(protocol_url):
    """Either provider URL is delivered to an existing GUI instance."""
    with (
        patch("sys.argv", ["dmm", protocol_url]),
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=True),
        patch("dunamodmanager.cli.desktop.forward_to_remote_app", return_value=0) as forward,
        pytest.raises(SystemExit) as exited,
    ):
        main()
    assert exited.value.code == 0
    forward.assert_called_once_with(protocol_url)


@pytest.mark.parametrize(
    "protocol_url",
    ["nxm://test_game/mods/100/files/200", "ror2mm://v1/install/test_author/test_mod/1.0.0"],
)
def test_cli_protocol_starts_gui_when_no_instance_is_running(protocol_url, monkeypatch):
    gui_main = MagicMock(return_value=0)
    monkeypatch.setitem(sys.modules, "dunamodmanager.gui.app", SimpleNamespace(main=gui_main))
    with (
        patch("sys.argv", ["dmm", protocol_url]),
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=False),
        patch("dunamodmanager.cli.desktop.forward_to_remote_app", return_value=None),
        patch("dunamodmanager.core.utils.process_identity.set_gui_process_identity"),
        pytest.raises(SystemExit) as exited,
    ):
        main()
    assert exited.value.code == 0
    gui_main.assert_called_once_with(protocol_url, verbose=False, gapplication_service=False)


@pytest.mark.parametrize("arguments", [[], ["--gapplication-service"], ["--focus", "test_mod"]])
def test_desktop_routes(arguments, monkeypatch):
    from dunamodmanager.cli import run

    gui = MagicMock(return_value=7)
    monkeypatch.setitem(sys.modules, "dunamodmanager.gui.app", SimpleNamespace(main=gui))
    with (
        patch("dunamodmanager.cli.desktop.forward_to_remote_app", return_value=None) as forward,
        patch("dunamodmanager.core.utils.process_identity.set_gui_process_identity"),
    ):
        assert run(arguments) == 7
    gui.assert_called_once_with(
        None, verbose=False, gapplication_service="--gapplication-service" in arguments
    )
    if "--focus" in arguments:
        forward.assert_called_once_with("focus:test_mod")


@pytest.mark.parametrize(
    "mode,expected_override,expected_protocol",
    [
        ("nxm", {}, "nxm://test_game/mods/1/files/2"),
        ("ror2mm", {}, "ror2mm://v1/install/author/test_mod/1.0.0"),
        ("conflicts", {"fake_conflicts": True}, None),
        ("mock-proton", {"mock_proton": True}, None),
        ("troubleshoot", {"fake_troubleshoot": True}, None),
    ],
)
def test_dev_subcommands(mode, expected_override, expected_protocol, monkeypatch):
    from dunamodmanager.cli import run
    from dunamodmanager.core.dev import dev_harness

    monkeypatch.setattr(dev_harness, "_overrides", {})
    monkeypatch.setattr(dev_harness, "get_test_nxm_uri", lambda: "nxm://test_game/mods/1/files/2")
    monkeypatch.setattr(
        dev_harness, "get_test_ror2mm_uri", lambda: "ror2mm://v1/install/author/test_mod/1.0.0"
    )
    observed = []

    def launch(args):
        observed.append((args.protocol_url, dict(dev_harness._overrides)))
        return 0

    with patch("dunamodmanager.cli.desktop.launch", side_effect=launch):
        assert run(["dev", mode]) == 0
    assert observed[0] == (expected_protocol, expected_override)


def test_dev_launch_instrumentation_does_not_change_saved_preference(monkeypatch):
    from dunamodmanager.cli import run
    from dunamodmanager.core.config import config
    from dunamodmanager.core.dev import dev_harness

    monkeypatch.setattr(config, "debug_memory", False)
    monkeypatch.setattr(dev_harness, "_overrides", {})
    monkeypatch.setenv("DMM_DEBUG_MEMORY", "0")
    with patch("dunamodmanager.cli.desktop.launch", return_value=0):
        assert run(["dev", "launch", "--memory", "--slow-io-ms", "40"]) == 0
    assert not config.debug_memory
    assert dev_harness.slow_io_threshold_ms == 40
    import os

    assert os.environ["DMM_DEBUG_MEMORY"] == "1"


@pytest.mark.parametrize(
    "arguments",
    [
        ["--json", "update", "--check", "--force", "--simulate", "--changelog"],
        ["update", "--check", "--force", "--simulate", "--changelog", "--json"],
    ],
)
def test_update_common_options_and_changelog(arguments, capsys):
    import json

    from dunamodmanager.cli import run
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    release = DmmReleaseInfo(
        "2.0.0", "v2.0.0", "", "Release notes", is_newer=True, is_simulated=True
    )
    with patch("dunamodmanager.core.services.dmm_update_service.DmmUpdateService") as service:
        service.return_value.current_version = "1.0.0"
        service.return_value.check_for_updates.return_value = release
        assert run(arguments) == 0
    service.return_value.check_for_updates.assert_called_once_with(force=True, simulate=True)
    service.return_value.apply_update.assert_not_called()
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["schema_version"] == 1
    assert envelope["success"]
    assert envelope["data"]["changelog"] == "Release notes"
    assert not envelope["data"]["applied"]


@pytest.mark.parametrize("boundary", ["check", "apply", "exception", "interrupt", "terminate"])
def test_update_failure_contract(boundary, capsys):
    import json

    from dunamodmanager.cli import TerminationError, run
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo, DmmUpdateResult

    with (
        patch("dunamodmanager.cli.desktop.launch") as desktop,
        patch("dunamodmanager.core.services.dmm_update_service.DmmUpdateService") as service,
    ):
        service.return_value.current_version = "1.0.0"
        service.return_value.check_for_updates.return_value = DmmReleaseInfo(
            "2.0", "v2.0", "", "", is_newer=True
        )
        if boundary == "check":
            service.return_value.check_for_updates.return_value = None
        elif boundary == "exception":
            service.return_value.check_for_updates.side_effect = PermissionError("denied")
        elif boundary == "interrupt":
            service.return_value.check_for_updates.side_effect = KeyboardInterrupt
        elif boundary == "terminate":
            service.return_value.check_for_updates.side_effect = TerminationError
        else:
            service.return_value.apply_update.return_value = DmmUpdateResult(False, "failed")
        assert run(["update", "--json"]) == {"interrupt": 130, "terminate": 143}.get(boundary, 1)
        desktop.assert_not_called()
    output = json.loads(capsys.readouterr().out)
    assert not output["success"]
    assert output["error"]["code"]
    assert output["error"]["message"]
    if boundary == "apply":
        assert output["data"]["applied"] is False
        assert output["data"]["message"] == "failed"
        assert "previous_version" in output["data"]
        assert "new_version" in output["data"]


def test_updater_apply_retains_restart_result(capsys):
    import json

    from dunamodmanager.cli import run

    assert run(["update", "--simulate", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["success"]
    assert result["data"]["applied"]
    assert result["data"]["needs_restart"]


def test_stress_routes(monkeypatch):
    from dunamodmanager.cli import run
    from dunamodmanager.core.dev import dev_harness

    monkeypatch.setattr(dev_harness, "_overrides", {})
    with patch("dunamodmanager.cli.desktop.launch", return_value=0):
        assert run(["dev", "stress", "--mods", "120"]) == 0
    assert dev_harness.stress_mods == 120


def test_sigterm_unwinds_updater_temp_files(tmp_path, capsys):
    import hashlib
    import io
    import json
    import signal

    from dunamodmanager.cli import run
    from dunamodmanager.core.services import dmm_update_service as updater

    app = tmp_path / "installation" / "app"
    module = app / "src/dunamodmanager/__init__.py"
    module.parent.mkdir(parents=True)
    module.write_text("# installed release\n")
    (app / "pyproject.toml").touch()
    (app / ".venv/bin").mkdir(parents=True)
    (app / ".venv/bin/python").touch()

    class InterruptedDownload(io.BytesIO):
        def read(self, size=-1):
            assert size > 0
            if self.tell():
                signal.raise_signal(signal.SIGTERM)
            return super().read(size)

    payload = b"first download chunk"
    response = InterruptedDownload(payload)
    service = updater.DmmUpdateService(app_root=app, current_version="1.0.0")
    name = "dunamodmanager-v2.0.0.tar.gz"
    release = updater.DmmReleaseInfo(
        "2.0.0",
        "v2.0.0",
        "",
        "",
        tarball_url=f"https://github.com/{service.repo}/releases/download/v2.0.0/{name}",
        tarball_name=name,
        sha256=hashlib.sha256(payload).hexdigest(),
        is_newer=True,
    )
    with (
        patch.object(updater.DmmUpdateService, "_resolve_app_root", return_value=app),
        patch.object(updater.DmmUpdateService, "check_for_updates", return_value=release),
        patch.object(updater, "_open_release_asset", return_value=response),
    ):
        assert run(["update", "--json"]) == 143
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "terminated"
    assert response.closed
    with service._install_lock():
        assert list(app.parent.iterdir()) == [app]
        assert module.read_text() == "# installed release\n"


def test_cli_version(capsys):
    from dunamodmanager.cli import run

    assert run(["--version"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == f"dunamodmanager {APP_VERSION} ({APP_RELEASE_STAGE})"


@pytest.mark.parametrize(
    "command_args",
    [
        ["init"],
        ["mod", "stage"],
        ["db", "schema"],
        ["health"],
        ["--dev-nxm"],
        ["--debug-memory"],
        ["log", "app", "--follow"],
    ],
)
def test_removed_commands_are_rejected(command_args, capsys):
    from dunamodmanager.cli import run
    from dunamodmanager.cli.output import ExitCode

    exit_code = run(command_args)
    assert exit_code == ExitCode.USAGE
    captured = capsys.readouterr()
    assert "Invalid arguments" in captured.err or "invalid choice" in captured.err


def test_cli_unhandled_exception_sanitizes_secrets(capsys):
    from dunamodmanager.cli import run

    secret_token = "secret_apikey_token_xyz123"
    secret_url = f"https://api.nexusmods.com/v1/games?key={secret_token}"

    def crashing_handler(*args, **kwargs):
        raise RuntimeError(f"Crash with sensitive url: {secret_url}")

    with patch("dunamodmanager.cli.commands.inspect.handle", side_effect=crashing_handler):
        code = run(["game", "list"])
        assert code == 1

    captured = capsys.readouterr()
    assert secret_token not in captured.err
    assert "[REDACTED]" in captured.err


@pytest.mark.parametrize("error_code", ["database_recovery_required", "integrity_error"])
def test_cli_refuses_database_recovery_and_integrity_errors(error_code: str, capsys) -> None:
    from dunamodmanager.cli import run
    from dunamodmanager.cli.output import ExitCode
    from dunamodmanager.core.observation import ObservationError

    with patch(
        "dunamodmanager.cli.commands.inspect.handle",
        side_effect=ObservationError(error_code, "Refused", {"detail": "synthetic"}),
    ):
        exit_code = run(["game", "list", "--json"])

    assert exit_code == ExitCode.REFUSED == 3
    captured = capsys.readouterr()
    assert error_code in captured.out
