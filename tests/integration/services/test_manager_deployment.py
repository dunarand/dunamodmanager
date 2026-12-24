"""Unit tests for ModManager (core/manager.py)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.plugins.registry import plugin_registry
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity

# ── get_known_games ──────────────────────────────────────────────────────────


def test_batch_operations(tmp_path: Path, request) -> None:
    """Test concurrent batch staging, enabling, disabling, and unstaging."""
    import zipfile

    dl_dir = tmp_path / "downloads" / "test_game"
    dl_dir.mkdir(parents=True)

    staging_dir = tmp_path / "staging" / "test_game"
    staging_dir.mkdir(parents=True)

    deployment_root = tmp_path / "game"
    deployment_root.mkdir()
    (deployment_root / "mod_data").mkdir()

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deployment_root
    plugin.allowed_custom_folders = []

    # Create 3 valid mod zip archives
    items = []
    for i in range(1, 4):
        fname = f"mod_{i}.zip"
        zip_path = dl_dir / fname
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(f"mod_data/config_{i}.txt", f"mod {i} content")
        items.append((str(i), f"Mod {i}", fname))

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)

        parent_map = {str(i): _mod_identity(manager.db, "test_game", str(i)) for i in range(1, 4)}
        items = [(parent_map[raw], title, filename) for raw, title, filename in items]
        for uid, _, filename in items:
            manager.db.save_local_file("test_game", uid, filename, "Downloaded")

        # 1. Batch Stage
        succ, fail = manager.stage_mods_batch("Test Game", items)
        assert len(succ) == 3
        assert len(fail) == 0
        for i in range(1, 4):
            assert manager.db.get_local_file_status("test_game", f"mod_{i}.zip") == "Disabled"

        # 2. Batch Enable
        succ, fail = manager.enable_mods_batch("Test Game", items)
        assert len(succ) == 3
        assert len(fail) == 0
        for i in range(1, 4):
            assert (deployment_root / "mod_data" / f"config_{i}.txt").exists()
            assert manager.db.get_local_file_status("test_game", f"mod_{i}.zip") == "Enabled"

        # 3. Batch Disable
        succ, fail = manager.disable_mods_batch("Test Game", items)
        assert len(succ) == 3
        assert len(fail) == 0
        for i in range(1, 4):
            assert not (deployment_root / "mod_data" / f"config_{i}.txt").exists()
            assert manager.db.get_local_file_status("test_game", f"mod_{i}.zip") == "Disabled"

        # 4. Batch Unstage
        succ, fail = manager.unstage_mods_batch("Test Game", items)
        assert len(succ) == 3
        assert len(fail) == 0
        for i in range(1, 4):
            assert manager.db.get_local_file_status("test_game", f"mod_{i}.zip") == "Downloaded"


def test_batch_stage_partial_failure(tmp_path: Path, request) -> None:
    """Test that a corrupt archive doesn't fail the whole batch."""
    import zipfile

    dl_dir = tmp_path / "downloads" / "test_game"
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / "test_game"
    staging_dir.mkdir(parents=True)

    # Valid archive
    valid_zip = dl_dir / "valid.zip"
    with zipfile.ZipFile(valid_zip, "w") as zf:
        zf.writestr("test.txt", "valid")

    # Corrupt / non-existent file
    corrupt_zip = dl_dir / "corrupt.zip"
    corrupt_zip.write_bytes(b"not a zip")

    items = [
        ("1", "Valid Mod", "valid.zip"),
        ("2", "Corrupt Mod", "corrupt.zip"),
    ]

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        parent_map = {raw: _mod_identity(manager.db, "test_game", raw) for raw, _, _ in items}
        items = [(parent_map[raw], title, filename) for raw, title, filename in items]
        for uid, _, filename in items:
            manager.db.save_local_file("test_game", uid, filename, "Downloaded")
        succ, fail = manager.stage_mods_batch("Test Game", items)

        assert len(succ) == 1
        assert succ[0][0] == parent_map["1"]
        assert len(fail) == 1
        assert fail[0][0][0] == parent_map["2"]


