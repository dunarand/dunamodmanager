"""Unit tests for starter plugin generation and engine template auto-suggestion."""

from pathlib import Path

import pytest

from dunamodmanager.core.constants.starters import STARTER_TYPES
from dunamodmanager.core.plugins.starters import (
    build_starter_plugin,
    suggest_starter_template,
)


@pytest.mark.parametrize(
    ("setup_paths", "expected"),
    [
        ([], "generic"),
        (["BepInEx/plugins"], "unity-bepinex"),
        (["Game_Data/Managed"], "unity-bepinex"),
        (["UnityPlayer.dll"], "unity-bepinex"),
        (["MelonLoader/Mods", "Game_Data/Managed"], "unity-melonloader-umm"),
        (["SampleProject/Binaries/Win64"], "unreal-engine"),
        (["SampleProject/Content/Paks"], "unreal-engine"),
        (["Engine/Binaries"], "unreal-engine"),
        (["reframework/plugins"], "re-engine"),
        (["re_chunk_000.pak"], "re-engine"),
        (["Data/master.esm"], "bethesda-creation-engine"),
        (["Data/assets.bsa"], "bethesda-creation-engine"),
    ],
)
def test_suggest_starter_template_detects_engine_markers(
    tmp_path: Path, setup_paths: list[str], expected: str
) -> None:
    game_dir = tmp_path / "synthetic_game"
    game_dir.mkdir()
    for rel in setup_paths:
        target = game_dir / rel
        if "." in target.name:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()
        else:
            target.mkdir(parents=True, exist_ok=True)

    assert suggest_starter_template(game_dir) == expected


def test_suggest_starter_template_handles_missing_directory(tmp_path: Path) -> None:
    assert suggest_starter_template(tmp_path / "does_not_exist") == "generic"


@pytest.mark.parametrize("template", STARTER_TYPES)
def test_build_starter_plugin_applies_template_and_overrides(tmp_path: Path, template: str) -> None:
    game_dir = tmp_path / "synthetic_root"
    game_dir.mkdir()
    plugin = build_starter_plugin(
        domain="syntheticgame",
        template=template,
        display_name="Synthetic Game",
        deployment_root=game_dir,
        steam_app_id="424242",
        cover_url="https://example.invalid/cover.jpg",
        exe_names=["synthetic.exe"],
        preferred_exe="synthetic.exe",
        domains={"nexus": "syntheticgame", "thunderstore": None},
        game_id="Synthetic Game",
    )

    assert plugin.domain_name == "syntheticgame"
    assert plugin.display_name == "Synthetic Game"
    assert plugin.game_id == "Synthetic Game"
    assert plugin.deployment_root == game_dir
    assert plugin.steam_app_id == "424242"
    assert plugin.cover_url == "https://example.invalid/cover.jpg"
    assert plugin.exe_names == ["synthetic.exe"]
    assert plugin.preferred_exe == "synthetic.exe"
    assert plugin.domains["nexus"] == "syntheticgame"
    assert len(plugin.deployment_rules) > 0
    if template == "unity-bepinex":
        assert any(rule.pattern == "BepInEx/**" for rule in plugin.deployment_rules)
        assert any(override.id == "bepinex" for override in plugin.proxy_overrides)
        assert len(plugin.archive_transforms) >= 1


def test_build_starter_plugin_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="Invalid starter parameters"):
        build_starter_plugin("tools", "generic", "Reserved Domain")
    with pytest.raises(ValueError, match="Invalid starter parameters"):
        build_starter_plugin("validgame", "nonexistent-template", "Bad Template")
