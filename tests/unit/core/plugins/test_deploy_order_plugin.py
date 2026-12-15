"""Unit tests for plugin deploy order configuration and pattern matching."""

from pathlib import Path

from dunamodmanager.core.models.enums import DeployOrderTier
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig


def test_deploy_order_config_defaults() -> None:
    config = DeployOrderConfig()
    assert config.enabled is False
    assert config.strategy == "prefix_rename"
    assert config.rule == "last_wins"
    assert config.target_patterns == []
    assert config.prefix_format == "{index:04d}_"
    assert config.step_size == 1
    assert config.format_prefix(1) == "0001_"
    assert config.is_orderable_path("archive/pc/mod/test.archive") is False


def test_deploy_order_config_serialization() -> None:
    config = DeployOrderConfig(
        enabled=True,
        strategy="prefix_rename",
        rule="first_wins",
        target_patterns=["pak/*.pak", "mods/*.pak"],
        prefix_format="z_{index:03d}_",
        step_size=5,
        conflicting_order_files=["mods/modlist.txt"],
    )
    data = config.to_dict()
    assert data["enabled"] is True
    assert data["strategy"] == "prefix_rename"
    assert data["rule"] == "first_wins"
    assert data["target_patterns"] == ["pak/*.pak", "mods/*.pak"]
    assert data["prefix_format"] == "z_{index:03d}_"
    assert data["step_size"] == 5
    assert data["conflicting_order_files"] == ["mods/modlist.txt"]

    restored = DeployOrderConfig.from_dict(data)
    assert restored.enabled is True
    assert restored.strategy == "prefix_rename"
    assert restored.rule == "first_wins"
    assert restored.target_patterns == ["pak/*.pak", "mods/*.pak"]
    assert restored.prefix_format == "z_{index:03d}_"
    assert restored.step_size == 5
    assert restored.conflicting_order_files == ["mods/modlist.txt"]
    assert restored.format_prefix(1) == "z_001_"

    # Null / empty handling
    empty_restored = DeployOrderConfig.from_dict(None)
    assert empty_restored.enabled is False


def test_deploy_order_plugin_limits_roundtrip() -> None:
    limits = {
        "medium_plugins_supported": True,
        "full_plugin_limit": 200,
        "light_plugin_limit": 1024,
        "medium_plugin_limit": 128,
    }
    plugin = BaseGamePlugin.from_dict({"deploy_order": {"strategy": "plugins_txt", **limits}})
    serialized = plugin.to_dict()
    assert {name: serialized["deploy_order"][name] for name in limits} == limits

    restored = BaseGamePlugin.from_dict(serialized).deploy_order
    assert restored.medium_plugins_supported is True
    assert restored.full_plugin_limit == 200
    assert restored.light_plugin_limit == 1024
    assert restored.medium_plugin_limit == 128


def test_deploy_order_is_orderable_path() -> None:
    config = DeployOrderConfig(
        enabled=True,
        target_patterns=[
            "archive/pc/mod/*.archive",
            "archive/pc/mod/*.xl",
        ],
    )

    assert config.is_orderable_path("archive/pc/mod/textures.archive") is True
    assert config.is_orderable_path(Path("archive/pc/mod/tweaks.xl")) is True
    assert config.is_orderable_path("archive/pc/mod/items.archive.xl") is True
    assert config.is_orderable_path("bin/x64/plugins/cyber_engine_tweaks.dll") is False
    assert config.is_orderable_path("r6/scripts/fix.reds") is False
    assert config.is_orderable_path("archive/pc/mod/nested/deep.archive") is False

    # When disabled, matches return False
    config.enabled = False
    assert config.is_orderable_path("archive/pc/mod/textures.archive") is False


def test_base_game_plugin_deploy_order_roundtrip() -> None:
    plugin = BaseGamePlugin.generic("Test Game", "testgame")
    assert plugin.deploy_order.enabled is False

    plugin.deploy_order = DeployOrderConfig(
        enabled=True,
        strategy="prefix_rename",
        rule="last_wins",
        target_patterns=["mods/*.zip"],
        prefix_format="{index:02d}_",
        step_size=20,
    )

    serialized = plugin.to_dict()
    assert "deploy_order" in serialized
    assert serialized["deploy_order"]["enabled"] is True

    restored = BaseGamePlugin.from_dict(serialized)
    assert restored.deploy_order.enabled is True
    assert restored.deploy_order.step_size == 20
    assert restored.deploy_order.format_prefix(5) == "05_"