def test_safe_state_pipeline_enabled_to_delete(tmp_path: Path, request) -> None:
    """Enabled to delete safely kills symlinks, staging dir, archive & DB."""
    parent_1 = _fixture_uid("555")
    provider_mod_id = "555"
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    title = "Test Weapon Mod"
    fname = f"Test Weapon Mod-{provider_mod_id}-1-0-1700000000.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    # Create zip archive
    zip_path = dl_dir / fname
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("bin/x64/weapon.dll", "dll content")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "555")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": title, "version": "1.0", "author": "Author"},
        )
        manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        # 1. Enable mod (executes stage -> hardlink)
        manager.enable_mod("Test Game", mod_uid, title, fname)
        symlink_path = deploy_dir / "bin" / "x64" / "weapon.dll"
        assert symlink_path.exists()
        assert manager.db.get_local_file_status(game_domain, fname) == "Enabled"

        mod_staging = staging_dir / f"Test_Weapon_Mod_{mod_uid}"
        assert mod_staging.exists()
        assert zip_path.exists()

        # 2. Delete entire mod
        manager.delete_local_mod("Test Game", mod_uid)

        # Verify symlink killed, staging dir deleted, archive and DB cleaned
        assert not symlink_path.exists()
        assert not mod_staging.exists()
        assert not zip_path.exists()
        assert manager.db.get_mod_metadata(game_domain, mod_uid) is None
        assert (
            manager.db.get_local_file_status(game_domain, fname)
            == "Downloaded"  # deleted from DB returns default Downloaded
        )


def test_multiversion_mod_state_operations_and_transitions(
    tmp_path: Path,
    request,
) -> None:
    """
    Multi-version mods do not auto-stage on version switch and swap cleanly.
    """
    parent_1 = _fixture_uid("777")
    provider_mod_id = "777"
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    title = "MultiVersion Mod"
    fname_v1 = f"MultiVersion Mod-{provider_mod_id}-1-0-1700000000.zip"
    fname_v2 = f"MultiVersion Mod-{provider_mod_id}-2-0-1700060000.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    # Create archives
    with zipfile.ZipFile(dl_dir / fname_v1, "w") as zf:
        zf.writestr("mod_data/scripts/v1.lua", "v1 script")
    with zipfile.ZipFile(dl_dir / fname_v2, "w") as zf:
        zf.writestr("mod_data/scripts/v2.lua", "v2 script")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"
    mock_config.unstage_previous_version_on_change = False
    mock_config.preserve_status_on_version_change = False

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "777")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": title, "version": "2.0", "author": "Author"},
        )
        manager.db.save_local_file(game_domain, mod_uid, fname_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_v2, "Downloaded")

        # Stage and enable v1
        manager.enable_mod("Test Game", mod_uid, title, fname_v1)
        assert (deploy_dir / "mod_data" / "scripts" / "v1.lua").exists()
        assert manager.db.get_local_file_status(game_domain, fname_v1) == "Enabled"
        assert manager.db.get_local_file_status(game_domain, fname_v2) == "Downloaded"

        # get_local_mods should report v1 as Enabled and v2 as Downloaded
        local_mods = manager.get_local_mods("Test Game")
        assert len(local_mods) == 1
        files = local_mods[0]["files"]
        f1_map = next(f for f in files if f["file_name"] == fname_v1)
        f2_map = next(f for f in files if f["file_name"] == fname_v2)
        assert f1_map["status"] == "Enabled"
        assert f2_map["status"] == "Downloaded"

        # Version switch to v2 should NOT unstage or disable v1 or stage v2
        manager.set_active_version("Test Game", mod_uid, title, fname_v2, preserve_status=False)
        assert (deploy_dir / "mod_data" / "scripts" / "v1.lua").exists()
        assert manager.db.get_local_file_status(game_domain, fname_v1) == "Enabled"
        assert manager.db.get_local_file_status(game_domain, fname_v2) == "Downloaded"

        # Now user decides to Enable v2:
        # Should disable v1, unstage v1 (status -> Downloaded), and enable v2
        replaced = manager.enable_mod("Test Game", mod_uid, title, fname_v2)
        assert fname_v1 in replaced
        assert not (deploy_dir / "mod_data" / "scripts" / "v1.lua").exists()
        assert (deploy_dir / "mod_data" / "scripts" / "v2.lua").exists()
        assert manager.db.get_local_file_status(game_domain, fname_v1) == "Downloaded"
        assert manager.db.get_local_file_status(game_domain, fname_v2) == "Enabled"

        # Deleting active file v2 leaves v1 intact and sets v1 active
        manager.delete_local_file("Test Game", fname_v2, mod_uid, title)
        assert not (deploy_dir / "mod_data" / "scripts" / "v2.lua").exists()
        assert not (dl_dir / fname_v2).exists()
        assert (dl_dir / fname_v1).exists()
        # Mod still exists with v1
        assert manager.db.get_mod_metadata(game_domain, mod_uid) is not None


