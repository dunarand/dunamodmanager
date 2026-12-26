"""Unit tests for ID-aware archive transform overlays, validation, guardrails, and rule builders."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dunamodmanager.core.plugins.archive_transforms import (
    ArchiveTransformOrigin,
    analyze_archive_transform_warnings,
    apply_archive_transform_overrides,
    build_rule_from_template,
    build_transform_rule_from_recipe,
    classify_transform_rule,
    compute_archive_transform_overrides,
    slugify_rule_id,
    validate_archive_transform_overrides,
    validate_archive_transform_rule,
    validate_archive_transforms,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformMapping,
    ArchiveTransformRule,
    DeploymentRule,
)
from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
from dunamodmanager.core.plugins.registry import GamePluginRegistry
from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine


def _rule_dict(
    rule_id: str,
    name: str,
    match: str,
    to: str,
    *,
    has_any: list[str] | None = None,
    missing_all: list[str] | None = None,
    enabled: bool = True,
) -> dict:
    rule = ArchiveTransformRule(
        id=rule_id,
        name=name,
        enabled=enabled,
        when=ArchiveTransformCondition(
            has_any=has_any or [match],
            missing_all=missing_all or ["Content/**"],
        ),
        route=[ArchiveTransformMapping(match=match, to=to)],
    )
    return rule.to_dict()


def test_sparse_overlay_round_trip_and_upstream_update_preservation(tmp_path: Path) -> None:
    """User disable/custom overrides persist sparsely and do not shadow future bundled updates."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "test_game"
    game_dir.mkdir(parents=True)

    bundled_a = _rule_dict("bundled_a", "Bundled A", "*.pak", "Content/Paks/~mods")
    bundled_b = _rule_dict("bundled_b", "Bundled B", "*.lua", "Content/Scripts")
    base_yaml = {
        "schema_version": 1,
        "game_id": "Test Game",
        "domain_name": "test_game",
        "display_name": "Test Game",
        "deployment_rules": [{"pattern": "Content/**", "strategy": "symlink"}],
        "archive_transforms": [bundled_a, bundled_b],
    }
    (game_dir / "game.yaml").write_text(yaml.safe_dump(base_yaml), encoding="utf-8")

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg = GamePluginRegistry(plugins_dir=user_dir, overlay_loader=loader)

    # Saving without changing transforms writes no archive_transform_overrides
    plugin = reg.get_plugin("test_game")
    plugin.deployment_root = tmp_path / "game"
    saved_path = reg.save_plugin(plugin)
    saved_yaml = yaml.safe_load(saved_path.read_text(encoding="utf-8"))
    assert "archive_transforms" not in saved_yaml
    assert "archive_transform_overrides" not in saved_yaml

    # Disable bundled_b and prepend a custom rule
    custom_rule = ArchiveTransformRule(
        id="custom_pak",
        name="Custom Special Pak",
        when=ArchiveTransformCondition(has_any=["special/*.pak"], missing_all=["Content/**"]),
        route=[ArchiveTransformMapping(match="special/*.pak", to="Content/Paks/Special")],
    )
    plugin.archive_transforms = [
        custom_rule,
        plugin.archive_transforms[0],
        ArchiveTransformRule.from_dict({**bundled_b, "enabled": False}),
    ]
    reg.save_plugin(plugin)

    saved_yaml = yaml.safe_load(saved_path.read_text(encoding="utf-8"))
    assert "archive_transforms" not in saved_yaml
    overrides = saved_yaml["archive_transform_overrides"]
    assert overrides["disabled"] == ["bundled_b"]
    assert [r["id"] for r in overrides["rules"]] == ["custom_pak"]
    # Default order is [custom..., bundled...] so no explicit order field is needed
    assert "order" not in overrides

    # Simulate an upstream DMM update: bundled_a destination improved + new bundled_c shipped
    bundled_a_v2 = _rule_dict("bundled_a", "Bundled A v2", "*.pak", "Content/Paks/Mods")
    bundled_c = _rule_dict("bundled_c", "Bundled C", "*.cfg", "Content/Config")
    base_yaml["archive_transforms"] = [bundled_a_v2, bundled_b, bundled_c]
    (game_dir / "game.yaml").write_text(yaml.safe_dump(base_yaml), encoding="utf-8")

    loader2 = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg2 = GamePluginRegistry(plugins_dir=user_dir, overlay_loader=loader2)
    reloaded = reg2.get_plugin("test_game")

    assert [r.id for r in reloaded.archive_transforms] == [
        "custom_pak",
        "bundled_a",
        "bundled_b",
        "bundled_c",
    ]
    assert reloaded.archive_transforms[1].route[0].to == "Content/Paks/Mods"
    assert reloaded.archive_transforms[2].enabled is False
    assert reloaded.archive_transforms[3].enabled is True


