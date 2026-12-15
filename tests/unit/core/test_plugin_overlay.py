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