def test_batch_operations_with_multiversion_replacement(
    tmp_path: Path,
    request,
) -> None:
    """Batch enable and unstage handles multi-version replacements safely."""
    parent_1 = _fixture_uid("1")
    parent_2 = _fixture_uid("2")
    import zipfile

    game_domain = "test_game"
    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    # Mod 1 has 2 versions
    f1_v1 = "mod1-1-1-0-1700000000.zip"
    f1_v2 = "mod1-1-2-0-1700060000.zip"
    with zipfile.ZipFile(dl_dir / f1_v1, "w") as zf:
        zf.writestr("mod_data/scripts/m1v1.lua", "m1v1")
    with zipfile.ZipFile(dl_dir / f1_v2, "w") as zf:
        zf.writestr("mod_data/scripts/m1v2.lua", "m1v2")

    # Mod 2 has 1 version
    f2_v1 = "mod2-2-1-0-1700000000.zip"
    with zipfile.ZipFile(dl_dir / f2_v1, "w") as zf:
        zf.writestr("mod_data/scripts/m2.lua", "m2")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, "test_game", "1")
        _arrange_identity(manager.db, parent_2, "test_game", "2")
        manager.db.save_mod_metadata(game_domain, parent_1, {"name": "Mod 1", "version": "2.0"})
        manager.db.save_mod_metadata(game_domain, parent_2, {"name": "Mod 2", "version": "1.0"})
        manager.db.save_local_file(game_domain, parent_1, f1_v1, "Downloaded")
        manager.db.save_local_file(game_domain, parent_1, f1_v2, "Downloaded")
        manager.db.save_local_file(game_domain, parent_2, f2_v1, "Downloaded")

        # First, enable Mod 1 v1
        manager.enable_mod("Test Game", parent_1, "Mod 1", f1_v1)
        assert (deploy_dir / "mod_data" / "scripts" / "m1v1.lua").exists()

        # Batch enable: Mod 1 v2 (replaces v1) and Mod 2 v1
        batch_items = [
            (parent_1, "Mod 1", f1_v2),
            (parent_2, "Mod 2", f2_v1),
        ]
        res = manager.enable_mods_batch("Test Game", batch_items)
        assert len(res.successful) == 2
        assert len(res.failed) == 0
        assert res.replaced.get(parent_1) == [f1_v1]

        # Verify deployment root has m1v2 and m2, and m1v1 is removed
        assert not (deploy_dir / "mod_data" / "scripts" / "m1v1.lua").exists()
        assert (deploy_dir / "mod_data" / "scripts" / "m1v2.lua").exists()
        assert (deploy_dir / "mod_data" / "scripts" / "m2.lua").exists()

        # Batch unstage on enabled mods: should safely disable symlinks first
        unstage_items = [
            (parent_1, "Mod 1", f1_v2),
            (parent_2, "Mod 2", f2_v1),
        ]
        res_unstage = manager.unstage_mods_batch("Test Game", unstage_items)
        assert len(res_unstage.successful) == 2
        assert not (deploy_dir / "mod_data" / "scripts" / "m1v2.lua").exists()
        assert not (deploy_dir / "mod_data" / "scripts" / "m2.lua").exists()
        assert manager.db.get_local_file_status(game_domain, f1_v2) == "Downloaded"
        assert manager.db.get_local_file_status(game_domain, f2_v1) == "Downloaded"


