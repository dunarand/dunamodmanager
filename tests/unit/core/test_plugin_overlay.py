"""Unit tests for PluginOverlayLoader and YAML plugin registry."""

import errno
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
from dunamodmanager.core.plugins.registry import GamePluginRegistry


@pytest.mark.parametrize("contents", ["[broken", "- not a mapping", None])
@pytest.mark.parametrize("overlay_name", ["test_game.yaml", "test_game.yml", "test_game/game.yaml"])
def test_failed_user_overlay_must_be_reloaded_before_saving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: str | None, overlay_name: str
) -> None:
    loader = PluginOverlayLoader(bundled_dir=tmp_path / "bundled", user_dir=tmp_path / "user")
    existing = loader.user_dir / overlay_name
    existing.parent.mkdir(parents=True, exist_ok=True)
    original = contents if contents is not None else "deployment_root: /existing/path"
    existing.write_text(original)
    data = {"game_id": "test_game", "domain_name": "test_game"}

    if contents is None:
        original_open = Path.open

        def deny_read(path, *args, **kwargs):
            if path == existing:
                raise PermissionError(errno.EACCES, "read access denied")
            return original_open(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "open", deny_read)
            assert loader.load_user_overlay_raw("test_game") is None
    else:
        # The save preflight also protects a file this loader has never loaded.
        with pytest.raises(ValueError, match="Reload or reset"):
            loader.save_plugin_overlay("test_game", data)

    with pytest.raises(ValueError, match="Reload or reset"):
        loader.save_plugin_overlay("TEST_GAME", data)
    assert existing.read_text() == original
    assert loader.save_plugin_overlay("other_game", {"game_id": "other_game"}).is_file()

    existing.write_text("deployment_root: /repaired/path")
    with pytest.raises(ValueError, match="Reload or reset"):
        loader.save_plugin_overlay("test_game", data)
    assert loader.load_user_overlay_raw("test_game") == {"deployment_root": "/repaired/path"}
    assert loader.save_plugin_overlay("test_game", data).is_file()


def test_failed_user_overlay_can_be_explicitly_reset(tmp_path: Path) -> None:
    loader = PluginOverlayLoader(bundled_dir=tmp_path / "bundled", user_dir=tmp_path / "user")
    existing = loader.user_dir / "test_game.yaml"
    existing.write_text("bad: [")
    assert loader.load_user_overlay_raw("test_game") is None

    assert loader.reset_plugin_to_default("test_game")
    assert not existing.exists()
    assert loader.save_plugin_overlay("test_game", {"game_id": "test_game"}) == existing


def test_registry_blocks_overlay_save_when_bundled_name_differs_from_domain(tmp_path: Path) -> None:
    loader = PluginOverlayLoader(bundled_dir=tmp_path / "bundled", user_dir=tmp_path / "user")
    bundled = loader.bundled_dir / "test_preset" / "game.yaml"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("domain_name: test_game\ngame_id: test_game\ndisplay_name: Test Game\n")
    original = loader.user_dir / "test_preset.yaml"
    original.write_text("bad: [")
    registry = GamePluginRegistry(overlay_loader=loader)

    with pytest.raises(ValueError, match="Reload or reset"):
        registry.save_plugin(registry.get_plugin("test_game"))
    assert original.read_text() == "bad: ["
    assert loader.reset_plugin_to_default("test_game")
    assert not original.exists()
    assert registry.save_plugin(registry.get_plugin("test_game")).is_file()


def test_registry_reads_previous_snapshot_during_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loader = PluginOverlayLoader(bundled_dir=tmp_path / "bundled", user_dir=tmp_path / "user")
    for domain in ("test_game", "other_game"):
        loader.save_plugin_overlay(
            domain, {"domain_name": domain, "game_id": domain, "display_name": domain}
        )
    registry = GamePluginRegistry(overlay_loader=loader)
    payload = {"domain_name": "test_game", "game_id": "test_game", "display_name": "New Name"}
    loader.save_plugin_overlay("test_game", payload)
    waiting = threading.Event()
    finish = threading.Event()
    load = loader.load_resolved_plugin_data

    def hold_reload(domain):
        waiting.set()
        assert finish.wait(timeout=5)
        return load(domain)

    monkeypatch.setattr(loader, "load_resolved_plugin_data", hold_reload)
    with ThreadPoolExecutor() as pool:
        reloaded = pool.submit(registry.reload_all)
        try:
            assert waiting.wait(timeout=5)
            snapshot = pool.submit(registry.get_all_plugins).result(timeout=5)
            assert [plugin.domain_name for plugin in snapshot] == ["other_game", "test_game"]
            assert registry.get_plugin("test_game").display_name == "test_game"
            assert registry.get_template("test_game").domain_name == "test_game"
        finally:
            finish.set()
        reloaded.result(timeout=5)
    assert registry.get_plugin("New Name").domain_name == "test_game"
    assert len(registry.get_all_plugins()) == 2