def test_explicit_order_override_preserves_newly_shipped_bundled_rules() -> None:
    """When user reorders rules explicitly, newly added bundled rules still activate."""
    bundled = [
        _rule_dict("r1", "Rule 1", "*.a", "Mods/A"),
        _rule_dict("r2", "Rule 2", "*.b", "Mods/B"),
    ]
    reordered = [bundled[1], bundled[0]]
    delta = compute_archive_transform_overrides(bundled, reordered)
    assert delta == {"order": ["r2", "r1"]}
    assert apply_archive_transform_overrides(bundled, delta) == reordered

    # Upstream adds r3
    bundled_v2 = [*bundled, _rule_dict("r3", "Rule 3", "*.c", "Mods/C")]
    merged = apply_archive_transform_overrides(bundled_v2, delta)
    assert [r["id"] for r in merged] == ["r2", "r1", "r3"]


def test_legacy_full_list_override_still_loads_and_migrates_on_save(tmp_path: Path) -> None:
    """Hand-written legacy archive_transforms list overlays still work and migrate cleanly."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "test_game"
    game_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    bundled_rule = _rule_dict("bundled_a", "Bundled A", "*.pak", "Content/Paks")
    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "Test Game",
                "domain_name": "test_game",
                "display_name": "Test Game",
                "archive_transforms": [bundled_rule],
            }
        ),
        encoding="utf-8",
    )
    legacy_custom = _rule_dict("legacy_custom", "Legacy Custom", "*.bin", "Content/Bin")
    (user_dir / "test_game.yaml").write_text(
        yaml.safe_dump({"archive_transforms": [bundled_rule, legacy_custom]}),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg = GamePluginRegistry(plugins_dir=user_dir, overlay_loader=loader)
    loaded = reg.get_plugin("test_game")
    assert [r.id for r in loaded.archive_transforms] == ["bundled_a", "legacy_custom"]

    reg.save_plugin(loaded)
    persisted = yaml.safe_load((user_dir / "test_game.yaml").read_text(encoding="utf-8"))
    assert "archive_transforms" not in persisted
    assert persisted["archive_transform_overrides"]["order"] == ["bundled_a", "legacy_custom"]
    assert [r["id"] for r in persisted["archive_transform_overrides"]["rules"]] == ["legacy_custom"]


def test_overlay_loader_exposes_corrupt_and_validation_diagnostics(tmp_path: Path) -> None:
    """PluginOverlayLoader surfaces corrupt YAML errors and override validation warnings."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "test_game"
    game_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "Test Game",
                "domain_name": "test_game",
                "display_name": "Test Game",
                "archive_transforms": [_rule_dict("b1", "B1", "*.pak", "Mods")],
            }
        ),
        encoding="utf-8",
    )
    overlay_path = user_dir / "test_game.yaml"
    overlay_path.write_text("bad: [\n", encoding="utf-8")

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    assert loader.load_resolved_plugin_data("test_game") is not None
    assert loader.get_overlay_error("test_game") is not None

    # Replace with readable YAML containing an unknown field inside archive_transform_overrides
    overlay_path.write_text(
        yaml.safe_dump({"archive_transform_overrides": {"unknown_key": True, "disabled": ["b1"]}}),
        encoding="utf-8",
    )
    resolved = loader.load_resolved_plugin_data("test_game")
    assert resolved is not None
    assert loader.get_overlay_error("test_game") is None
    warnings = loader.get_overlay_validation_warnings("test_game")
    assert any("unknown field 'unknown_key'" in w for w in warnings)
    assert resolved["archive_transforms"][0]["enabled"] is False


