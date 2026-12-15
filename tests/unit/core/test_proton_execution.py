"""Unit tests for ProtonExecutionService command construction, env, and lifecycle."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.dev.harness import dev_harness
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import ProxyOverrideRule
from dunamodmanager.core.services.proton.environment import OverrideEvaluationResult
from dunamodmanager.core.services.proton.execution import ProtonExecutionService


@pytest.fixture
def execution_service() -> ProtonExecutionService:
    vdf = MagicMock()
    vdf.get_launch_options.return_value = None
    reg = MagicMock()
    env = MagicMock()
    return ProtonExecutionService(vdf_service=vdf, reg_service=reg, env_service=env)


def test_build_proton_command_protontricks_launch(
    execution_service: ProtonExecutionService,
) -> None:
    def fake_which(cmd: str) -> str | None:
        if cmd == "protontricks-launch":
            return "/usr/bin/protontricks-launch"
        return None

    with patch("shutil.which", side_effect=fake_which):
        cmd = execution_service.build_proton_command(
            steam_app_id="12345",
            executable_path=Path("/games/test/loader.exe"),
            args="--flag value",
        )
        assert cmd == [
            "/usr/bin/protontricks-launch",
            "--appid",
            "12345",
            "/games/test/loader.exe",
            "--flag",
            "value",
        ]


def test_build_proton_command_protontricks_c_quoting(
    execution_service: ProtonExecutionService,
) -> None:
    def fake_which(cmd: str) -> str | None:
        if cmd == "protontricks":
            return "/usr/bin/protontricks"
        return None

    with (
        patch("shutil.which", side_effect=fake_which),
        patch.object(
            ProtonExecutionService, "is_flatpak_protontricks_available", return_value=False
        ),
    ):
        cmd = execution_service.build_proton_command(
            steam_app_id="12345",
            executable_path=Path("/games/test/loader.exe"),
            args=["--path", "with space"],
        )
        assert cmd == [
            "/usr/bin/protontricks",
            "-c",
            "wine /games/test/loader.exe --path 'with space'",
            "12345",
        ]


def test_build_proton_command_flatpak_fallback(execution_service: ProtonExecutionService) -> None:
    def fake_which(cmd: str) -> str | None:
        if cmd == "flatpak":
            return "/usr/bin/flatpak"
        return None

    with (
        patch("shutil.which", side_effect=fake_which),
        patch.object(
            ProtonExecutionService, "is_flatpak_protontricks_available", return_value=True
        ),
    ):
        cmd = execution_service.build_proton_command(
            steam_app_id="12345",
            executable_path=Path("/games/test/loader.exe"),
        )
        assert cmd == [
            "/usr/bin/flatpak",
            "run",
            "--command=protontricks-launch",
            "com.github.Matoking.protontricks",
            "--appid",
            "12345",
            "/games/test/loader.exe",
        ]


def test_build_proton_command_missing_raises(execution_service: ProtonExecutionService) -> None:
    with (
        patch("shutil.which", return_value=None),
        patch.object(
            ProtonExecutionService, "is_flatpak_protontricks_available", return_value=False
        ),
        patch.object(type(dev_harness), "mock_proton", property(lambda self: False)),
    ):
        with pytest.raises(FileNotFoundError, match="protontricks is not installed"):
            execution_service.build_proton_command(
                steam_app_id="12345",
                executable_path=Path("/games/test/loader.exe"),
            )


def test_build_proton_command_missing_appid_raises(
    execution_service: ProtonExecutionService,
) -> None:
    with pytest.raises(ValueError, match="Steam App ID is not configured"):
        execution_service.build_proton_command(
            steam_app_id="",
            executable_path=Path("/games/test/loader.exe"),
        )


def test_build_launch_environment(execution_service: ProtonExecutionService) -> None:
    execution_service.vdf_service.get_launch_options.return_value = (
        "WINEDLLOVERRIDES='winmm=n,b' %command%"
    )
    execution_service.vdf_service.parse_env_overrides_from_launch_options.return_value = {
        "winmm": "n,b"
    }

    rule = ProxyOverrideRule(
        id="test_proxy",
        name="Test Proxy",
        target_dll="version.dll",
        override_type="native,builtin",
    )
    eval_res = OverrideEvaluationResult(
        rule=rule,
        status=MagicMock(),
        prefix_state=MagicMock(),
    )
    execution_service.env_service.evaluate_game_overrides.return_value = [eval_res]

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        ignored_dll_overrides=["ignored_dll"],
    )

    env = execution_service.build_launch_environment(
        plugin=plugin,
        steam_app_id="99999",
        env_overrides={"CUSTOM_VAR": "custom_value"},
    )

    assert env["SteamAppId"] == "99999"
    assert env["SteamGameId"] == "99999"
    assert env["CUSTOM_VAR"] == "custom_value"
    overrides = dict(item.split("=") for item in env["WINEDLLOVERRIDES"].split(";"))
    assert overrides["winmm"] == "n,b"
    assert overrides["version"] == "native,builtin"


def test_rotate_and_open_launch_log(tmp_path: Path) -> None:
    with patch("dunamodmanager.core.services.proton.execution.config") as mock_config:
        mock_config.logs_dir = tmp_path / "logs"

        # 1. First launch - create log
        log_path, handle = ProtonExecutionService.rotate_and_open_launch_log(
            "test_game", header_lines=["First Launch\n"]
        )
        handle.write(b"Game output 1\n")
        handle.close()

        assert log_path.exists()
        assert "First Launch" in log_path.read_text(encoding="utf-8")

        # 2. Second launch - should rotate previous to .log.old
        log_path_2, handle_2 = ProtonExecutionService.rotate_and_open_launch_log(
            "test_game", header_lines=["Second Launch\n"]
        )
        handle_2.write(b"Game output 2\n")
        handle_2.close()

        old_log = tmp_path / "logs" / "launch" / "test_game.log.old"
        assert old_log.exists()
        assert "First Launch" in old_log.read_text(encoding="utf-8")
        assert "Second Launch" in log_path_2.read_text(encoding="utf-8")


def test_uninitialized_prefix_guard_raises(execution_service: ProtonExecutionService) -> None:
    execution_service.reg_service.is_prefix_initialized.return_value = False

    with patch(
        "dunamodmanager.core.services.proton.execution.find_proton_prefix",
        return_value=Path("/fake/pfx"),
    ):
        with pytest.raises(RuntimeError, match="is not initialized"):
            execution_service.launch_proton_executable(
                process_key="test_game",
                steam_app_id="12345",
                executable_path=Path("/dummy/exe.exe"),
                require_initialized_prefix=True,
            )


def test_is_steam_running_detector(tmp_path: Path) -> None:
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir()
    pid_dir = proc_dir / "101"
    pid_dir.mkdir()
    (pid_dir / "comm").write_text("steam\n", encoding="utf-8")
    (pid_dir / "cmdline").write_bytes(b"/usr/bin/steam\x00")

    with patch(
        "dunamodmanager.core.services.proton.execution.Path",
        side_effect=lambda p: proc_dir if str(p) == "/proc" else Path(p),
    ):
        assert ProtonExecutionService.is_steam_running() is True


def test_launch_proton_executable_lifecycle(
    execution_service: ProtonExecutionService, tmp_path: Path
) -> None:
    import threading

    stop_event = threading.Event()
    mock_proc = MagicMock()
    mock_proc.pid = 9876
    mock_proc.poll.return_value = None
    mock_proc.wait.side_effect = lambda: (stop_event.wait(), 0)[1]

    execution_service.reg_service.is_prefix_initialized.return_value = True

    try:
        with (
            patch(
                "dunamodmanager.core.services.proton.execution.find_proton_prefix",
                return_value=Path("/fake/pfx"),
            ),
            patch("shutil.which", return_value="/usr/bin/protontricks-launch"),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            proc = execution_service.launch_proton_executable(
                process_key="test_game",
                steam_app_id="12345",
                executable_path=Path("/fake/loader.exe"),
                require_initialized_prefix=False,
            )
            assert proc.pid == 9876
            assert execution_service.is_running("test_game") is True
            assert execution_service.get_running_process("test_game") is mock_proc
            mock_popen.assert_called_once()
            assert mock_popen.call_args[0][0] == [
                "/usr/bin/protontricks-launch",
                "--appid",
                "12345",
                "/fake/loader.exe",
            ]

            # Terminate
            assert execution_service.terminate_process("test_game") is True
            mock_proc.terminate.assert_called_once_with()
    finally:
        stop_event.set()