def test_multifile_mod_separate_staging_and_enable(tmp_path: Path, request) -> None:
    """
    Mods with multiple distinct files/sub-mods (e.g. main and optional files)
    can be staged and enabled independently without overriding each other.
    """
    parent_1 = _fixture_uid("27902")
    provider_mod_id = "27902"
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    main_name = "Flushing Etiquette"
    opt1_name = "Sit at toilet - Main"
    opt2_name = "Sit at toilet - Rent a Motel"

    fname_main = f"Flushing Etiquette-{provider_mod_id}-2-2-4a-1700000000.zip"
    fname_opt1 = f"Sit at toilet - Main-{provider_mod_id}-1-1-1700000100.zip"
    fname_opt2 = f"Sit at toilet - Rent a Motel-{provider_mod_id}-1-1a-1700000200.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    with zipfile.ZipFile(dl_dir / fname_main, "w") as zf:
        zf.writestr("archive/pc/mod/fe.archive", "fe archive")
    with zipfile.ZipFile(dl_dir / fname_opt1, "w") as zf:
        zf.writestr("bin/x64/plugins/opt1.json", "opt1 json")
    with zipfile.ZipFile(dl_dir / fname_opt2, "w") as zf:
        zf.writestr("bin/x64/plugins/opt2.json", "opt2 json")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "multifile.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "27902")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": main_name, "version": "2.2.4a", "author": "Author"},
        )
        manager.db.save_local_file(game_domain, mod_uid, fname_main, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_opt1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_opt2, "Downloaded")

        title_main = f"{main_name}"
        title_opt1 = f"{main_name} · {opt1_name}"
        title_opt2 = f"{main_name} · {opt2_name}"

        # Enable both main and optional file 1
        manager.enable_mod("Test Game", mod_uid, title_main, fname_main)
        manager.enable_mod("Test Game", mod_uid, title_opt1, fname_opt1)

        # Both files should exist
        assert any(
            p.name.endswith("fe.archive") for p in (deploy_dir / "archive" / "pc" / "mod").iterdir()
        )
        assert (deploy_dir / "bin" / "x64" / "plugins" / "opt1.json").exists()

        # Both should report Enabled
        mods = manager.get_local_mods("Test Game")
        main_mod = next(m for m in mods if m["title"] == title_main)
        opt1_mod = next(m for m in mods if m["title"] == title_opt1)
        opt2_mod = next(m for m in mods if m["title"] == title_opt2)

        assert main_mod["active_status"] == "Enabled"
        assert opt1_mod["active_status"] == "Enabled"
        assert opt2_mod["active_status"] == "Downloaded"


def test_multifile_mod_optional_enabled_first_then_main(tmp_path: Path, request) -> None:
    """Enabling optional/variant file FIRST and then enabling main file keeps both active."""
    parent_1 = _fixture_uid("28627")
    provider_mod_id = "28627"
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    main_name = "Sample Graphics Mod"
    opt_name = "Sample Graphics Addon"

    fname_main = f"Sample Graphics Mod-{provider_mod_id}-3-5-2-1700000000.zip"
    fname_opt = f"Sample Graphics Addon-{provider_mod_id}-2-0-1700000001.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    with zipfile.ZipFile(dl_dir / fname_main, "w") as zf:
        zf.writestr("bin/x64/plugins/script_loader/mods/graphics_mod/init.lua", "main code")
    with zipfile.ZipFile(dl_dir / fname_opt, "w") as zf:
        zf.writestr("mod_data/scripts/graphics_addon/init.lua", "opt code")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "multifile28627.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "28627")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": main_name, "version": "3.5.2", "author": "DigitalVixen"},
        )
        manager.db.save_local_file(game_domain, mod_uid, fname_main, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_opt, "Downloaded")

        title_main = main_name
        title_opt = f"{main_name} · {opt_name}"

        # 1. Enable optional file FIRST
        manager.enable_mod("Test Game", mod_uid, title_opt, fname_opt)

        mods = manager.get_local_mods("Test Game")
        main_mod = next(m for m in mods if m["title"] == title_main)
        opt_mod = next(m for m in mods if m["title"] == title_opt)
        assert opt_mod["active_status"] == "Enabled"
        assert main_mod["active_status"] == "Downloaded"
        assert (deploy_dir / "mod_data" / "scripts" / "graphics_addon" / "init.lua").exists()

        # 2. Now enable main file SECOND
        manager.enable_mod("Test Game", mod_uid, title_main, fname_main)

        mods = manager.get_local_mods("Test Game")
        main_mod = next(m for m in mods if m["title"] == title_main)
        opt_mod = next(m for m in mods if m["title"] == title_opt)

        # BOTH MUST BE ENABLED SIMULTANEOUSLY
        assert main_mod["active_status"] == "Enabled"
        assert opt_mod["active_status"] == "Enabled"

        # Both deployed files must exist
        assert (
            deploy_dir
            / "bin"
            / "x64"
            / "plugins"
            / "script_loader"
            / "mods"
            / "graphics_mod"
            / "init.lua"
        ).exists()
        assert (deploy_dir / "mod_data" / "scripts" / "graphics_addon" / "init.lua").exists()