@pytest.mark.parametrize(
    "bad_dest",
    ["../escape", "Mods/../../etc", "/abs/path", r"Mods\sub", "C:/Windows", "Mods\x00evil"],
)
def test_validation_rejects_unsafe_route_destinations(bad_dest: str) -> None:
    rule = ArchiveTransformRule(
        id="unsafe_rule",
        name="Unsafe",
        when=ArchiveTransformCondition(has_any=["*.pak"]),
        route=[ArchiveTransformMapping(match="*.pak", to=bad_dest)],
    )
    errors = validate_archive_transform_rule(rule)
    assert errors


def test_validation_allows_dot_destination_and_rejects_duplicate_ids_and_bad_schema() -> None:
    valid_dot = ArchiveTransformRule(
        id="root_rule",
        name="Root Rule",
        when=ArchiveTransformCondition(has_any=["*.ini"]),
        route=[ArchiveTransformMapping(match="*.ini", to=".")],
    )
    assert validate_archive_transform_rule(valid_dot) == []
    assert validate_archive_transform_rule(valid_dot, existing_ids={"root_rule"})

    dup_errors = validate_archive_transforms(
        [
            _rule_dict("dup_id", "First", "*.pak", "Mods"),
            _rule_dict("dup_id", "Second", "*.lua", "Scripts"),
        ]
    )
    assert any("duplicates rule id 'dup_id'" in err for err in dup_errors)

    misindented_errors = validate_archive_transforms(
        [{"id": "bad", "name": "Bad", "missing_all": ["Data/**"], "match": "*.pak"}]
    )
    assert any("under 'when'" in err for err in misindented_errors)
    assert any("under 'route'" in err for err in misindented_errors)

    assert validate_archive_transform_overrides("not-a-dict")
    assert validate_archive_transform_overrides({"disabled": [123]})


def test_guardrail_warnings_detect_common_pitfalls() -> None:
    empty_rule = ArchiveTransformRule(id="empty", name="Empty Rule")
    broad_first = ArchiveTransformRule(
        id="broad",
        name="Broad Catchall",
        when=ArchiveTransformCondition(has_any=["**/*.pak"]),
        route=[ArchiveTransformMapping(match="*", to="Mods/{bogus_token}")],
    )
    dll_unguarded = ArchiveTransformRule(
        id="bare_dll",
        name="Bare DLL",
        when=ArchiveTransformCondition(has_any=["*.dll"]),
        route=[ArchiveTransformMapping(match="*.dll", to="Plugins")],
    )

    warnings = analyze_archive_transform_warnings([empty_rule, broad_first, dll_unguarded])
    codes = {(w.rule_id, w.code) for w in warnings}
    assert ("empty", "empty_when") in codes
    assert ("empty", "empty_route") in codes
    assert ("broad", "unknown_token") in codes
    assert ("broad", "broad_before_specific") in codes
    assert ("bare_dll", "bare_dll_unguarded") in codes


def test_starter_templates_emit_no_archive_transform_guardrail_warnings() -> None:
    from dunamodmanager.core.constants.starters import STARTER_TYPES
    from dunamodmanager.core.plugins.starters import build_starter_plugin

    for template in STARTER_TYPES:
        plugin = build_starter_plugin("syntheticgame", template, "Synthetic Game")
        warnings = analyze_archive_transform_warnings(plugin.archive_transforms)
        assert warnings == [], f"Unexpected warnings for starter '{template}': {warnings}"


