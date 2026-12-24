"""Integration tests for manual staging recipe editing, preview, exclusions, and reset."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.recipe_plan import (
    FolderMappingCollisionError,
    build_transformation_plan,
)
from dunamodmanager.core.services.staging_recipe_service import (
    EXCLUDED_USER_BACKUP_DIR,
    StagingRecipeService,
)
from dunamodmanager.core.staging import get_mod_staging_dir
from dunamodmanager.gui.controllers.mod_actions.lifecycle import LifecycleActionsMixin
from dunamodmanager.gui.mod_details.configuration_section import (
    ModConfigurationSection,
    _resolve_excluded_file_paths,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog

TEST_GAME = "test_game"
TEST_UID = "11111111-2222-3333-4444-555555555555"
SAMPLE_ARCHIVE = "sample.zip"
SAMPLE_TITLE = "Sample"


def _write_zip(path: Path, entries: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in entries.items():
            zf.writestr(name, content)


def _payload_files(directory: Path) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    if not directory.is_dir():
        return result
    for root, _, files in os.walk(directory):
        for name in files:
            p = Path(root) / name
            rel = p.relative_to(directory).as_posix()
            if any(part.startswith(".dmm_") for part in rel.split("/")):
                continue
            result[rel] = p.read_bytes()
    return result


def _verify_manifest_matches_game(staging_dir: Path, game_dir: Path) -> Any:
    from dunamodmanager.core.staging import DeploymentManifest

    manifest = DeploymentManifest.load(staging_dir / ".dmm_manifest.json")
    assert manifest is not None, f"Missing manifest in {staging_dir}"
    for record in manifest.deployed_files:
        rel = record.rel_path
        game_file = game_dir / rel
        assert game_file.is_file(), f"Missing deployed file for manifest entry: {rel}"
        if record.sha256:
            actual_sha = hashlib.sha256(game_file.read_bytes()).hexdigest()
            assert actual_sha == record.sha256, f"Hash mismatch for {rel}"
    return manifest


def _reopen_db_snapshot(
    db_path: Path, game_id: str, mod_uid: str, file_name: str
) -> dict[str, Any]:
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from dunamodmanager.core.db.manager import DatabaseManager\n"
        "db = DatabaseManager(Path(sys.argv[1]))\n"
        "try:\n"
        "    recipes = db.recipes.get_all_recipes_for_mod(sys.argv[2], sys.argv[3])\n"
        "    rows = [{'profile_id': r.profile_id, 'variant_key': r.variant_key, "
        "'root_subfolder': r.root_subfolder, 'excluded_patterns': r.excluded_patterns, "
        "'folder_mappings': r.folder_mappings} for r in recipes]\n"
        "    status = db.get_local_file_status(sys.argv[2], sys.argv[4])\n"
        "    print(json.dumps({'recipes': rows, 'status': status}))\n"
        "finally:\n"
        "    db.close()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(db_path), game_id, mod_uid, file_name],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def _sync_bg(task, on_success=None, on_error=None, **_kwargs):
    try:
        res = task()
    except Exception as exc:
        if on_error is not None:
            on_error(exc)
            return
        raise
    if on_success is not None:
        on_success(res)


class _DummyController(LifecycleActionsMixin):
    def __init__(self, manager: Any, window: Any) -> None:
        self.manager = manager
        self.window = window
        self.toasts: list[str] = []

    def show_toast(self, message: str) -> None:
        self.toasts.append(message)

    def _lifecycle_context_current(self, _game_name: str) -> bool:
        return True


def _build_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entries: dict[str, bytes]):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    dl_dir = tmp_path / "downloads" / TEST_GAME
    dl_dir.mkdir(parents=True)
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    db_path = tmp_path / "state.db"

    plugin = BaseGamePlugin(
        game_id=TEST_GAME,
        domain_name=TEST_GAME,
        display_name="Test Game",
        deployment_root=game_dir,
        staging_root=staging_root / TEST_GAME,
        deployment_rules=[DeploymentRule(pattern="*", strategy="copy")],
    )
    plugin_registry._plugins[TEST_GAME] = plugin

    cfg = AppConfig()
    cfg.db_path = db_path
    cfg.downloaded_mods_root = tmp_path / "downloads"
    cfg.staging_root = staging_root
    cfg.game_paths = {TEST_GAME: str(game_dir)}
    cfg.active_game = TEST_GAME
    monkeypatch.setattr("dunamodmanager.core.config.config", cfg, raising=False)
    monkeypatch.setattr("dunamodmanager.core.staging.config", cfg)
    monkeypatch.setattr("dunamodmanager.core.manager.config", cfg)

    db = DatabaseManager(db_path)
    manager = ModManager(db=db)
    manager._config = cfg

    archive_path = dl_dir / SAMPLE_ARCHIVE
    _write_zip(archive_path, entries)

    db.profiles.create_profile(TEST_GAME, "default", "Default")
    db.profiles.set_active_profile(TEST_GAME, "default")
    db.profiles.create_profile(TEST_GAME, "alt_profile", "Alt Profile")
    identity = db.identities.get_or_create(
        ProviderModReference(TEST_GAME, ModSourceType.NEXUS, "101")
    )
    mod_uid = str(identity.mod_uid)
    db.save_local_file(TEST_GAME, mod_uid, SAMPLE_ARCHIVE, ModStatus.DOWNLOADED)

    staging_dir = get_mod_staging_dir(TEST_GAME, mod_uid, SAMPLE_TITLE, file_name=SAMPLE_ARCHIVE)
    manager.stage_mod(TEST_GAME, mod_uid, SAMPLE_TITLE, SAMPLE_ARCHIVE)
    variant_key = StagingRecipe.make_variant_key(SAMPLE_TITLE, SAMPLE_ARCHIVE)

    return SimpleNamespace(
        tmp_path=tmp_path,
        game_dir=game_dir,
        dl_dir=dl_dir,
        staging_root=staging_root,
        staging_dir=staging_dir,
        archive_path=archive_path,
        db_path=db_path,
        db=db,
        cfg=cfg,
        manager=manager,
        mod_uid=mod_uid,
        variant_key=variant_key,
        plugin=plugin,
    )


def _standard_entries() -> dict[str, bytes]:
    return {
        "A/x.dat": b"A",
        "B/x.dat": b"B",
        "keep.dat": b"K",
        "dir/keep.dat": b"D",
        "[a].dat": b"L",
        "a.dat": b"a",
    }


def _cleanup_plugin() -> None:
    plugin_registry._plugins.pop(TEST_GAME, None)


def _invoke_editor_apply(
    env: Any,
    *,
    root_variant: str = "",
    folder_mappings: dict[str, str] | None = None,
    clean_unselected: bool = False,
    profile_specific: bool = False,
    deploy: bool = False,
    existing_recipe: StagingRecipe | None = None,
    source_archive_hash: str | None = None,
    all_top_level_subdirs: set[str] | None = None,
    item_status: str = ModStatus.DISABLED,
) -> tuple[list[str], bool]:
    errors: list[str] = []
    succeeded = False
    mod_item = ModItem(
        mod_uid=env.mod_uid,
        source="nexus",
        provider_mod_id="101",
        title=SAMPLE_TITLE,
        active_file_name=SAMPLE_ARCHIVE,
    )
    mod_item.update_file_status(SAMPLE_ARCHIVE, item_status)
    parent = SimpleNamespace(show_toast=lambda msg: errors.append(str(msg)))

    receiver = SimpleNamespace(
        manager=env.manager,
        game_name=TEST_GAME,
        game_domain=TEST_GAME,
        mod_item=mod_item,
        staging_dir=env.staging_dir,
        active_profile_id="default",
        _profile_switch=SimpleNamespace(get_active=lambda: profile_specific),
        _discovered_categories={},
        _category_selections={},
        _category_targets={},
        _folder_mappings=dict(folder_mappings or {}),
        _clean_unselected=clean_unselected,
        _all_top_level_subdirs=set(all_top_level_subdirs or ()),
        _existing_recipe=existing_recipe,
        _selected_root_variant=root_variant,
        _source_archive_hash=source_archive_hash,
        _btn_save_recipe=MagicMock(),
        _btn_save_and_deploy=MagicMock(),
        _is_destroyed=False,
        _allow_close=False,
        on_applied_callback=None,
        get_transient_for=lambda: parent,
    )

    def _capture_bg(task, on_success=None, on_error=None, **_kw):
        nonlocal succeeded
        try:
            res = task()
        except Exception as exc:
            if on_error is not None:
                on_error(exc)
            return
        succeeded = True
        if on_success is not None:
            on_success(res)

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.run_in_background", side_effect=_capture_bg
    ):
        RecipeEditorDialog._on_apply(receiver, deploy=deploy)
    return errors, succeeded


@pytest.mark.parametrize("start_enabled", [False, True])
def test_root_elevation_without_archive_preserves_unique_staged_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_enabled: bool
) -> None:
    env = _build_env(tmp_path, monkeypatch, _standard_entries())
    try:
        if start_enabled:
            env.manager.enable_mod(TEST_GAME, env.mod_uid, SAMPLE_TITLE, SAMPLE_ARCHIVE)

        (env.staging_dir / "keep.dat").write_bytes(b"EDIT")
        (env.staging_dir / "user.ini").write_bytes(b"USER")
        before_staging = _payload_files(env.staging_dir)
        before_game = _payload_files(env.game_dir)

        scan = StagingRecipeService.inspect_mod_for_recipe_editor(
            env.manager,
            TEST_GAME,
            TEST_GAME,
            env.mod_uid,
            SAMPLE_TITLE,
            SAMPLE_ARCHIVE,
            env.staging_dir,
        )
        # Remove archive after preview before applying Save Recipe Only.
        env.archive_path.unlink()

        errors, succeeded = _invoke_editor_apply(
            env,
            root_variant="A",
            source_archive_hash=scan.source_archive_hash,
            deploy=False,
            item_status=ModStatus.ENABLED if start_enabled else ModStatus.DISABLED,
        )
        assert not succeeded
        assert errors
        assert _payload_files(env.staging_dir) == before_staging
        assert (env.staging_dir / "keep.dat").read_bytes() == b"EDIT"
        assert (env.staging_dir / "user.ini").read_bytes() == b"USER"
        assert _payload_files(env.game_dir) == before_game

        # Direct service call without archive must also refuse destructive elevation.
        direct_recipe = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            root_subfolder="A",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        with pytest.raises(FileNotFoundError, match="Source archive is required"):
            env.manager.apply_and_save_recipe(
                direct_recipe,
                env.staging_dir,
                None,
                title=SAMPLE_TITLE,
                file_name=SAMPLE_ARCHIVE,
                deploy=False,
            )

        reopened = _reopen_db_snapshot(env.db_path, TEST_GAME, env.mod_uid, SAMPLE_ARCHIVE)
        assert reopened["recipes"] == []
        expected_status = ModStatus.ENABLED if start_enabled else ModStatus.DISABLED
        assert reopened["status"] == expected_status
        assert (env.staging_dir / "keep.dat").read_bytes() == b"EDIT"
        assert (env.staging_dir / "user.ini").read_bytes() == b"USER"
        if start_enabled:
            _verify_manifest_matches_game(env.staging_dir, env.game_dir)
    finally:
        env.db.close()
        _cleanup_plugin()


def test_profile_to_global_promotion_is_atomic_on_error_and_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build_env(tmp_path, monkeypatch, _standard_entries())
    try:
        global_a = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            profile_id="",
            root_subfolder="A",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        profile_b = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            profile_id="default",
            root_subfolder="B",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        env.manager.apply_and_save_recipe(
            global_a,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=False,
        )
        env.manager.apply_and_save_recipe(
            profile_b,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )

        # 1. Inject ENOSPC at save_staging_recipe during scope switch to global.
        window = MagicMock()
        ctrl = _DummyController(env.manager, window)
        item = ModItem(
            mod_uid=env.mod_uid,
            source="nexus",
            provider_mod_id="101",
            title=SAMPLE_TITLE,
            active_file_name=SAMPLE_ARCHIVE,
        )
        real_save = env.manager.save_staging_recipe

        def _fail_enospc(_recipe):
            raise OSError(errno.ENOSPC, "No space left on device")

        with (
            patch(
                "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
                side_effect=_sync_bg,
            ),
            patch.object(env.manager, "save_staging_recipe", side_effect=_fail_enospc),
        ):
            ctrl.toggle_recipe_profile_scope(TEST_GAME, item, is_profile_specific=False)

        snap = _reopen_db_snapshot(env.db_path, TEST_GAME, env.mod_uid, SAMPLE_ARCHIVE)
        by_scope = {r["profile_id"]: r["root_subfolder"] for r in snap["recipes"]}
        assert by_scope == {"": "A", "default": "B"}

        # 2. Abrupt process exit inside save_staging_recipe must leave both rows intact.
        crash_script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "from dunamodmanager.core.config import AppConfig\n"
            "from dunamodmanager.core.db.manager import DatabaseManager\n"
            "from dunamodmanager.core.manager import ModManager\n"
            "from dunamodmanager.gui.controllers.mod_actions.lifecycle import (\n"
            "    LifecycleActionsMixin,\n"
            ")\n"
            "from dunamodmanager.gui.models import ModItem\n"
            "class Ctrl(LifecycleActionsMixin):\n"
            "    def __init__(self, m):\n"
            "        self.manager = m\n"
            "        self.window = None\n"
            "    def show_toast(self, _):\n"
            "        pass\n"
            "    def _lifecycle_context_current(self, _):\n"
            "        return True\n"
            "cfg = AppConfig()\n"
            "cfg.db_path = Path(sys.argv[1])\n"
            "db = DatabaseManager(cfg.db_path)\n"
            "mgr = ModManager(db=db)\n"
            "mgr._config = cfg\n"
            "item = ModItem(mod_uid=sys.argv[2], source='nexus', provider_mod_id='101', "
            "title='Sample', active_file_name='sample.zip')\n"
            "ctrl = Ctrl(mgr)\n"
            "with patch('dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background', "
            "side_effect=lambda t, s=None, e=None, **kw: t()), "
            "patch.object(mgr, 'save_staging_recipe', side_effect=lambda _r: os._exit(99)):\n"
            "    ctrl.toggle_recipe_profile_scope('test_game', item, is_profile_specific=False)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", crash_script, str(env.db_path), env.mod_uid],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 99

        snap_after_exit = _reopen_db_snapshot(env.db_path, TEST_GAME, env.mod_uid, SAMPLE_ARCHIVE)
        by_scope_exit = {r["profile_id"]: r["root_subfolder"] for r in snap_after_exit["recipes"]}
        assert by_scope_exit == {"": "A", "default": "B"}

        # 3. Retry succeeds cleanly and promotes B to global.
        with (
            patch(
                "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
                side_effect=_sync_bg,
            ),
            patch.object(env.manager, "save_staging_recipe", side_effect=real_save),
        ):
            ctrl.toggle_recipe_profile_scope(TEST_GAME, item, is_profile_specific=False)

        snap_final = _reopen_db_snapshot(env.db_path, TEST_GAME, env.mod_uid, SAMPLE_ARCHIVE)
        assert {r["profile_id"]: r["root_subfolder"] for r in snap_final["recipes"]} == {"": "B"}

        # 4. Repository promote_recipe_to_global rolls back atomically when upsert fails.
        env.db.save_staging_recipe(global_a)
        env.db.save_staging_recipe(profile_b)
        with (
            patch.object(
                env.db.recipes,
                "save_recipe",
                side_effect=OSError(errno.ENOSPC, "Disk full"),
            ),
            pytest.raises(OSError, match="Disk full"),
        ):
            env.db.recipes.promote_recipe_to_global(
                replace_profile_b := StagingRecipe(
                    game_id=TEST_GAME,
                    mod_uid=env.mod_uid,
                    variant_key=env.variant_key,
                    profile_id="",
                    root_subfolder="B",
                    source_archive_name=SAMPLE_ARCHIVE,
                ),
                delete_profile_id="default",
                delete_variant_key=env.variant_key,
            )
        assert replace_profile_b.profile_id == ""
        snap_repo = _reopen_db_snapshot(env.db_path, TEST_GAME, env.mod_uid, SAMPLE_ARCHIVE)
        assert {r["profile_id"]: r["root_subfolder"] for r in snap_repo["recipes"]} == {
            "": "A",
            "default": "B",
        }
    finally:
        env.db.close()
        _cleanup_plugin()


def test_scoped_reset_discloses_both_scopes_and_supports_override_only_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build_env(tmp_path, monkeypatch, _standard_entries())
    try:
        global_a = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            profile_id="",
            root_subfolder="A",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        profile_b = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            profile_id="default",
            root_subfolder="B",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        unrelated_variant = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=StagingRecipe.make_variant_key("Other", "other.zip"),
            profile_id="",
            root_subfolder="C",
            source_archive_name="other.zip",
        )
        env.manager.save_staging_recipe(unrelated_variant)
        env.manager.apply_and_save_recipe(
            global_a,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=False,
        )
        env.manager.apply_and_save_recipe(
            profile_b,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )

        # Verify confirmation dialog discloses both scopes and exposes override-only reset.
        item = ModItem(
            mod_uid=env.mod_uid,
            source="nexus",
            provider_mod_id="101",
            title=SAMPLE_TITLE,
            active_file_name=SAMPLE_ARCHIVE,
        )
        captured: dict[str, Any] = {}

        class _FakeDialog:
            def __init__(self, heading: str, body: str) -> None:
                captured["heading"] = heading
                captured["body"] = body
                captured["responses"] = []
                captured["handler"] = None

            def add_response(self, resp_id: str, label: str) -> None:
                captured["responses"].append((resp_id, label))

            def set_response_appearance(self, *_args: Any) -> None:
                pass

            def set_default_response(self, *_args: Any) -> None:
                pass

            def set_close_response(self, *_args: Any) -> None:
                pass

            def connect(self, _sig: str, handler: Any) -> None:
                captured["handler"] = handler

            def present(self, _win: Any) -> None:
                pass

        win = SimpleNamespace(mod_actions=MagicMock())
        section_stub = SimpleNamespace(
            _current_item=item,
            _active_recipe=profile_b,
            _has_global_fallback=True,
            _active_profile_name="Default",
            _bind_generation=1,
            _game_name=TEST_GAME,
            _on_recipe_applied=None,
            _get_root_window=lambda: win,
        )
        with patch(
            "dunamodmanager.gui.mod_details.configuration_section.Adw.AlertDialog.new",
            side_effect=lambda h, b: _FakeDialog(h, b),
        ):
            ModConfigurationSection._confirm_reset_configuration(section_stub)

        response_ids = [r_id for r_id, _ in captured["responses"]]
        assert "cancel" in response_ids
        assert "reset_profile" in response_ids
        assert "reset" in response_ids
        assert "Default" in captured["body"]
        assert "global" in captured["body"].lower()

        # Cancel does nothing.
        captured["handler"](None, "cancel")
        win.mod_actions.reset_mod_configuration.assert_not_called()

        # Override-only reset invokes scope="profile_only" and keeps global A intact.
        captured["handler"](None, "reset_profile")
        win.mod_actions.reset_mod_configuration.assert_called_once()
        assert win.mod_actions.reset_mod_configuration.call_args.kwargs["scope"] == "profile_only"

        env.manager.staging_recipe_service.reset_mod_configuration(
            TEST_GAME,
            env.mod_uid,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            scope="profile_only",
        )
        assert (env.staging_dir / "x.dat").read_bytes() == b"A"
        assert (env.game_dir / "x.dat").read_bytes() == b"A"
        _verify_manifest_matches_game(env.staging_dir, env.game_dir)

        snap_override = _reopen_db_snapshot(env.db_path, TEST_GAME, env.mod_uid, SAMPLE_ARCHIVE)
        sample_rows = [r for r in snap_override["recipes"] if r["variant_key"] == env.variant_key]
        assert {r["profile_id"]: r["root_subfolder"] for r in sample_rows} == {"": "A"}
        assert any(
            r["variant_key"] == unrelated_variant.variant_key for r in snap_override["recipes"]
        )

        # Re-add profile override and perform explicit shared reset.
        env.manager.apply_and_save_recipe(
            profile_b,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )
        env.manager.staging_recipe_service.reset_mod_configuration(
            TEST_GAME,
            env.mod_uid,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            scope="all",
        )
        snap_all = _reopen_db_snapshot(env.db_path, TEST_GAME, env.mod_uid, SAMPLE_ARCHIVE)
        assert not [r for r in snap_all["recipes"] if r["variant_key"] == env.variant_key]
        assert any(r["variant_key"] == unrelated_variant.variant_key for r in snap_all["recipes"])
        assert (env.game_dir / "A" / "x.dat").read_bytes() == b"A"
        assert (env.game_dir / "B" / "x.dat").read_bytes() == b"B"
    finally:
        env.db.close()
        _cleanup_plugin()


def test_elevated_file_with_same_named_root_member_uses_true_source_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = _standard_entries()
    entries["x.dat"] = b"outside"
    env = _build_env(tmp_path, monkeypatch, entries)
    try:
        recipe_a = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            root_subfolder="A",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        recipe_b = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            root_subfolder="B",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        env.manager.apply_and_save_recipe(
            recipe_a,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )
        assert (env.game_dir / "x.dat").read_bytes() == b"A"

        # Switching A -> B must yield B, not stale A misclassified against root x.dat.
        env.manager.apply_and_save_recipe(
            recipe_b,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )
        assert (env.staging_dir / "x.dat").read_bytes() == b"B"
        assert (env.game_dir / "x.dat").read_bytes() == b"B"
        _verify_manifest_matches_game(env.staging_dir, env.game_dir)

        # Resetting directly from B must restore root x.dat ("outside").
        env.manager.reset_mod_configuration(
            TEST_GAME,
            env.mod_uid,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
        )
        assert (env.staging_dir / "x.dat").read_bytes() == b"outside"
        assert (env.game_dir / "x.dat").read_bytes() == b"outside"

        # A real user edit on elevated A/x.dat must be preserved across switching to B.
        env.manager.apply_and_save_recipe(
            recipe_a,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )
        (env.staging_dir / "x.dat").write_bytes(b"USER_EDIT")
        env.manager.apply_and_save_recipe(
            recipe_b,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )
        assert (env.staging_dir / "x.dat").read_bytes() == b"USER_EDIT"
        assert (env.game_dir / "x.dat").read_bytes() == b"USER_EDIT"
    finally:
        env.db.close()
        _cleanup_plugin()


def test_changed_or_missing_archive_after_preview_refuses_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build_env(tmp_path, monkeypatch, _standard_entries())
    try:
        recipe_a = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            root_subfolder="A",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        env.manager.apply_and_save_recipe(
            recipe_a,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )
        before_staging = _payload_files(env.staging_dir)
        before_game = _payload_files(env.game_dir)

        scan = StagingRecipeService.inspect_mod_for_recipe_editor(
            env.manager,
            TEST_GAME,
            TEST_GAME,
            env.mod_uid,
            SAMPLE_TITLE,
            SAMPLE_ARCHIVE,
            env.staging_dir,
        )
        assert scan.source_archive_hash is not None

        # Replace archive with different contents lacking B.
        original_bytes = env.archive_path.read_bytes()
        _write_zip(env.archive_path, {"C/y.dat": b"C", "other.dat": b"O"})

        errors, succeeded = _invoke_editor_apply(
            env,
            root_variant="B",
            existing_recipe=recipe_a,
            source_archive_hash=scan.source_archive_hash,
            deploy=True,
            item_status=ModStatus.ENABLED,
        )
        assert not succeeded
        assert any("changed" in err.lower() for err in errors)
        assert _payload_files(env.staging_dir) == before_staging
        assert _payload_files(env.game_dir) == before_game

        # Direct re-extraction with missing selected root_subfolder must fail loudly.
        recipe_missing = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            root_subfolder="B",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        with pytest.raises(FileNotFoundError, match="does not exist"):
            env.manager.reextract_and_apply_recipe(
                env.staging_dir, env.archive_path, recipe=recipe_missing, existing_recipe=recipe_a
            )
        assert _payload_files(env.staging_dir) == before_staging

        # Restoring exact unchanged archive allows switching to B cleanly.
        env.archive_path.write_bytes(original_bytes)
        errors_ok, succeeded_ok = _invoke_editor_apply(
            env,
            root_variant="B",
            existing_recipe=recipe_a,
            source_archive_hash=scan.source_archive_hash,
            deploy=True,
            item_status=ModStatus.ENABLED,
        )
        assert succeeded_ok
        assert errors_ok == []
        assert (env.game_dir / "x.dat").read_bytes() == b"B"
        _verify_manifest_matches_game(env.staging_dir, env.game_dir)
    finally:
        env.db.close()
        _cleanup_plugin()


def test_literal_file_checkbox_exclusions_do_not_match_other_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build_env(tmp_path, monkeypatch, _standard_entries())
    try:
        ctrl = _DummyController(env.manager, MagicMock())
        item = ModItem(
            mod_uid=env.mod_uid,
            source="nexus",
            provider_mod_id="101",
            title=SAMPLE_TITLE,
            active_file_name=SAMPLE_ARCHIVE,
        )
        with (
            patch(
                "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config",
                return_value=env.cfg,
            ),
            patch(
                "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
                side_effect=_sync_bg,
            ),
        ):
            ctrl.apply_file_filter_selection(
                TEST_GAME, item, excluded_patterns=["[a].dat", "keep.dat"]
            )
        env.manager.enable_mod(TEST_GAME, env.mod_uid, SAMPLE_TITLE, SAMPLE_ARCHIVE)

        assert not (env.staging_dir / "[a].dat").exists()
        assert (env.staging_dir / "a.dat").read_bytes() == b"a"
        assert not (env.staging_dir / "keep.dat").exists()
        assert (env.staging_dir / "dir" / "keep.dat").read_bytes() == b"D"

        assert not (env.game_dir / "[a].dat").exists()
        assert (env.game_dir / "a.dat").read_bytes() == b"a"
        assert not (env.game_dir / "keep.dat").exists()
        assert (env.game_dir / "dir" / "keep.dat").read_bytes() == b"D"

        saved_recipe = env.manager.resolve_staging_recipe(
            TEST_GAME, env.mod_uid, "", SAMPLE_TITLE, SAMPLE_ARCHIVE
        )
        assert saved_recipe is not None
        assert _resolve_excluded_file_paths(
            env.manager, TEST_GAME, SAMPLE_ARCHIVE, saved_recipe
        ) == ["[a].dat", "keep.dat"]

        # Explicit glob behavior remains supported for raw pattern entries.
        glob_recipe = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            excluded_patterns=["*.dat"],
        )
        plan = build_transformation_plan(list(_standard_entries().keys()), glob_recipe)
        assert plan.resulting_files == []
        assert len(plan.dropped_files) == 6
    finally:
        env.db.close()
        _cleanup_plugin()


def test_excluded_user_edits_stay_out_of_deployment_and_recover_on_reinclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build_env(tmp_path, monkeypatch, _standard_entries())
    try:
        (env.staging_dir / "keep.dat").write_bytes(b"EDIT")
        ctrl = _DummyController(env.manager, MagicMock())
        item = ModItem(
            mod_uid=env.mod_uid,
            source="nexus",
            provider_mod_id="101",
            title=SAMPLE_TITLE,
            active_file_name=SAMPLE_ARCHIVE,
        )
        with (
            patch(
                "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config",
                return_value=env.cfg,
            ),
            patch(
                "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
                side_effect=_sync_bg,
            ),
        ):
            ctrl.apply_file_filter_selection(TEST_GAME, item, excluded_patterns=["keep.dat"])
        env.manager.enable_mod(TEST_GAME, env.mod_uid, SAMPLE_TITLE, SAMPLE_ARCHIVE)

        assert not (env.staging_dir / "keep.dat").exists()
        assert not (env.game_dir / "keep.dat").exists()
        manifest = _verify_manifest_matches_game(env.staging_dir, env.game_dir)
        assert all(record.rel_path != "keep.dat" for record in manifest.deployed_files)
        assert (env.staging_dir / EXCLUDED_USER_BACKUP_DIR / "keep.dat").read_bytes() == b"EDIT"

        # Re-including restores the exact user-edited bytes.
        with (
            patch(
                "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config",
                return_value=env.cfg,
            ),
            patch(
                "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
                side_effect=_sync_bg,
            ),
        ):
            ctrl.apply_file_filter_selection(TEST_GAME, item, excluded_patterns=[])
        assert (env.staging_dir / "keep.dat").read_bytes() == b"EDIT"
        assert (env.game_dir / "keep.dat").read_bytes() == b"EDIT"
        _verify_manifest_matches_game(env.staging_dir, env.game_dir)

        # Custom-managed files matching an exclusion stay outside active deployment too.
        custom_recipe = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            custom_managed_files=["keep.dat"],
            excluded_patterns=["literal:keep.dat"],
            source_archive_name=SAMPLE_ARCHIVE,
        )
        env.manager.apply_and_save_recipe(
            custom_recipe,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )
        assert not (env.staging_dir / "keep.dat").exists()
        assert not (env.game_dir / "keep.dat").exists()
        manifest_custom = _verify_manifest_matches_game(env.staging_dir, env.game_dir)
        assert all(record.rel_path != "keep.dat" for record in manifest_custom.deployed_files)
        assert (env.staging_dir / EXCLUDED_USER_BACKUP_DIR / "keep.dat").read_bytes() == b"EDIT"
    finally:
        env.db.close()
        _cleanup_plugin()


@pytest.mark.parametrize(
    "mappings",
    [
        {"A": "B", "B": "done"},
        {"B": "done", "A": "B"},
    ],
)
def test_chained_folder_mappings_match_preview_regardless_of_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mappings: dict[str, str]
) -> None:
    entries = {
        "A/x.dat": b"A",
        "B/y.dat": b"B",
        "keep.dat": b"K",
    }
    env = _build_env(tmp_path, monkeypatch, entries)
    try:
        sim = StagingRecipeService.simulate_recipe_preview(
            game_name=TEST_GAME,
            game_domain=TEST_GAME,
            raw_mod_uid=env.mod_uid,
            all_staged_files=sorted(entries.keys()),
            discovered_categories={},
            category_selections={},
            category_targets={},
            folder_mappings=mappings,
            clean_unselected=False,
            all_top_level_subdirs=(),
            selected_root_variant="",
            existing_recipe=None,
            fomod_installs=None,
        )
        assert sim.validation_error is None
        expected_paths = sorted(dest for _, dest, _ in sim.simulated_files)
        assert expected_paths == ["B/x.dat", "done/y.dat", "keep.dat"]

        recipe = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            recipe_type=RecipeType.FOLDER_MAP,
            folder_mappings=mappings,
            source_archive_name=SAMPLE_ARCHIVE,
        )
        env.manager.apply_and_save_recipe(
            recipe,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=True,
        )
        assert sorted(_payload_files(env.staging_dir).keys()) == expected_paths
        assert sorted(_payload_files(env.game_dir).keys()) == expected_paths
        assert (env.game_dir / "B" / "x.dat").read_bytes() == b"A"
        assert (env.game_dir / "done" / "y.dat").read_bytes() == b"B"
        _verify_manifest_matches_game(env.staging_dir, env.game_dir)

        # Collisions abort cleanly without corrupting staging.
        collision_recipe = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            recipe_type=RecipeType.FOLDER_MAP,
            folder_mappings={"A": "B"},
            source_archive_name=SAMPLE_ARCHIVE,
        )
        collide_dir = tmp_path / "collide_stage"
        collide_dir.mkdir()
        (collide_dir / "A").mkdir()
        (collide_dir / "B").mkdir()
        (collide_dir / "A" / "same.dat").write_bytes(b"1")
        (collide_dir / "B" / "same.dat").write_bytes(b"2")
        with pytest.raises(FolderMappingCollisionError):
            env.manager.staging_recipe_service.apply_recipe_to_staging(
                collide_dir, collision_recipe
            )
        assert (collide_dir / "A" / "same.dat").read_bytes() == b"1"
        assert (collide_dir / "B" / "same.dat").read_bytes() == b"2"
    finally:
        env.db.close()
        _cleanup_plugin()


def test_filter_only_recipe_preview_uses_complete_archive_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build_env(tmp_path, monkeypatch, _standard_entries())
    try:
        filter_recipe = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            recipe_type=RecipeType.FILE_FILTER,
            excluded_patterns=["A"],
            source_archive_name=SAMPLE_ARCHIVE,
        )
        env.manager.apply_and_save_recipe(
            filter_recipe,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=False,
        )
        assert not (env.staging_dir / "A" / "x.dat").exists()

        scan = StagingRecipeService.inspect_mod_for_recipe_editor(
            env.manager,
            TEST_GAME,
            TEST_GAME,
            env.mod_uid,
            SAMPLE_TITLE,
            SAMPLE_ARCHIVE,
            env.staging_dir,
        )
        assert "A/x.dat" in scan.all_staged_files

        sim_clean_on = StagingRecipeService.simulate_recipe_preview(
            game_name=TEST_GAME,
            game_domain=TEST_GAME,
            raw_mod_uid=env.mod_uid,
            all_staged_files=scan.all_staged_files,
            discovered_categories=scan.discovered_categories,
            category_selections=scan.category_selections,
            category_targets=scan.category_targets,
            folder_mappings=scan.folder_mappings,
            clean_unselected=True,
            all_top_level_subdirs=scan.all_top_level_subdirs,
            selected_root_variant=scan.selected_root_variant,
            existing_recipe=scan.existing_recipe,
            fomod_installs=scan.fomod_installs,
        )
        assert "A/x.dat" not in [d for _, d, _ in sim_clean_on.simulated_files]

        sim_clean_off = StagingRecipeService.simulate_recipe_preview(
            game_name=TEST_GAME,
            game_domain=TEST_GAME,
            raw_mod_uid=env.mod_uid,
            all_staged_files=scan.all_staged_files,
            discovered_categories=scan.discovered_categories,
            category_selections=scan.category_selections,
            category_targets=scan.category_targets,
            folder_mappings=scan.folder_mappings,
            clean_unselected=False,
            all_top_level_subdirs=scan.all_top_level_subdirs,
            selected_root_variant=scan.selected_root_variant,
            existing_recipe=scan.existing_recipe,
            fomod_installs=scan.fomod_installs,
        )
        assert "A/x.dat" in [d for _, d, _ in sim_clean_off.simulated_files]

        errors, succeeded = _invoke_editor_apply(
            env,
            clean_unselected=False,
            existing_recipe=scan.existing_recipe,
            source_archive_hash=scan.source_archive_hash,
            all_top_level_subdirs=set(scan.all_top_level_subdirs),
            deploy=False,
        )
        assert succeeded
        assert errors == []
        assert (env.staging_dir / "A" / "x.dat").read_bytes() == b"A"
        assert not _payload_files(env.game_dir)
    finally:
        env.db.close()
        _cleanup_plugin()


@pytest.mark.gui
def test_save_action_discloses_deployment_refresh_for_enabled_mods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    env = _build_env(tmp_path, monkeypatch, _standard_entries())
    try:
        # 1. Disabled mod: Save Recipe Only does not deploy.
        disabled_item = ModItem(
            mod_uid=env.mod_uid,
            source="nexus",
            provider_mod_id="101",
            title=SAMPLE_TITLE,
            active_file_name=SAMPLE_ARCHIVE,
            files=[{"file_name": SAMPLE_ARCHIVE, "status": ModStatus.DISABLED}],
        )
        parent = Gtk.Window()
        with patch(
            "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
            return_value=env.staging_dir,
        ):
            dlg_disabled = RecipeEditorDialog(
                parent=parent,
                manager=env.manager,
                game_name=TEST_GAME,
                mod_item=disabled_item,
            )
            try:
                assert dlg_disabled._btn_save_recipe.get_label() == "Save Recipe Only"
            finally:
                dlg_disabled.destroy()

        # 2. Enabled mod: button clearly discloses refresh, and apply(deploy=False) refreshes game.
        env.manager.enable_mod(TEST_GAME, env.mod_uid, SAMPLE_TITLE, SAMPLE_ARCHIVE)
        enabled_item = ModItem(
            mod_uid=env.mod_uid,
            source="nexus",
            provider_mod_id="101",
            title=SAMPLE_TITLE,
            active_file_name=SAMPLE_ARCHIVE,
            files=[{"file_name": SAMPLE_ARCHIVE, "status": ModStatus.ENABLED}],
        )
        with patch(
            "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
            return_value=env.staging_dir,
        ):
            dlg_enabled = RecipeEditorDialog(
                parent=parent,
                manager=env.manager,
                game_name=TEST_GAME,
                mod_item=enabled_item,
            )
            try:
                assert dlg_enabled._btn_save_recipe.get_label() == "Save & Refresh Deployment"
            finally:
                dlg_enabled.destroy()
                parent.destroy()

        recipe_b = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=env.mod_uid,
            variant_key=env.variant_key,
            root_subfolder="B",
            source_archive_name=SAMPLE_ARCHIVE,
        )
        env.manager.apply_and_save_recipe(
            recipe_b,
            env.staging_dir,
            env.archive_path,
            title=SAMPLE_TITLE,
            file_name=SAMPLE_ARCHIVE,
            deploy=False,
        )
        assert (env.game_dir / "x.dat").read_bytes() == b"B"
        _verify_manifest_matches_game(env.staging_dir, env.game_dir)
    finally:
        env.db.close()
        _cleanup_plugin()