def test_multifile_mod_simulating_27787_unspaced_preset(tmp_path: Path, request) -> None:
    """Mod 27787 with unspaced preset filename preserves independent staging and enable states."""
    parent_1 = _fixture_uid("27787")
    provider_mod_id = "27787"
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    main_name = "Reusable Supplies"
    preset_title = "ReusableSupplies.Preset.AlternateMode"

    fname_main = f"ReusableSupplies-{provider_mod_id}-1-2-0-1700000000.zip"
    fname_preset = f"ReusableSupplies.Preset.AlternateMode-{provider_mod_id}-1-0-0-1700000001.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    with zipfile.ZipFile(dl_dir / fname_main, "w") as zf:
        zf.writestr("archive/pc/mod/supplies.archive", "main")
    with zipfile.ZipFile(dl_dir / fname_preset, "w") as zf:
        zf.writestr("mod_data/tweaks/supplies_preset.yaml", "preset")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "multifile27787.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "27787")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": main_name, "version": "1.2.0", "author": "Charred Dusk"},
        )
        manager.db.save_local_file(game_domain, mod_uid, fname_main, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_preset, "Downloaded")

        # Enable both in reverse order
        manager.enable_mod("Test Game", mod_uid, preset_title, fname_preset)
        manager.enable_mod("Test Game", mod_uid, main_name, fname_main)

        mods = manager.get_local_mods("Test Game")
        main_mod = next(m for m in mods if m["title"] == main_name)
        preset_mod = next(m for m in mods if m["title"] == preset_title)

        assert main_mod["active_status"] == "Enabled"
        assert preset_mod["active_status"] == "Enabled"
        assert any(
            p.name.endswith("supplies.archive")
            for p in (deploy_dir / "archive" / "pc" / "mod").iterdir()
        )
        assert (deploy_dir / "mod_data" / "tweaks" / "supplies_preset.yaml").exists()


def test_multifile_multiple_main_and_multiple_optional_files(tmp_path: Path, request) -> None:
    """Mod with 2 main files and 2 optional files all coexist and enable independently."""
    parent_1 = _fixture_uid("55555")
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    base_name = "Massive Overhaul"

    fname_m1 = "Massive Overhaul - Part 1-55555-1-0-1700000001.zip"
    fname_m2 = "Massive Overhaul - Part 2-55555-1-0-1700000002.zip"
    fname_o1 = "Massive Overhaul - 4K Textures-55555-1-0-1700000003.zip"
    fname_o2 = "Massive Overhaul - Audio Pack-55555-1-0-1700000004.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    files_info = [
        (fname_m1, f"{base_name} - Part 1", "archive/pc/mod/part1.archive"),
        (fname_m2, f"{base_name} - Part 2", "archive/pc/mod/part2.archive"),
        (fname_o1, f"{base_name} - 4K Textures", "archive/pc/mod/4k.archive"),
        (fname_o2, f"{base_name} - Audio Pack", "archive/pc/mod/audio.archive"),
    ]

    for fname, _, rel in files_info:
        with zipfile.ZipFile(dl_dir / fname, "w") as zf:
            zf.writestr(rel, "data")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "multi4.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "55555")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": base_name, "version": "1.0", "author": "Author"},
        )
        for fname, _, _ in files_info:
            manager.db.save_local_file(game_domain, mod_uid, fname, "Downloaded")

        # Enable all 4 components
        for fname, title, _ in files_info:
            manager.enable_mod("Test Game", mod_uid, title, fname)

        mods = manager.get_local_mods("Test Game")
        for fname, title, rel in files_info:
            item = next(m for m in mods if m["title"] == title)
            assert item["active_status"] == "Enabled"
            target_name = Path(rel).name
            assert any(
                p.name.endswith(target_name) for p in (deploy_dir / Path(rel).parent).iterdir()
            )


