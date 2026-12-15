"""Structure diagnostics follow the deployment rules rather than path casing."""

from pathlib import Path

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule


@pytest.mark.parametrize("root", ["Data", "data", "DATA"])
def test_recognized_payload_does_not_warn_for_directory_casing(tmp_path: Path, root: str):
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule("Data/**", "copy"), DeploymentRule("**", "ignore")],
    )
    (tmp_path / root).mkdir()
    (tmp_path / root / "sample.esp").write_bytes(b"payload")
    # Recipes can leave empty wrappers. They have no effect on deployment.
    (tmp_path / "Old Wrapper").mkdir()
    issues = plugin.check_mod_issues(tmp_path)
    assert issues["has_deployable_files"]
    assert issues["unrecognized_items"] == []
    (tmp_path / "unknown.bin").write_bytes(b"unknown")
    assert plugin.check_mod_issues(tmp_path)["unrecognized_items"] == ["unknown.bin"]


@pytest.mark.parametrize("name", ["fomod", "FOMod", "Fomod", "FOMOD", ".dmm_fomod"])
def test_installer_detection_preserves_choices_and_excludes_cache(tmp_path: Path, name: str):
    plugin = BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test")
    (tmp_path / name).mkdir()
    (tmp_path / name / "ModuleConfig.xml").write_text("<config/>")
    assert plugin.check_mod_issues(tmp_path)["is_fomod"] == (name != ".dmm_fomod")