def test_deploy_order_tier_prefix_formatting() -> None:
    config = DeployOrderConfig(
        enabled=True,
        strategy="prefix_rename",
        prefix_format="{index:04d}_",
        tail_prefix_format="~{index:04d}_",
    )
    assert config.uses_prefix_rename is True
    assert config.format_tier_prefix(DeployOrderTier.HEAD, 100) == "0100_"
    assert config.format_tier_prefix(DeployOrderTier.TAIL, 9010) == "~9010_"
    assert config.format_tier_prefix(DeployOrderTier.BODY, 1050) == ""
    assert config.format_tier_prefix("BODY", 1050) == ""
    assert config.format_tier_prefix(DeployOrderTier.UNORDERED, 10) == ""
    assert config.format_tier_prefix("UNORDERED", 10) == ""

    # Inferred tiers when tier is None
    assert config.format_tier_prefix(None, 10) == "0010_"
    assert config.format_tier_prefix(None, 1050) == "1050_"
    assert config.format_tier_prefix(None, 9050) == "~9050_"

    # When strategy != "prefix_rename" (Total Linear Mode), no file prefixes emitted
    manifest_config = DeployOrderConfig(
        enabled=True,
        strategy="plugins_txt",
        prefix_format="{index:04d}_",
        tail_prefix_format="~{index:04d}_",
    )
    assert manifest_config.uses_prefix_rename is False
    assert manifest_config.format_tier_prefix(DeployOrderTier.HEAD, 100) == ""
    assert manifest_config.format_tier_prefix(DeployOrderTier.BODY, 1000) == ""
    assert manifest_config.format_tier_prefix(DeployOrderTier.TAIL, 9000) == ""


def test_sequential_index_formatting_and_regex() -> None:
    config = DeployOrderConfig(
        enabled=True,
        strategy="sequential_index",
        sequence_format="data{index}.pak",
        auto_detect_base_index=True,
        default_start_index=0,
    )
    assert config.is_sequential_strategy is True
    assert config.renames_deployed_files is True
    assert config.uses_prefix_rename is False

    assert config.format_sequential_stem(4) == "data4"
    assert config.format_sequential_name(4) == "data4.pak"
    assert config.format_sequential_name(4, extension=".utoc") == "data4.utoc"
    assert config.format_sequential_name(4, extension=".ucas") == "data4.ucas"
    assert config.format_sequential_name(4, extension="sig") == "data4.sig"

    regex = config.get_sequence_regex()
    assert regex.match("data0.pak") is not None
    assert regex.match("data0.pak").group("index") == "0"
    assert regex.match("data4.pak").group("index") == "4"
    assert regex.match("DATA12.PAK").group("index") == "12"
    assert regex.match("data_other.pak") is None

    # Zero-padded RE Engine format
    re_config = DeployOrderConfig(
        enabled=True,
        strategy="sequential_index",
        sequence_format="re7_pak-patch_{index:03d}.pak",
    )
    assert re_config.format_sequential_stem(2) == "re7_pak-patch_002"
    assert re_config.format_sequential_name(2) == "re7_pak-patch_002.pak"
    assert re_config.format_sequential_name(2, extension=".utoc") == "re7_pak-patch_002.utoc"

    re_regex = re_config.get_sequence_regex()
    m = re_regex.match("re7_pak-patch_005.pak")
    assert m is not None
    assert m.group("index") == "005"
    assert int(m.group("index")) == 5


def test_companion_extensions_orderable_detection() -> None:
    config = DeployOrderConfig(
        enabled=True,
        strategy="prefix_rename",
        target_patterns=["Content/Paks/~mods/*.pak"],
        companion_extensions=[".utoc", ".ucas", ".sig"],
    )
    assert config.is_orderable_path("Content/Paks/~mods/MyMod_P.pak") is True
    assert config.is_orderable_path("Content/Paks/~mods/MyMod_P.utoc") is True
    assert config.is_orderable_path("Content/Paks/~mods/MyMod_P.ucas") is True
    assert config.is_orderable_path("Content/Paks/~mods/MyMod_P.sig") is True
    # Non-companion file should not match
    assert config.is_orderable_path("Content/Paks/~mods/readme.txt") is False
    assert config.is_orderable_path("Binaries/Win64/game.exe") is False
