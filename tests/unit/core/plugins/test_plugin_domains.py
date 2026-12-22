"""Unit tests for storefront ``domains`` schema, migration, overlay, registry, and validator."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import yaml

from dunamodmanager.core.plugins.base import KNOWN_STOREFRONT_DOMAINS, BaseGamePlugin
from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
from dunamodmanager.core.plugins.registry import GamePluginRegistry


def _load_validate_game_yaml():
    script_path = Path(__file__).resolve().parents[4] / "scripts" / "validate_plugin.py"
    spec = importlib.util.spec_from_file_location("validate_plugin_module", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.validate_game_yaml


def test_storefront_helpers_normalization_and_urls() -> None:
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="testgame",
        display_name="Test Game",
        domains={
            "CustomStore": "  custom-slug  ",
            "Nexus": " nexus-slug ",
            "thunderstore": "   ",
        },
    )

    assert KNOWN_STOREFRONT_DOMAINS == ("nexus", "thunderstore")
    assert plugin.KNOWN_STOREFRONT_DOMAINS == ("nexus", "thunderstore")
    assert plugin.domains == {
        "customstore": "custom-slug",
        "nexus": "nexus-slug",
        "thunderstore": None,
    }
    assert plugin.nexus_domain == "nexus-slug"
    assert plugin.thunderstore_community is None
    assert plugin.get_storefront_domain("NEXUS") == "nexus-slug"
    assert plugin.get_storefront_domain("customstore") == "custom-slug"
    assert plugin.get_storefront_domain("unknown") is None

    assert plugin.get_storefront_url("nexus") == "https://www.nexusmods.com/nexus-slug"
    assert plugin.get_storefront_url("thunderstore") is None
    assert plugin.get_storefront_url("customstore") is None
    assert plugin.configured_storefronts() == ["nexus", "customstore"]

    plugin.thunderstore_community = "  ts-slug  "
    assert plugin.thunderstore_community == "ts-slug"
    assert plugin.get_storefront_url("thunderstore") == "https://thunderstore.io/c/ts-slug/"
    assert plugin.configured_storefronts() == ["nexus", "thunderstore", "customstore"]

    plugin.thunderstore_community = "   "
    assert plugin.thunderstore_community is None
    assert plugin.domains["thunderstore"] is None


def test_from_dict_and_to_dict_migration_rules() -> None:
    legacy = BaseGamePlugin.from_dict(
        {
            "game_id": "Sample Game",
            "domain_name": "samplegame",
            "display_name": "Sample Game",
            "thunderstore_community": " sample-ts ",
        }
    )
    assert legacy.domains == {"nexus": "samplegame", "thunderstore": "sample-ts"}
    serialized = legacy.to_dict()
    assert serialized["domains"] == {"nexus": "samplegame", "thunderstore": "sample-ts"}
    assert "thunderstore_community" not in serialized

    generic_legacy = BaseGamePlugin.from_dict(
        {
            "game_id": "Generic",
            "domain_name": "generic",
            "display_name": "Generic",
        }
    )
    assert generic_legacy.domains == {"nexus": None, "thunderstore": None}

    explicit_cleared = BaseGamePlugin.from_dict(
        {
            "game_id": "Sample Game",
            "domain_name": "samplegame",
            "display_name": "Sample Game",
            "domains": {"thunderstore": None},
            "thunderstore_community": "legacy-ts",
        }
    )
    assert explicit_cleared.domains == {"nexus": None, "thunderstore": None}

    mixed_fallback = BaseGamePlugin.from_dict(
        {
            "game_id": "Sample Game",
            "domain_name": "samplegame",
            "display_name": "Sample Game",
            "domains": {"nexus": "custom-nexus"},
            "thunderstore_community": "legacy-ts",
        }
    )
    assert mixed_fallback.domains == {"nexus": "custom-nexus", "thunderstore": "legacy-ts"}

    generic = BaseGamePlugin.generic()
    assert generic.domains == {"nexus": None, "thunderstore": None}


def test_overlay_loader_migrates_legacy_thunderstore_community_with_zero_data_loss(
    tmp_path: Path,
) -> None:
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    (bundled_dir / "testgame").mkdir(parents=True)
    user_dir.mkdir(parents=True)

    (bundled_dir / "testgame" / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "Test Game",
                "domain_name": "testgame",
                "display_name": "Test Game",
                "domains": {"nexus": "testgame", "thunderstore": "bundled-ts"},
            }
        ),
        encoding="utf-8",
    )
    (user_dir / "testgame.yaml").write_text(
        yaml.safe_dump({"thunderstore_community": "user-ts"}),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    resolved = loader.load_resolved_plugin_data("testgame")
    assert resolved is not None
    assert resolved["domains"] == {"nexus": "testgame", "thunderstore": "user-ts"}
    assert "thunderstore_community" not in resolved

    # Clearing thunderstore_community to null in legacy user overlay clears bundled thunderstore
    (user_dir / "testgame.yaml").write_text(
        yaml.safe_dump({"thunderstore_community": None}),
        encoding="utf-8",
    )
    cleared = loader.load_resolved_plugin_data("testgame")
    assert cleared is not None
    assert cleared["domains"] == {"nexus": "testgame", "thunderstore": None}
    assert "thunderstore_community" not in cleared

    # Saving cleared thunderstore writes sparse delta without thunderstore_community
    plugin = BaseGamePlugin.from_dict(cleared)
    saved_path = loader.save_plugin_overlay("testgame", plugin.to_dict())
    saved_yaml = yaml.safe_load(saved_path.read_text(encoding="utf-8"))
    assert saved_yaml["domains"] == {"thunderstore": None}
    assert "thunderstore_community" not in saved_yaml


def test_overlay_loader_handles_legacy_bundled_without_redundant_delta(tmp_path: Path) -> None:
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    (bundled_dir / "testgame").mkdir(parents=True)
    user_dir.mkdir(parents=True)

    (bundled_dir / "testgame" / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "Test Game",
                "domain_name": "testgame",
                "display_name": "Test Game",
                "thunderstore_community": "bundled-ts",
            }
        ),
        encoding="utf-8",
    )
    (user_dir / "testgame.yaml").write_text(
        yaml.safe_dump({"thunderstore_community": "user-ts"}),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    resolved = loader.load_resolved_plugin_data("testgame")
    assert resolved is not None
    plugin = BaseGamePlugin.from_dict(resolved)
    assert plugin.domains == {"nexus": "testgame", "thunderstore": "user-ts"}

    # Resetting thunderstore back to bundled value produces no domains or legacy delta
    plugin.thunderstore_community = "bundled-ts"
    saved_path = loader.save_plugin_overlay("testgame", plugin.to_dict())
    saved_yaml = yaml.safe_load(saved_path.read_text(encoding="utf-8"))
    assert "domains" not in saved_yaml
    assert "thunderstore_community" not in saved_yaml


def test_registry_find_plugin_matches_all_storefront_domains(tmp_path: Path) -> None:
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    bundled_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    registry = GamePluginRegistry(plugins_dir=user_dir, overlay_loader=loader)
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="canonical_id",
        display_name="Test Game",
        domains={"nexus": "nexus-alias", "thunderstore": "ts-alias", "custom": "custom-alias"},
    )
    registry.register(plugin)

    assert registry.find_plugin("NEXUS-ALIAS") is plugin
    assert registry.find_plugin("ts-alias") is plugin
    assert registry.find_plugin("Custom-Alias") is plugin
    assert registry.find_plugin("missing-alias") is None


def test_validate_game_yaml_domains_schema(tmp_path: Path) -> None:
    validate_game_yaml = _load_validate_game_yaml()

    def _write_yaml(name: str, payload: dict[str, Any]) -> Path:
        path = tmp_path / name
        path.write_text(yaml.safe_dump(payload), encoding="utf-8")
        return path

    base_payload: dict[str, Any] = {
        "schema_version": 1,
        "game_id": "Test Game",
        "domain_name": "testgame",
        "display_name": "Test Game",
    }

    valid = _write_yaml(
        "valid.yaml",
        {**base_payload, "domains": {"nexus": "testgame", "thunderstore": None}},
    )
    assert validate_game_yaml(valid) == []

    non_dict = _write_yaml("non_dict.yaml", {**base_payload, "domains": ["nexus"]})
    assert any("must be a dict" in err for err in validate_game_yaml(non_dict))

    bad_key = _write_yaml("bad_key.yaml", {**base_payload, "domains": {"NexusMods": "testgame"}})
    assert any("^[a-z0-9_-]+$" in err for err in validate_game_yaml(bad_key))

    empty_val = _write_yaml("empty_val.yaml", {**base_payload, "domains": {"nexus": "   "}})
    assert any(
        "must be null or a valid slug matching ^[A-Za-z0-9_-]+$" in err
        for err in validate_game_yaml(empty_val)
    )

    for bad_slug in (
        "bad slug",
        "../escape",
        "a/b",
        "slug?x=1",
        "slug#frag",
        "https://example.com/x",
    ):
        bad_slug_yaml = _write_yaml(
            "bad_slug.yaml", {**base_payload, "domains": {"nexus": bad_slug}}
        )
        assert any("valid slug" in err for err in validate_game_yaml(bad_slug_yaml))

    legacy = _write_yaml("legacy.yaml", {**base_payload, "thunderstore_community": "test-ts"})
    assert validate_game_yaml(legacy) == []


def test_get_storefront_url_rejects_unsafe_slugs() -> None:
    """Storefront URL builder rejects slugs containing spaces, paths, queries, or full URLs."""
    for bad_slug in (
        "has space",
        "../other",
        "path/inject",
        "slug?query=1",
        "slug#hash",
        "https://www.nexusmods.com/sample",
    ):
        plugin = BaseGamePlugin(
            game_id="Unsafe Slug Game",
            domain_name="unsafeslug",
            display_name="Unsafe Slug Game",
            domains={"nexus": bad_slug, "thunderstore": bad_slug},
        )
        assert plugin.get_storefront_url("nexus") is None
        assert plugin.get_storefront_url("thunderstore") is None


def test_partial_bundled_domains_does_not_write_null_delta_on_unrelated_save(
    tmp_path: Path,
) -> None:
    """Saving an unrelated setting on partial bundled domains must not mask future storefronts."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "partialgame"
    game_dir.mkdir(parents=True)
    user_dir.mkdir()

    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "Partial Game",
                "domain_name": "partialgame",
                "display_name": "Partial Game",
                "domains": {"nexus": "partialgame"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    resolved = loader.load_resolved_plugin_data("partialgame")
    assert resolved is not None
    plugin = BaseGamePlugin.from_dict(resolved)
    plugin.steam_app_id = "999999"

    saved_path = loader.save_plugin_overlay("partialgame", plugin.to_dict())
    raw_overlay = yaml.safe_load(saved_path.read_text(encoding="utf-8"))
    assert "domains" not in raw_overlay
    assert raw_overlay.get("steam_app_id") == "999999"


def test_malformed_non_dict_user_overlay_domains_preserves_bundled_defaults(
    tmp_path: Path,
) -> None:
    """A malformed non-dict domains value in a user overlay must not wipe bundled domains."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "tsonlygame"
    game_dir.mkdir(parents=True)
    user_dir.mkdir()

    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "TS Only Game",
                "domain_name": "tsonlygame",
                "display_name": "TS Only Game",
                "domains": {"nexus": None, "thunderstore": "ts-only-slug"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (user_dir / "tsonlygame.yaml").write_text(
        yaml.safe_dump({"domains": "corrupted"}, sort_keys=False),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    resolved = loader.load_resolved_plugin_data("tsonlygame")
    assert resolved is not None
    plugin = BaseGamePlugin.from_dict(resolved)
    assert plugin.nexus_domain is None
    assert plugin.thunderstore_community == "ts-only-slug"


def test_create_from_template_does_not_leak_template_domains(tmp_path: Path) -> None:
    """Creating a new game from a non-generic template must reset storefront domains."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    tpl_dir = bundled_dir / "templategame"
    tpl_dir.mkdir(parents=True)
    user_dir.mkdir()

    (tpl_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "Template Game",
                "domain_name": "templategame",
                "display_name": "Template Game",
                "domains": {"nexus": "template-nexus", "thunderstore": "template-ts"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    registry = GamePluginRegistry(overlay_loader=loader)
    created = registry.create_from_template(
        game_id="New Game",
        domain_name="newgame",
        display_name="New Game",
        template_name="templategame",
    )
    assert created.nexus_domain is None
    assert created.thunderstore_community is None


def test_find_plugin_prefers_display_name_over_storefront_alias(tmp_path: Path) -> None:
    """A storefront alias on one plugin must not shadow another plugin's display_name."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    bundled_dir.mkdir()
    user_dir.mkdir()

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    registry = GamePluginRegistry(overlay_loader=loader)
    first = BaseGamePlugin(
        game_id="first_game",
        domain_name="first_game",
        display_name="First Game",
        domains={"nexus": "first_game", "thunderstore": "shared-alias"},
    )
    second = BaseGamePlugin(
        game_id="second_game",
        domain_name="second_game",
        display_name="shared-alias",
        domains={"nexus": "second_game", "thunderstore": None},
    )
    registry.register(first)
    registry.register(second)

    assert registry.find_plugin("shared-alias") is second