def test_multifile_upgrade_replaces_only_target_component(tmp_path: Path, request) -> None:
    """Upgrading one file (v1 -> v2) replaces only that file, sibling files stay enabled."""
    parent_1 = _fixture_uid("88888")
    import zipfile

    game_domain = "test_game"
    mod_uid = parent_1
    base_name = "Custom Vehicle"

    fname_main = "Custom Vehicle-88888-1-0-1700000001.zip"
    fname_opt_v1 = "Custom Vehicle - Neon Skin-88888-1-0-1700000002.zip"
    fname_opt_v2 = "Custom Vehicle - Neon Skin-88888-2-0-1700000003.zip"

    dl_dir = tmp_path / "downloads" / game_domain
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging" / game_domain
    staging_dir.mkdir(parents=True)
    deploy_dir = tmp_path / "deploy" / game_domain
    deploy_dir.mkdir(parents=True)

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir

    with zipfile.ZipFile(dl_dir / fname_main, "w") as zf:
        zf.writestr("archive/pc/mod/car.archive", "car")
    with zipfile.ZipFile(dl_dir / fname_opt_v1, "w") as zf:
        zf.writestr("archive/pc/mod/neon_v1.archive", "neon v1")
    with zipfile.ZipFile(dl_dir / fname_opt_v2, "w") as zf:
        zf.writestr("archive/pc/mod/neon_v2.archive", "neon v2")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "upgrade.db"
    mock_config.get_game_download_dir.return_value = dl_dir
    mock_config.get_game_staging_dir.return_value = staging_dir
    mock_config.data_dir = tmp_path / "data"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, game_domain, "88888")
        manager.db.save_mod_metadata(
            game_domain,
            mod_uid,
            {"name": base_name, "version": "1.0", "author": "Author"},
        )
        manager.db.save_local_file(game_domain, mod_uid, fname_main, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_opt_v1, "Downloaded")
        manager.db.save_local_file(game_domain, mod_uid, fname_opt_v2, "Downloaded")

        title_main = base_name
        title_opt = f"{base_name} - Neon Skin"

        # Enable main and optional v1
        manager.enable_mod("Test Game", mod_uid, title_main, fname_main)
        manager.enable_mod("Test Game", mod_uid, title_opt, fname_opt_v1)

        mod_dir_archives = deploy_dir / "archive" / "pc" / "mod"
        assert any(p.name.endswith("car.archive") for p in mod_dir_archives.iterdir())
        assert any(p.name.endswith("neon_v1.archive") for p in mod_dir_archives.iterdir())

        # Upgrade optional to v2
        replaced = manager.enable_mod("Test Game", mod_uid, title_opt, fname_opt_v2)
        assert replaced == [fname_opt_v1]

        # Main file remains enabled and deployed!
        assert any(p.name.endswith("car.archive") for p in mod_dir_archives.iterdir())
        # Old optional is undeployed and replaced by v2
        assert not any(p.name.endswith("neon_v1.archive") for p in mod_dir_archives.iterdir())
        assert any(p.name.endswith("neon_v2.archive") for p in mod_dir_archives.iterdir())

        mods = manager.get_local_mods("Test Game")
        main_mod = next(m for m in mods if m["title"] == title_main)
        opt_mod = next(m for m in mods if m["title"] == title_opt)

        assert main_mod["active_status"] == "Enabled"
        assert opt_mod["active_status"] == "Enabled"


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