def test_deleting_corrupt_overlay_externally_allows_save_after_reload(tmp_path: Path) -> None:
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    game_dir = bundled / "test_game"
    game_dir.mkdir(parents=True)
    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {"game_id": "test_game", "domain_name": "test_game", "display_name": "Test"}
        ),
        encoding="utf-8",
    )
    user.mkdir(parents=True)
    corrupt = user / "test_game.yaml"
    corrupt.write_text("deployment_root: [unterminated\n", encoding="utf-8")

    loader = PluginOverlayLoader(bundled_dir=bundled, user_dir=user)
    assert loader.load_user_overlay_raw("test_game") is None
    with pytest.raises(ValueError, match="Reload or reset"):
        loader.save_plugin_overlay(
            "test_game", {"domain_name": "test_game", "cover_url": "https://x"}
        )

    corrupt.unlink()
    assert loader.load_user_overlay_raw("test_game") is None
    saved = loader.save_plugin_overlay(
        "test_game", {"game_id": "test_game", "domain_name": "test_game", "cover_url": "https://x"}
    )
    assert saved.is_file()


def test_plugin_overlay_loader_bundled_and_user_merge(tmp_path: Path) -> None:
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_bundled = bundled_dir / "test_game"
    game_bundled.mkdir(parents=True)

    base_yaml = {
        "game_id": "Test Game",
        "domain_name": "test_game",
        "display_name": "Test Game",
        "deployment_root": None,
        "steam_app_id": "1091500",
        "exe_names": ["TestGame.exe"],
    }
    with open(game_bundled / "game.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(base_yaml, f)

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)

    # 1. Bundled only
    data = loader.load_resolved_plugin_data("test_game")
    assert data is not None
    assert data["domain_name"] == "test_game"
    assert data["deployment_root"] is None

    # 2. Save user overlay with custom deployment root
    modified = dict(data)
    modified["deployment_root"] = "/custom/test_game/path"
    saved_path = loader.save_plugin_overlay("test_game", modified)
    assert saved_path.is_file()

    # Verify user YAML contains ONLY the sparse delta
    with open(saved_path, encoding="utf-8") as f:
        user_yaml_data = yaml.safe_load(f)
    assert user_yaml_data == {"deployment_root": "/custom/test_game/path"}

    # 3. Reload resolved: merged properly
    resolved = loader.load_resolved_plugin_data("test_game")
    assert resolved is not None
    assert resolved["deployment_root"] == "/custom/test_game/path"
    assert resolved["steam_app_id"] == "1091500"

    # 4. Reset to default: deletes user override
    assert loader.reset_plugin_to_default("test_game") is True
    assert not saved_path.exists()
    reset_data = loader.load_resolved_plugin_data("test_game")
    assert reset_data is not None
    assert reset_data["deployment_root"] is None