def test_origin_classification_templates_and_recipe_promotion() -> None:
    bundled = ArchiveTransformRule.from_dict(_rule_dict("b1", "Bundled", "*.pak", "Content/Paks"))
    bundled_map = {"b1": bundled}

    assert classify_transform_rule(bundled, bundled_map).origin == ArchiveTransformOrigin.BUNDLED
    modified = ArchiveTransformRule.from_dict(_rule_dict("b1", "Bundled Edited", "*.pak", "Mods"))
    assert classify_transform_rule(modified, bundled_map).origin == ArchiveTransformOrigin.MODIFIED
    custom = ArchiveTransformRule.from_dict(_rule_dict("c1", "Custom", "*.bin", "Bin"))
    assert classify_transform_rule(custom, bundled_map).origin == ArchiveTransformOrigin.CUSTOM

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[
            DeploymentRule(pattern="Content/Paks/**", strategy="symlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
    )
    assert slugify_rule_id("My Rule!", {"my_rule"}) == "my_rule_2"

    for tpl_id in ("route_extension", "remap_subfolder", "wrap_loose_files", "blank"):
        tpl = build_rule_from_template(tpl_id, set(), plugin)
        assert tpl.id
        if tpl_id != "blank":
            assert tpl.route
            assert tpl.when.has_any

    promoted = build_transform_rule_from_recipe(
        folder_mappings={
            "Wrapper/armor.pak": "Content/Paks/~mods",
            "Wrapper/extra_dir": "Content/Extra",
        },
        root_subfolder="Wrapper",
        plugin=plugin,
        existing_ids={"sample_mod"},
        staged_dirs=["Wrapper/extra_dir"],
        mod_title="Sample Mod",
    )
    assert promoted.id == "sample_mod_2"
    assert promoted.unwrap_single_folder is True
    assert "*.pak" in promoted.when.has_any
    assert "extra_dir/**" in promoted.when.has_any
    assert "Content/**" in promoted.when.missing_all
    assert {(r.match, r.to) for r in promoted.route} == {
        ("*.pak", "Content/Paks/~mods"),
        ("extra_dir/**", "Content/Extra"),
    }


def test_overlay_handles_case_insensitive_ids_removed_modified_disabled_and_malformed_types(
    tmp_path: Path,
) -> None:
    """Case-insensitive IDs, removed/disabled bundled rules, and malformed YAML degrade safely."""
    bundled = [
        _rule_dict("Bundled_A", "Bundled A", "*.pak", "Mods/A", enabled=True),
        _rule_dict("Bundled_B", "Bundled B", "*.lua", "Mods/B", enabled=False),
        _rule_dict("Bundled_C", "Bundled C", "*.cfg", "Mods/C", enabled=True),
    ]

    # Case-insensitive disable, remove, override, and order
    merged = apply_archive_transform_overrides(
        bundled,
        {
            "disabled": ["bundled_a"],
            "removed": ["BUNDLED_C"],
            "rules": [
                {
                    "id": "bundled_b",
                    "name": "Bundled B Re-enabled",
                    "enabled": True,
                    "when": {"has_any": ["*.lua"], "missing_all": ["Content/**"]},
                    "route": [{"match": "*.lua", "to": "Mods/B2"}],
                }
            ],
            "order": ["  bundled_b  ", "BUNDLED_A"],
        },
    )
    assert [r["id"] for r in merged] == ["Bundled_B", "Bundled_A"]
    assert merged[0].get("enabled", True) is True
    assert merged[0]["route"][0]["to"] == "Mods/B2"
    assert merged[1].get("enabled") is False

    # Round-trip diff for modified+disabled bundled rule, re-enabled bundled rule, and removed rule
    delta = compute_archive_transform_overrides(bundled, merged)
    assert delta["removed"] == ["Bundled_C"]
    assert delta["disabled"] == ["Bundled_A"]
    assert apply_archive_transform_overrides(bundled, delta) == merged

    # Bundled rule with enabled=False default reports differs_from_bundled_enabled accurately
    bundled_objs = {r["id"]: ArchiveTransformRule.from_dict(r) for r in bundled}
    status_same = classify_transform_rule(ArchiveTransformRule.from_dict(bundled[1]), bundled_objs)
    assert status_same.is_bundled and not status_same.differs_from_bundled_enabled
    status_flipped = classify_transform_rule(
        ArchiveTransformRule.from_dict({**bundled[1], "enabled": True}), bundled_objs
    )
    assert status_flipped.differs_from_bundled_enabled is True

    # Malformed override field types (None, int, scalar string) never crash or iterate characters
    safe_merged = apply_archive_transform_overrides(
        bundled,
        {
            "disabled": "Bundled_A",
            "removed": None,
            "rules": [
                {
                    "id": "custom_null_fields",
                    "name": "Custom",
                    "description": None,
                    "when": {"has_any": None, "missing_all": "bad"},
                    "route": [{"match": "*.pak", "to": "Mods", "exclude": None}],
                }
            ],
            "order": 123,
        },
    )
    assert any(
        r["id"] == "custom_null_fields" and r.get("description", "") == "" for r in safe_merged
    )
    assert any(r["id"] == "Bundled_A" and r.get("enabled", True) is True for r in safe_merged)


def test_overlay_warnings_clear_on_reset_delete_and_resolve_bundled_aliases(
    tmp_path: Path,
) -> None:
    """Validation warnings resolve across dir-name vs domain aliases and clear on reset/removal."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "test_preset"
    game_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "Test Game",
                "domain_name": "test_game",
                "display_name": "Test Game",
                "archive_transforms": [_rule_dict("b1", "B1", "*.pak", "Mods")],
            }
        ),
        encoding="utf-8",
    )
    (user_dir / "test_preset.yaml").write_text(
        yaml.safe_dump({"archive_transform_overrides": {"bogus": 1}}),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    assert loader.load_resolved_plugin_data("test_preset") is not None
    # Alias lookup by domain_name succeeds even when loaded via bundled dir name
    assert loader.get_overlay_validation_warnings("test_game")

    # Reset clears stale warnings
    assert loader.reset_plugin_to_default("test_game") is True
    assert loader.get_overlay_validation_warnings("test_game") == []
    assert loader.get_overlay_validation_warnings("test_preset") == []

    # Removing overlay via context manager also clears warnings
    (user_dir / "test_game.yaml").write_text(
        yaml.safe_dump({"archive_transform_overrides": {"bogus": 2}}),
        encoding="utf-8",
    )
    assert loader.load_user_overlay_raw("test_game") is not None
    assert loader.get_overlay_validation_warnings("test_game")
    with loader.removing_plugin_overlay(("test_game",)):
        pass
    assert loader.get_overlay_validation_warnings("test_game") == []


def test_recipe_promotion_same_top_level_root_guards(tmp_path: Path) -> None:
    """Same-top-level-root mappings emit destination-specific guards."""
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[
            DeploymentRule(pattern="Content/Paks/**", strategy="symlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
    )

    rule = build_transform_rule_from_recipe(
        folder_mappings={
            "Content/Loose/armor.pak": "Content/Paks/~mods",
            "Content/SubDir": "Content/TargetDir",
        },
        root_subfolder=None,
        plugin=plugin,
        existing_ids=set(),
        staged_dirs=["Content/SubDir"],
        mod_title="Sample Mod",
    )

    assert "Content/**" not in rule.when.missing_all
    assert "Content/Paks/~mods/**" in rule.when.missing_all
    assert "Content/TargetDir/**" in rule.when.missing_all

    plugin.archive_transforms = [rule]
    engine = ArchiveTransformEngine()

    # Non-canonical staging directory sharing the same top-level root should match
    loose_stage = tmp_path / "loose_stage"
    (loose_stage / "Content" / "Loose").mkdir(parents=True)
    (loose_stage / "Content" / "Loose" / "armor.pak").write_bytes(b"pak")

    matched = engine.evaluate_transforms(
        loose_stage, plugin, "00000000-0000-0000-0000-000000000001", "Sample Mod"
    )
    assert matched is not None
    assert matched.auto_transform_id == rule.id
    assert matched.folder_mappings.get("Content/Loose/armor.pak") == "Content/Paks/~mods"

    # Already-canonical staging directory should NOT match or double-nest
    canonical_stage = tmp_path / "canonical_stage"
    (canonical_stage / "Content" / "Paks" / "~mods").mkdir(parents=True)
    (canonical_stage / "Content" / "Paks" / "~mods" / "armor.pak").write_bytes(b"pak")

    assert (
        engine.evaluate_transforms(
            canonical_stage, plugin, "00000000-0000-0000-0000-000000000002", "Sample Mod"
        )
        is None
    )

    # Fallback canonical guards must also exclude colliding source top-level segments
    enclosing_rule = build_transform_rule_from_recipe(
        folder_mappings={"Content/Loose/armor.pak": "Content/Loose"},
        root_subfolder=None,
        plugin=plugin,
        existing_ids=set(),
        mod_title="Enclosing Mod",
    )
    assert "Content/**" not in enclosing_rule.when.missing_all
