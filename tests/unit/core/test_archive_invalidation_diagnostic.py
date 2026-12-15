"""Unit test for Archive Invalidation troubleshooting diagnostic check."""

from pathlib import Path
from unittest.mock import MagicMock

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import PreflightCheck


def test_archive_invalidation_check_pass(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    prefix_dir = tmp_path / "prefix"
    my_games = (
        prefix_dir / "drive_c" / "users" / "steamuser" / "My Games" / "Synthetic Bethesda Game"
    )
    my_games.mkdir(parents=True)

    ini_file = my_games / "GameCustom.ini"
    ini_file.write_text(
        "[Archive]\r\nbInvalidateOlderFiles=1\r\nsResourceDataDirsFinal=\r\n", encoding="utf-8"
    )

    plugin = BaseGamePlugin(
        game_id="synthetic_bethesda_game",
        domain_name="synthetic_bethesda_game",
        display_name="Synthetic Bethesda Game",
        deployment_root=game_dir,
        exe_names=["Game.exe"],
        launch_method="direct",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
        ),
    )
    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin_registry.register(plugin)

    engine = TroubleshootingEngine()
    context = TroubleshootingContext(
        game_id="synthetic_bethesda_game",
        manager=MagicMock(),
    )

    # Patch find_proton_prefix to return prefix_dir
    with __import__("unittest.mock", fromlist=["patch"]).patch(
        "dunamodmanager.core.plugins.paths.find_proton_prefix", return_value=prefix_dir
    ):
        check = PreflightCheck(
            id="archive_invalidation",
            tool="check_archive_invalidation",
            label="Check Archive Invalidation Configuration",
        )
        res = engine.run_preflight_check(check, context)

        assert res["status"] == "pass"
        assert "Archive Invalidation is enabled" in res["message"]


def test_archive_invalidation_check_warning(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    prefix_dir = tmp_path / "prefix"
    my_games = (
        prefix_dir / "drive_c" / "users" / "steamuser" / "My Games" / "Synthetic Bethesda Game"
    )
    my_games.mkdir(parents=True)

    ini_file = my_games / "Game.ini"
    ini_file.write_text("[Archive]\r\nbInvalidateOlderFiles=0\r\n", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="synthetic_bethesda_game",
        domain_name="synthetic_bethesda_game",
        display_name="Synthetic Bethesda Game",
        deployment_root=game_dir,
        exe_names=["Game.exe"],
        launch_method="direct",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
        ),
    )
    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin_registry.register(plugin)

    engine = TroubleshootingEngine()
    context = TroubleshootingContext(
        game_id="synthetic_bethesda_game",
        manager=MagicMock(),
    )

    with __import__("unittest.mock", fromlist=["patch"]).patch(
        "dunamodmanager.core.plugins.paths.find_proton_prefix", return_value=prefix_dir
    ):
        check = PreflightCheck(
            id="archive_invalidation",
            tool="check_archive_invalidation",
            label="Check Archive Invalidation Configuration",
        )
        res = engine.run_preflight_check(check, context)

        assert res["status"] == "warning"
        assert "missing or disabled" in res["message"]
