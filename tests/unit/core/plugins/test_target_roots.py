"""Unit tests for G2 multiple named deployment targets."""

from pathlib import Path

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    TargetRootConfig,
)


def test_target_root_config_serialization() -> None:
    cfg = TargetRootConfig(
        id="documents_mods",
        label="User Documents",
        path="%USERPROFILE%/Documents/Game/Mods",
        default=False,
    )
    data = cfg.to_dict()
    assert data["id"] == "documents_mods"
    assert data["label"] == "User Documents"
    assert data["path"] == "%USERPROFILE%/Documents/Game/Mods"
    assert data["default"] is False

    restored = TargetRootConfig.from_dict(data)
    assert restored.id == cfg.id
    assert restored.label == cfg.label
    assert restored.path == cfg.path
    assert restored.default == cfg.default


def test_deployment_manifest_target_root_roundtrip(tmp_path: Path) -> None:
    manifest = DeploymentManifest(
        mod_uid="4cee8f4d-fcc1-5b66-95af-b50dead93d05",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="bin/mod.dll",
                strategy="symlink",
                source_rel_path="bin/mod.dll",
                target_root="game_root",
            ),
            DeploymentRecord(
                rel_path="Mods/package.pak",
                strategy="copy",
                source_rel_path="package.pak",
                target_root="documents_mods",
            ),
        ],
    )

    manifest_file = tmp_path / ".dmm_manifest.json"
    manifest.save(manifest_file)

    loaded = DeploymentManifest.load(manifest_file)
    assert loaded is not None
    assert len(loaded.deployed_files) == 2
    assert loaded.deployed_files[0].target_root == "game_root"
    assert loaded.deployed_files[1].target_root == "documents_mods"


def test_deployment_manifest_backwards_compatibility() -> None:
    legacy_json = """{
        "mod_uid": "26f9ae4d-cb2c-5302-8ae6-b246b2f7438b",
        "file_name": "legacy.zip",
        "deployed_files": [
            {"rel_path": "bin/legacy.dll", "strategy": "symlink"}
        ]
    }"""
    loaded = DeploymentManifest.from_json(legacy_json)
    assert len(loaded.deployed_files) == 1
    assert loaded.deployed_files[0].target_root == "game_root"


@pytest.mark.parametrize("list_form", [False, True])
def test_base_game_plugin_preserves_target_routing_after_roundtrip(
    tmp_path: Path, list_form: bool
) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    docs_dir = tmp_path / "documents"
    docs_dir.mkdir()

    roots = {
        "game_root": {"label": "Game Directory", "default": True},
        "documents_mods": {"label": "User Documents", "path": str(docs_dir)},
    }
    raw_yaml = {
        "game_id": "test_game",
        "domain_name": "test_domain",
        "display_name": "Test Game",
        "deployment_root": str(game_dir),
        "target_roots": (
            [{"id": root_id, **root} for root_id, root in roots.items()] if list_form else roots
        ),
        "deployment_rules": [
            {
                "pattern": "**/*.pak",
                "strategy": "symlink",
                "target_root": "documents_mods",
            },
            {
                "pattern": "**",
                "strategy": "copy",
                "target_root": "game_root",
            },
        ],
    }

    serialized = BaseGamePlugin.from_dict(raw_yaml).to_dict()
    assert serialized["deployment_rules"][0]["target_root"] == "documents_mods"
    assert "target_root" not in serialized["deployment_rules"][1]

    plugin = BaseGamePlugin.from_dict(serialized)
    assert plugin.target_roots["documents_mods"].label == "User Documents"
    assert plugin.target_roots["game_root"].default is True

    resolved = plugin.resolve_target_roots()
    assert resolved["game_root"] == game_dir.resolve()
    assert resolved["documents_mods"] == docs_dir.resolve()

    rule_pak = plugin.get_deployment_rule(Path("sub/test.pak"))
    assert rule_pak is not None
    assert rule_pak.target_root == "documents_mods"

    rule_other = plugin.get_deployment_rule(Path("bin/game.exe"))
    assert rule_other is not None
    assert rule_other.target_root == "game_root"


@pytest.mark.parametrize(
    "raw_id, expected", [(123456, "123456"), ("123456", "123456"), (None, None)]
)
def test_base_game_plugin_normalizes_steam_app_id_for_launch_and_serialization(
    raw_id: int | str | None, expected: str | None
) -> None:
    plugin = BaseGamePlugin.from_dict({"game_id": "test_game", "steam_app_id": raw_id})

    assert plugin.get_effective_launch_targets()[0].steam_app_id == expected
    assert plugin.to_dict()["steam_app_id"] == expected


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside.pak",
        "packs/../../outside.pak",
        "/etc/passwd",
        "C:/Windows/system32/cmd.exe",
        "packs\\evil.pak",
        "./packs/mod.pak",
        "",
    ],
)
def test_deployment_manifest_rejects_unsafe_paths(tmp_path: Path, bad_path: str) -> None:
    import json

    raw_rel = json.dumps(
        {
            "mod_uid": "26f9ae4d-cb2c-5302-8ae6-b246b2f7438b",
            "file_name": "m.zip",
            "deployed_files": [{"rel_path": bad_path, "strategy": "symlink"}],
        }
    )
    with pytest.raises(ValueError):
        DeploymentManifest.from_json(raw_rel)

    raw_src = json.dumps(
        {
            "mod_uid": "26f9ae4d-cb2c-5302-8ae6-b246b2f7438b",
            "file_name": "m.zip",
            "deployed_files": [
                {"rel_path": "packs/ok.pak", "source_rel_path": bad_path, "strategy": "symlink"}
            ],
        }
    )
    with pytest.raises(ValueError):
        DeploymentManifest.from_json(raw_src)

    manifest_file = tmp_path / ".dmm_manifest.json"
    manifest_file.write_text(raw_rel, encoding="utf-8")
    with pytest.raises(ValueError):
        DeploymentManifest.load(manifest_file)