def test_plugin_registry_integration(tmp_path: Path) -> None:
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_bundled = bundled_dir / "test_game"
    game_bundled.mkdir(parents=True)

    base_yaml = {
        "game_id": "Test Game",
        "domain_name": "test_game",
        "display_name": "Test Game",
        "deployment_root": None,
        "steam_app_id": "1091500",
        "exe_names": ["TestGame.exe"],
    }
    with open(game_bundled / "game.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(base_yaml, f)

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg = GamePluginRegistry(plugins_dir=user_dir, overlay_loader=loader)

    plugin = reg.get_plugin("Test Game")
    assert plugin.domain_name == "test_game"
    assert plugin.deployment_root is None

    # Modify plugin and save
    plugin.deployment_root = Path("/games/test_game")
    reg.save_plugin(plugin)

    # Re-instantiate registry
    reg2 = GamePluginRegistry(plugins_dir=user_dir, overlay_loader=loader)
    plugin2 = reg2.get_plugin("Test Game")
    assert plugin2.deployment_root == Path("/games/test_game")


def test_save_plugin_blocks_reserved_generic_and_identity_collisions(tmp_path: Path) -> None:
    """Reserved generic template, duplicate domains/game_ids, and display aliases cannot collide."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule, TargetRootConfig

    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    generic_dir = bundled_dir / "generic"
    generic_dir.mkdir(parents=True)
    (generic_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "Generic Game",
                "domain_name": "generic",
                "display_name": "Generic Game",
                "deployment_rules": [{"pattern": "**", "strategy": "symlink"}],
            }
        ),
        encoding="utf-8",
    )
    orig_dir = bundled_dir / "origslug"
    orig_dir.mkdir(parents=True)
    (orig_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "Orig Game",
                "domain_name": "origslug",
                "display_name": "Sample Title",
                "target_roots": {"bundled_docs": {"label": "Docs", "path": "Docs"}},
                "deployment_rules": [{"pattern": "Data/**", "strategy": "copy"}],
            }
        ),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg = GamePluginRegistry(overlay_loader=loader)

    # Reserved generic cannot be overwritten
    with pytest.raises(ValueError, match="generic"):
        reg.save_plugin(
            BaseGamePlugin(
                game_id="Hijack",
                domain_name="generic",
                display_name="Hijack",
                deployment_root=tmp_path / "g_hijack",
                deployment_rules=[DeploymentRule(pattern="Hijack/**", strategy="copy")],
            )
        )
    assert reg.get_plugin("totally_unknown_game").deployment_root is None

    # Save first custom game
    g1 = tmp_path / "g1"
    g2 = tmp_path / "g2"
    reg.save_plugin(
        BaseGamePlugin(
            game_id="g1",
            domain_name="alpha",
            display_name="Alpha One",
            deployment_root=g1,
            staging_root=tmp_path / "stg1",
        ),
        create_only=True,
    )
    # Case-insensitive domain overwrite rejected
    with pytest.raises(ValueError, match="already exists"):
        reg.save_plugin(
            BaseGamePlugin(
                game_id="g2",
                domain_name="Alpha",
                display_name="Alpha Two",
                deployment_root=g2,
            ),
            create_only=True,
        )
    assert reg.find_plugin("alpha") is not None
    assert reg.find_plugin("alpha").deployment_root == g1  # type: ignore[union-attr]

    # Duplicate game_id across distinct domains rejected
    with pytest.raises(ValueError, match="identifier"):
        reg.save_plugin(
            BaseGamePlugin(
                game_id="g1",
                domain_name="beta",
                display_name="Beta",
                deployment_root=g2,
            )
        )

    # Custom domain matching bundled display_name does NOT inherit bundled target_roots
    reg.save_plugin(
        BaseGamePlugin(
            game_id="custom_alias",
            domain_name="sampletitle",
            display_name="Custom Alias",
            deployment_root=tmp_path / "g_alias",
            target_roots={"game_root": TargetRootConfig(id="game_root", label="Root")},
            deployment_rules=[DeploymentRule(pattern="Data/**", strategy="copy")],
        ),
        create_only=True,
    )
    reopened = GamePluginRegistry(
        overlay_loader=PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    )
    alias_plugin = reopened.find_plugin("sampletitle")
    assert alias_plugin is not None
    assert "bundled_docs" not in alias_plugin.target_roots


@pytest.mark.parametrize(
    "layout",
    ["samplegame/game.yaml", "samplegame.yml", "legacy_alias.yaml"],
)
def test_non_canonical_overlays_retired_on_save_and_reset(tmp_path: Path, layout: str) -> None:
    """Saving updates canonical YAML and retires non-canonical overlays on save and reset."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "samplegame"
    game_dir.mkdir(parents=True)
    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "samplegame",
                "domain_name": "samplegame",
                "display_name": "Sample Game",
                "launch_method": "steam",
            }
        ),
        encoding="utf-8",
    )
    old_file = user_dir / layout
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.write_text(
        yaml.safe_dump(
            {
                "domain_name": "samplegame",
                "deployment_root": str(tmp_path / "old_path"),
                "launch_method": "proton",
            }
        ),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg = GamePluginRegistry(overlay_loader=loader)
    loaded = reg.find_plugin("samplegame")
    assert loaded is not None
    assert loaded.deployment_root == tmp_path / "old_path"

    loaded.deployment_root = tmp_path / "new_path"
    loaded.launch_method = "direct"
    reg.save_plugin(loaded)
    assert (user_dir / "samplegame.yaml").is_file()
    assert not old_file.exists()

    assert reg.delete_plugin("samplegame") is True
    reopened = GamePluginRegistry(
        overlay_loader=PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    )
    reset_plugin = reopened.find_plugin("samplegame")
    assert reset_plugin is not None
    assert reset_plugin.deployment_root is None
    assert reset_plugin.launch_method == "steam"


@pytest.mark.parametrize(
    "bad_overlay",
    [
        {"deployment_rules": None},
        {"allowed_custom_folders": None},
        {"internal_version": "not_an_int"},
        {"deployment_root": "relative/game"},
        {"staging_root": "relative/staging"},
    ],
)
def test_wrong_typed_and_relative_overlay_fields_preserve_bundled_plugin(
    tmp_path: Path, bad_overlay: dict[str, object]
) -> None:
    """Schema/type errors and relative paths record overlay errors and block overwrites."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "bgame"
    game_dir.mkdir(parents=True)
    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "bgame",
                "domain_name": "bgame",
                "display_name": "Bundled Game",
                "deployment_rules": [{"pattern": "Mods/**", "strategy": "copy"}],
            }
        ),
        encoding="utf-8",
    )
    user_dir.mkdir(parents=True)
    overlay_path = user_dir / "bgame.yaml"
    original_text = yaml.safe_dump(bad_overlay)
    overlay_path.write_text(original_text, encoding="utf-8")

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg = GamePluginRegistry(overlay_loader=loader)

    found = reg.find_plugin("bgame")
    assert found is not None
    assert any(p.domain_name == "bgame" for p in reg.get_all_plugins())
    assert loader.get_overlay_error("bgame") is not None
    with pytest.raises(ValueError, match="Reload or reset"):
        reg.save_plugin(found)
    assert overlay_path.read_text(encoding="utf-8") == original_text


def test_sparse_delta_persists_removed_target_root_and_empty_entry_mapping(tmp_path: Path) -> None:
    """Deleting target_roots entries and clearing deploy_order.entry_mapping survive reopen."""
    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "delgame"
    game_dir.mkdir(parents=True)
    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "delgame",
                "domain_name": "delgame",
                "display_name": "Del Game",
                "target_roots": {
                    "game_root": {"label": "Game Root", "default": True},
                    "appdata": {"label": "AppData", "path": "%LOCALAPPDATA%/Sample"},
                },
                "deploy_order": {
                    "enabled": True,
                    "entry_mapping": {"root": "Mods", "item": "Mod"},
                },
                "deployment_rules": [{"pattern": "Mods/**", "strategy": "copy"}],
            }
        ),
        encoding="utf-8",
    )
    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg = GamePluginRegistry(overlay_loader=loader)
    plugin = reg.find_plugin("delgame")
    assert plugin is not None
    plugin.target_roots.pop("appdata")
    plugin.deploy_order.entry_mapping = {}
    plugin.deployment_rules = []
    reg.save_plugin(plugin)

    reopened = GamePluginRegistry(
        overlay_loader=PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    )
    reloaded = reopened.find_plugin("delgame")
    assert reloaded is not None
    assert list(reloaded.target_roots.keys()) == ["game_root"]
    assert reloaded.deploy_order.entry_mapping == {}
    assert reloaded.deployment_rules == []


def test_save_plugin_force_replace_preserves_prior_overlay_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Force-replacing a corrupt or customized overlay keeps the prior file intact on ENOSPC."""
    from dunamodmanager.core.plugins import overlay as overlay_mod

    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    game_dir = bundled_dir / "atomicgame"
    game_dir.mkdir(parents=True)
    (game_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {"game_id": "atomicgame", "domain_name": "atomicgame", "display_name": "Atomic Game"}
        ),
        encoding="utf-8",
    )
    user_dir.mkdir(parents=True)
    overlay_path = user_dir / "atomicgame.yaml"
    original = f"deployment_root: {tmp_path / 'existing'}\nlaunch_method: proton\n"
    overlay_path.write_text(original, encoding="utf-8")

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    reg = GamePluginRegistry(overlay_loader=loader)
    plugin = reg.find_plugin("atomicgame")
    assert plugin is not None

    def fail_write(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(overlay_mod, "atomic_write_yaml", fail_write)
    with pytest.raises(OSError) as exc:
        reg.save_plugin(plugin, force_replace=True)
    assert exc.value.errno == errno.ENOSPC
    assert overlay_path.read_text(encoding="utf-8") == original


def test_concurrent_save_plugin_keeps_registry_and_disk_in_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serialized save_plugin ensures memory and disk always agree on the winning save."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    loader = PluginOverlayLoader(bundled_dir=tmp_path / "bundled", user_dir=tmp_path / "user")
    reg = GamePluginRegistry(overlay_loader=loader)
    p_v1 = BaseGamePlugin(
        game_id="race",
        domain_name="race",
        display_name="Race",
        deployment_root=tmp_path / "d1",
        launch_method="proton",
    )
    p_v2 = BaseGamePlugin(
        game_id="race",
        domain_name="race",
        display_name="Race",
        deployment_root=tmp_path / "d2",
        launch_method="direct",
    )
    entered = threading.Event()
    release = threading.Event()
    orig_save = loader.save_plugin_overlay

    def slow_save(domain, data, **kwargs):
        if data.get("launch_method") == "proton":
            entered.set()
            assert release.wait(timeout=5)
        return orig_save(domain, data, **kwargs)

    monkeypatch.setattr(loader, "save_plugin_overlay", slow_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(reg.save_plugin, p_v1)
        assert entered.wait(timeout=5)
        f2 = pool.submit(reg.save_plugin, p_v2)
        release.set()
        f1.result(timeout=5)
        f2.result(timeout=5)

    reopened = GamePluginRegistry(
        overlay_loader=PluginOverlayLoader(
            bundled_dir=tmp_path / "bundled", user_dir=tmp_path / "user"
        )
    )
    on_disk = reopened.find_plugin("race")
    in_memory = reg.find_plugin("race")
    assert on_disk is not None and in_memory is not None
    assert on_disk.deployment_root == in_memory.deployment_root
    assert on_disk.launch_method == in_memory.launch_method


def test_save_plugin_blocks_deployment_root_change_with_active_deployments(
    tmp_path: Path,
) -> None:
    """Changing deployment_root is refused when active deployments exist."""
    from dataclasses import replace

    from dunamodmanager.core.config import AppConfig
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
    from dunamodmanager.core.state import StateManager

    cfg = AppConfig(
        config_dir=tmp_path / "cfg",
        state_manager=StateManager(tmp_path / "state"),
    )
    cfg.staging_root = tmp_path / "staging"
    loader = PluginOverlayLoader(bundled_dir=tmp_path / "bundled", user_dir=tmp_path / "user")
    reg = GamePluginRegistry(overlay_loader=loader)
    cfg._registry = reg

    root_a = tmp_path / "game_a"
    root_b = tmp_path / "game_b"
    plugin = BaseGamePlugin(
        game_id="active_game",
        domain_name="active_game",
        display_name="Active Game",
        deployment_root=root_a,
    )
    reg.save_plugin(plugin, app_config=cfg)

    mod_stage = cfg.staging_root / "active_game" / "mod_1"
    mod_stage.mkdir(parents=True)
    DeploymentManifest(
        mod_uid="4cee8f4d-fcc1-5b66-95af-b50dead93d05",
        file_name="sample.zip",
        deployment_root=str(root_a),
        deployed_files=[DeploymentRecord(rel_path="mod.dat", strategy="copy")],
    ).save(mod_stage / ".dmm_manifest.json")

    with pytest.raises(ValueError, match="disable deployed mods"):
        reg.save_plugin(replace(plugin, deployment_root=root_b), app_config=cfg)
    assert reg.find_plugin("active_game").deployment_root == root_a  # type: ignore[union-attr]

    # Changing staging_root while mods are deployed must also be blocked.
    custom_staging = tmp_path / "custom_staging"
    with pytest.raises(ValueError, match="staging directory"):
        reg.save_plugin(replace(plugin, staging_root=custom_staging), app_config=cfg)
    assert reg.find_plugin("active_game").staging_root is None  # type: ignore[union-attr]

    # Explicit plugin.staging_root is checked even when app_config is omitted.
    custom_game = BaseGamePlugin(
        game_id="custom_staged",
        domain_name="custom_staged",
        display_name="Custom Staged",
        deployment_root=tmp_path / "game_c",
        staging_root=custom_staging,
    )
    reg.save_plugin(custom_game)
    c_mod = custom_staging / "mod_c"
    c_mod.mkdir(parents=True)
    DeploymentManifest(
        mod_uid="4cee8f4d-fcc1-5b66-95af-b50dead93d06",
        file_name="custom.zip",
        deployment_root=str(tmp_path / "game_c"),
        deployed_files=[DeploymentRecord(rel_path="c.dat", strategy="copy")],
    ).save(c_mod / ".dmm_manifest.json")
    with pytest.raises(ValueError, match="staging directory"):
        reg.save_plugin(replace(custom_game, staging_root=tmp_path / "other_staging"))
    assert reg.find_plugin("custom_staged").staging_root == custom_staging  # type: ignore[union-attr]


def test_lazy_registry_loads_only_user_overlays_until_catalog_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default registry init avoids parsing unconfigured bundled plugins."""
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    for idx in range(3):
        game_dir = bundled / f"sample_game_{idx}"
        game_dir.mkdir(parents=True)
        (game_dir / "game.yaml").write_text(
            yaml.safe_dump(
                {
                    "domain_name": f"sample_game_{idx}",
                    "game_id": f"Sample Game {idx}",
                    "display_name": f"Sample Game {idx}",
                    "deployment_root": None,
                }
            ),
            encoding="utf-8",
        )
    dep_root = tmp_path / "installed_0"
    dep_root.mkdir()
    user.mkdir()
    (user / "sample_game_0.yaml").write_text(
        yaml.safe_dump({"deployment_root": str(dep_root)}),
        encoding="utf-8",
    )

    loader = PluginOverlayLoader(bundled_dir=bundled, user_dir=user)
    loaded_domains: list[str] = []
    orig_load = loader.load_resolved_plugin_data

    def tracking_load(identifier: str):
        loaded_domains.append(identifier)
        return orig_load(identifier)

    monkeypatch.setattr(loader, "load_resolved_plugin_data", tracking_load)
    registry = GamePluginRegistry(overlay_loader=loader)

    assert loaded_domains == ["sample_game_0"]
    assert [p.domain_name for p in registry.get_configured_plugins()] == ["sample_game_0"]
    assert loaded_domains == ["sample_game_0"]

    all_plugins = registry.get_all_plugins()
    assert [p.domain_name for p in all_plugins] == [
        "sample_game_0",
        "sample_game_1",
        "sample_game_2",
    ]


def test_default_bundled_index_resolves_single_plugin_and_missing_without_full_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On-demand lookups against default bundled plugins parse at most one YAML."""
    import builtins

    from dunamodmanager.core.plugins import overlay as overlay_mod

    monkeypatch.setattr(overlay_mod, "_BUNDLED_PATH_CACHE", {})
    monkeypatch.setattr(overlay_mod, "_BUNDLED_CANONICAL_PATH_CACHE", {})
    monkeypatch.setattr(overlay_mod, "_BUNDLED_INDEX_BUILT", False)
    monkeypatch.setattr(overlay_mod, "_BUNDLED_INDEX_DATA", None)
    monkeypatch.setattr(overlay_mod, "_BUNDLED_INDEX_LOADED", False)
    monkeypatch.setattr(overlay_mod, "_BUNDLED_RAW_CACHE", {})

    bundled_root = overlay_mod.DEFAULT_BUNDLED_PLUGINS_DIR.resolve()
    bundled_yaml_reads: list[Path] = []
    orig_open = builtins.open

    def tracking_open(file, *args, **kwargs):
        if isinstance(file, (str, Path)):
            path = Path(file)
            if path.name == "game.yaml":
                try:
                    resolved = path.resolve()
                    if resolved.is_relative_to(bundled_root):
                        bundled_yaml_reads.append(resolved)
                except OSError:
                    pass
        return orig_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", tracking_open)

    loader = PluginOverlayLoader(user_dir=tmp_path / "user")
    loaded_domains: list[str] = []
    orig_load = loader.load_resolved_plugin_data

    def tracking_load(identifier: str):
        loaded_domains.append(identifier)
        return orig_load(identifier)

    monkeypatch.setattr(loader, "load_resolved_plugin_data", tracking_load)
    registry = GamePluginRegistry(overlay_loader=loader)

    assert bundled_yaml_reads == []
    assert loaded_domains == []
    assert registry.find_plugin("definitely_nonexistent_game_xyz") is None
    assert bundled_yaml_reads == []
    assert loaded_domains == []

    first_domain = loader.discover_bundled_domain_names()[0]
    found = registry.find_plugin(first_domain)
    assert found is not None
    assert found.domain_name.lower() == first_domain.lower()
    assert len(bundled_yaml_reads) == 1
    assert loaded_domains == [first_domain]