def test_deployment_manifest_load_rejects_symlink_and_handles_corrupt_json(tmp_path: Path) -> None:
    real_file = tmp_path / "real_manifest.json"
    real_file.write_text(
        '{"mod_uid": "26f9ae4d-cb2c-5302-8ae6-b246b2f7438b", '
        '"file_name": "m.zip", "deployed_files": []}',
        encoding="utf-8",
    )
    symlink_manifest = tmp_path / ".dmm_manifest.json"
    symlink_manifest.symlink_to(real_file)

    with pytest.raises(ValueError, match="must not be a symlink"):
        DeploymentManifest.load(symlink_manifest)

    corrupt_manifest = tmp_path / "corrupt_manifest.json"
    corrupt_manifest.write_text("not valid json {{", encoding="utf-8")
    assert DeploymentManifest.load(corrupt_manifest) is None


@pytest.mark.parametrize(
    ("raw_steam_app_id", "expected"),
    [
        (123456, "123456"),
        (" 123456 ", "123456"),
        ("", None),
        ("   ", None),
        (True, None),
        (False, None),
        (["123456"], None),
    ],
)
def test_plugin_steam_app_id_normalization(raw_steam_app_id: object, expected: str | None) -> None:
    plugin = BaseGamePlugin.from_dict(
        {
            "game_id": "test_game",
            "domain_name": "testgame",
            "display_name": "Test Game",
            "steam_app_id": raw_steam_app_id,
        }
    )
    assert plugin.steam_app_id == expected


def test_plugin_target_roots_copies_instances_and_skips_malformed_list_ids() -> None:
    original_root = TargetRootConfig(id="old_id", label="Config", path="$XDG_CONFIG_HOME/game")
    plugin_from_dict = BaseGamePlugin.from_dict(
        {
            "game_id": "test_game",
            "domain_name": "testgame",
            "display_name": "Test Game",
            "target_roots": {"config": original_root},
        }
    )
    assert plugin_from_dict.target_roots["config"] is not original_root
    assert plugin_from_dict.target_roots["config"].id == "config"

    plugin_from_list = BaseGamePlugin.from_dict(
        {
            "game_id": "test_game",
            "domain_name": "testgame",
            "display_name": "Test Game",
            "target_roots": [
                {"id": "", "label": "Blank"},
                {"id": None, "label": "Null"},
                {"id": ["unhashable"], "label": "Invalid"},
                {"id": "valid_root", "label": "Valid", "path": "$XDG_CONFIG_HOME/game"},
            ],
        }
    )
    assert list(plugin_from_list.target_roots.keys()) == ["valid_root"]


def test_deployment_manifest_physical_root_roundtrip_and_mismatch_helper(tmp_path: Path) -> None:
    """Manifest records physical deployment roots and flags mismatches against a new root."""
    from dunamodmanager.core.plugins.models import has_active_deployments

    root_a = tmp_path / "game_a"
    root_b = tmp_path / "game_b"
    root_a.mkdir()
    root_b.mkdir()
    mod_stage = tmp_path / "staging" / "mod_1"
    mod_stage.mkdir(parents=True)

    manifest = DeploymentManifest(
        mod_uid="4cee8f4d-fcc1-5b66-95af-b50dead93d05",
        file_name="mod.zip",
        deployment_root=str(root_a),
        deployed_files=[
            DeploymentRecord(
                rel_path="mod.dat",
                strategy="copy",
                target_root="game_root",
                physical_root=str(root_a),
            )
        ],
    )
    manifest_file = mod_stage / ".dmm_manifest.json"
    manifest.save(manifest_file)

    loaded = DeploymentManifest.load(manifest_file)
    assert loaded is not None
    assert loaded.deployment_root == str(root_a)
    assert loaded.deployed_files[0].physical_root == str(root_a)
    assert loaded.matches_deployment_root(root_a) is True
    assert loaded.matches_deployment_root(root_b) is False
    assert loaded.deployment_root_mismatch(root_b) == (root_a.resolve(), root_b.resolve())
    assert has_active_deployments(tmp_path / "staging", root_a) is True
    assert has_active_deployments(tmp_path / "staging", root_b) is False
