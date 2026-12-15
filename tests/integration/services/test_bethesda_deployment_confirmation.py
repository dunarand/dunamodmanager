"""Bethesda batches warn once about the actual final state before publication."""

from concurrent.futures import CancelledError
from unittest.mock import Mock

import pytest

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services.bethesda.header_parser import FLAG_MASTER, BethesdaHeaderParser
from dunamodmanager.core.services.bethesda.models import LoadOrderValidationError
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from tests.integration.services.test_batch_disable_providers_and_events import (
    batch_manager_env as batch_manager_env,
)
from tests.unit.core.test_bethesda_header_parser import _build_tes4_record


@pytest.fixture
def bethesda_batch(batch_manager_env, monkeypatch):
    game, root, db, plugin, manager, add_mod = batch_manager_env
    plugin.deploy_order = DeployOrderConfig(
        enabled=True,
        strategy="plugins_txt",
        plugins_txt_path=str(root / "plugins.txt"),
        loadorder_txt_path=str(root / "loadorder.txt"),
        data_subdir="Data",
    )
    original = PluginsTxtSyncService.discover_active_plugins
    validations = []

    def discover(service, *args, **kwargs):
        validations.append(True)
        return original(service, *args, **kwargs)

    monkeypatch.setattr(PluginsTxtSyncService, "discover_active_plugins", discover)

    def stage(name, payload):
        item, directory = add_mod(name, {f"Data/{name}": payload}, enabled=False)
        manager.stage_mod(game, *item)
        return item, directory

    return game, root, db, plugin, manager, stage, validations


@pytest.mark.parametrize("proceed", [True, False])
def test_missing_master_confirmation_commits_or_rolls_back_the_entire_batch(
    bethesda_batch, proceed
):
    game, root, db, _, manager, stage, scans = bethesda_batch
    item, directory = stage("Child.esp", _build_tes4_record(masters=["Absent.esm"]))
    (root / "plugins.txt").write_bytes(b"# previous load order\r\n")
    reports = []

    def confirm(report):
        reports.append(report)
        assert report.missing_masters == {"Child.esp": ["Absent.esm"]}
        assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED
        assert (root / "Data/Child.esp").is_file()
        return proceed

    if proceed:
        result = manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirm)
        assert result.successful == [item] and not result.failed
        assert (root / "plugins.txt").read_bytes() == b"*Child.esp\r\n"
        assert (root / "loadorder.txt").read_bytes() == b"Child.esp\r\n"
        assert (directory / ".dmm_manifest.json").is_file()
        assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED
    else:
        with pytest.raises(CancelledError):
            manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirm)
        assert not (root / "Data/Child.esp").exists()
        assert not (directory / ".dmm_manifest.json").exists()
        assert (root / "plugins.txt").read_bytes() == b"# previous load order\r\n"
        assert not (root / "loadorder.txt").exists()
        assert db.get_local_file_status(game, item[2]) == ModStatus.DISABLED
    assert len(reports) == 1 and len(scans) == 1


def test_parent_in_same_batch_prevents_warning_and_validation_reads_each_header_once(
    bethesda_batch, monkeypatch
):
    game, root, db, _, manager, stage, scans = bethesda_batch
    parent, _ = stage("Parent.esm", _build_tes4_record(flags=FLAG_MASTER))
    child, _ = stage("Child.esp", _build_tes4_record(masters=["Parent.esm"]))
    confirm = Mock(return_value=True)
    # Measure the publication parser independently of the existing deploy-order
    # service's header classification. Both paths use the real implementations.
    sync_service = PluginsTxtSyncService(db, deploy_order_service=manager.deploy_order_service)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService",
        lambda *_args, **_kwargs: sync_service,
    )
    read = BethesdaHeaderParser._read_and_parse
    reads = []

    def count_reads(parser, path, *args):
        if parser is sync_service.header_parser:
            reads.append(path.name)
        return read(parser, path, *args)

    monkeypatch.setattr(BethesdaHeaderParser, "_read_and_parse", count_reads)
    result = manager.enable_mods_batch(game, [child, parent], confirm_bethesda_dependencies=confirm)
    assert len(result.successful) == 2 and not result.failed
    confirm.assert_not_called()
    assert scans == [True]
    assert sorted(reads) == ["Child.esp", "Parent.esm"]
    assert (root / "plugins.txt").read_bytes() == b"*Parent.esm\r\n*Child.esp\r\n"
    assert all(
        db.get_local_file_status(game, item[2]) == ModStatus.ENABLED for item in [parent, child]
    )


@pytest.mark.parametrize("failure", ["corrupt", "quota", "cycle"])
def test_non_dependency_failures_remain_hard_errors(bethesda_batch, failure):
    game, root, db, plugin, manager, stage, scans = bethesda_batch
    if failure == "corrupt":
        items = [stage("Broken.esp", b"corrupt")[0]]
    elif failure == "quota":
        plugin.deploy_order.full_plugin_limit = 0
        items = [stage("Child.esp", _build_tes4_record(masters=["Absent.esm"]))[0]]
    else:
        items = [
            stage("First.esp", _build_tes4_record(masters=["Second.esp"]))[0],
            stage("Second.esp", _build_tes4_record(masters=["First.esp"]))[0],
        ]
    confirm = Mock(return_value=True)
    with pytest.raises(LoadOrderValidationError):
        manager.enable_mods_batch(game, items, confirm_bethesda_dependencies=confirm)
    confirm.assert_not_called()
    assert scans == [True]
    assert not (root / "plugins.txt").exists()
    assert all(db.get_local_file_status(game, item[2]) == ModStatus.DISABLED for item in items)


def test_confirmation_does_not_run_for_non_bethesda_games(batch_manager_env):
    game, root, _, _, manager, add_mod = batch_manager_env
    item, _ = add_mod("Content", {"asset.bin": b"asset"}, enabled=False)
    confirm = Mock(side_effect=AssertionError("Non-Bethesda deployment must not ask"))
    result = manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirm)
    assert result.successful == [item]
    assert (root / "asset.bin").read_bytes() == b"asset"
    confirm.assert_not_called()


def test_publication_failure_after_approval_restores_files_and_status(bethesda_batch, monkeypatch):
    import errno

    game, root, db, _, manager, stage, _ = bethesda_batch
    item, _ = stage("Child.esp", _build_tes4_record(masters=["Absent.esm"]))
    (root / "plugins.txt").write_bytes(b"# previous\r\n")
    original = db.deploy_order.set_plugin_load_orders

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(db.deploy_order, "set_plugin_load_orders", fail)
    confirm = Mock(return_value=True)
    with pytest.raises(OSError):
        manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirm)
    confirm.assert_called_once()
    assert (root / "plugins.txt").read_bytes() == b"# previous\r\n"
    assert not (root / "Data/Child.esp").exists()
    assert not (root / "loadorder.txt").exists()
    assert db.get_local_file_status(game, item[2]) == ModStatus.DISABLED


def test_old_confirmation_does_not_allow_a_new_unrelated_broken_plugin(bethesda_batch):
    game, root, db, _, manager, stage, scans = bethesda_batch
    item, _ = stage("Child.esp", _build_tes4_record(masters=["Absent.esm"]))
    manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=lambda report: True)
    before = (root / "plugins.txt").read_bytes()
    new_item, _ = stage("New.esp", _build_tes4_record(masters=["NewAbsent.esm"]))
    with pytest.raises(LoadOrderValidationError) as error:
        manager.enable_mods_batch(game, [new_item])
    assert error.value.report.missing_masters == {"New.esp": ["NewAbsent.esm"]}
    assert (root / "plugins.txt").read_bytes() == before
    assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED
    assert scans == [True, True]


def test_incorrect_master_order_can_be_confirmed_without_reordering_user_choices(bethesda_batch):
    game, root, _, _, manager, stage, scans = bethesda_batch
    parent, _ = stage("Parent.esp", _build_tes4_record())
    child, _ = stage("Child.esp", _build_tes4_record(masters=["Parent.esp"]))
    reports = []

    def confirm(report):
        reports.append(report)
        assert report.out_of_order_masters == {"Child.esp": ["Parent.esp"]}
        return True

    result = manager.enable_mods_batch(game, [child, parent], confirm_bethesda_dependencies=confirm)
    assert len(result.successful) == 2 and not result.failed
    assert len(reports) == 1 and scans == [True]
    assert (root / "plugins.txt").read_bytes() == b"*Child.esp\r\n*Parent.esp\r\n"


def _existing_plugin(root, name, masters=()):
    (root / "Data").mkdir(exist_ok=True)
    (root / "Data" / name).write_bytes(_build_tes4_record(masters=list(masters)))


@pytest.mark.parametrize("batch", [True, False])
def test_non_plugin_enable_leaves_broken_load_order_untouched_without_scanning(
    bethesda_batch, monkeypatch, batch
):
    game, root, db, _, manager, stage, scans = bethesda_batch
    _existing_plugin(root, "Existing.esp", ["Absent.esm"])
    original = b"*Existing.esp\r\n"
    (root / "plugins.txt").write_bytes(original)
    item, _ = stage("settings.ini", b"[settings]")
    monkeypatch.setattr(
        BethesdaHeaderParser,
        "_read_and_parse",
        Mock(side_effect=AssertionError("Asset enable must not read plugin headers")),
    )
    if batch:
        confirmation = Mock(side_effect=AssertionError("Unrelated existing issue must not ask"))
        result = manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirmation)
        assert result.successful == [item]
        confirmation.assert_not_called()
    else:
        manager.enable_mod(game, *item)
    assert scans == []
    assert (root / "plugins.txt").read_bytes() == original
    assert (root / "Data/settings.ini").read_bytes() == b"[settings]"
    assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED


@pytest.mark.parametrize("existing", ["missing", "corrupt", "order"])
def test_valid_plugin_enable_does_not_block_on_unrelated_existing_errors(bethesda_batch, existing):
    game, root, db, _, manager, stage, scans = bethesda_batch
    if existing == "missing":
        _existing_plugin(root, "Existing.esp", ["Absent.esm"])
        before = b"*Existing.esp\r\n"
    elif existing == "corrupt":
        (root / "Data").mkdir()
        (root / "Data/Existing.esp").write_bytes(b"broken")
        before = b"*Existing.esp\r\n"
    else:
        _existing_plugin(root, "Parent.esp")
        _existing_plugin(root, "Child.esp", ["Parent.esp"])
        before = b"*Child.esp\r\n*Parent.esp\r\n"
    (root / "plugins.txt").write_bytes(before)
    item, _ = stage("New.esp", _build_tes4_record())
    confirmation = Mock(side_effect=AssertionError("Pre-existing problems must not ask"))
    result = manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirmation)
    assert result.successful == [item]
    assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED
    confirmation.assert_not_called()
    assert scans == [True]
    entries = (root / "plugins.txt").read_text().splitlines()
    assert "*New.esp" in entries
    if existing == "order":
        assert entries.index("*Child.esp") < entries.index("*Parent.esp")


def test_warning_reports_only_new_dependency_issues_in_already_broken_state(bethesda_batch):
    game, root, _, _, manager, stage, _ = bethesda_batch
    _existing_plugin(root, "Existing.esp", ["AlreadyAbsent.esm"])
    (root / "plugins.txt").write_bytes(b"*Existing.esp\r\n")
    item, _ = stage("New.esp", _build_tes4_record(masters=["NewlyRequired.esm"]))
    reports = []

    def confirm(report):
        reports.append(report)
        assert report.missing_masters == {"New.esp": ["NewlyRequired.esm"]}
        return False

    with pytest.raises(CancelledError):
        manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirm)
    assert len(reports) == 1
    assert (root / "plugins.txt").read_bytes() == b"*Existing.esp\r\n"
    assert not (root / "Data/New.esp").exists()


def test_enable_preserves_unlisted_plugin_activation_and_existing_relative_order(bethesda_batch):
    game, root, _, _, manager, stage, _ = bethesda_batch
    _existing_plugin(root, "Parent.esp")
    _existing_plugin(root, "Child.esp", ["Parent.esp"])
    _existing_plugin(root, "Unlisted.esp", ["Missing.esm"])
    (root / "plugins.txt").write_bytes(b"*Parent.esp\r\n*Child.esp\r\n")
    item, _ = stage("New.esp", _build_tes4_record())
    confirmation = Mock(side_effect=AssertionError("Unlisted plugins must stay inactive"))
    manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirmation)
    entries = (root / "plugins.txt").read_text().splitlines()
    assert "*New.esp" in entries and "Unlisted.esp" in entries
    assert "*Unlisted.esp" not in entries
    assert entries.index("*Parent.esp") < entries.index("*Child.esp")
    confirmation.assert_not_called()


def test_replacing_master_with_non_plugin_payload_warns_about_new_broken_dependents(bethesda_batch):
    import zipfile

    game, root, db, _, manager, stage, _ = bethesda_batch
    parent, _ = stage("Parent.esm", _build_tes4_record(flags=FLAG_MASTER))
    child, _ = stage("Child.esp", _build_tes4_record(masters=["Parent.esm"]))
    manager.enable_mods_batch(game, [parent, child])
    filename = "replacement.zip"
    archive = manager.config.get_game_download_dir(game) / filename
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("Data/settings.ini", "settings")
    db.save_downloaded_archive(game, parent[0], "replacement", filename, archive.stat().st_size, "")
    db.save_local_file(game, parent[0], filename, ModStatus.DOWNLOADED)
    reports = []

    def confirm(report):
        reports.append(report)
        assert report.missing_masters == {"Child.esp": ["Parent.esm"]}
        return False

    with pytest.raises(CancelledError):
        manager.enable_mods_batch(
            game, [(parent[0], parent[1], filename)], confirm_bethesda_dependencies=confirm
        )
    assert len(reports) == 1
    assert (root / "Data/Parent.esm").is_file()
    assert db.get_local_file_status(game, parent[2]) == ModStatus.ENABLED


def test_unchanged_published_headers_are_reused_by_final_validation(bethesda_batch, monkeypatch):
    game, root, _, _, manager, stage, scans = bethesda_batch
    _existing_plugin(root, "Existing.esp")
    (root / "plugins.txt").write_bytes(b"*Existing.esp\r\n")
    item, _ = stage("New.esp", _build_tes4_record())
    reads = []
    original = BethesdaHeaderParser._read_and_parse

    def read(parser, path, *args):
        reads.append(path.name)
        return original(parser, path, *args)

    monkeypatch.setattr(BethesdaHeaderParser, "_read_and_parse", read)
    manager.enable_mods_batch(game, [item])
    assert reads.count("Existing.esp") == 1
    assert scans == [True]


def test_game_directory_tool_with_valid_plugin_is_not_blocked_by_another_mod(
    bethesda_batch, batch_manager_env
):
    from dunamodmanager.core.models.enums import ToolDeploymentStrategy
    from dunamodmanager.core.models.tool import Tool

    game, root, db, _, manager, _, _ = bethesda_batch
    add_mod = batch_manager_env[-1]
    _existing_plugin(root, "Existing.esp", ["Absent.esm"])
    (root / "plugins.txt").write_bytes(b"*Existing.esp\r\n")
    item, _ = add_mod(
        "Animation Generator",
        {
            "Data/Generator.esp": _build_tes4_record(),
            "Data/tools/generator.exe": b"MZtest",
        },
        enabled=False,
    )
    manager.stage_mod(game, *item)
    db.tools.save_tool(
        Tool(
            tool_id="generator",
            game_id=game,
            name="Generator",
            mod_uid=item[0],
            executable_path="Data/tools/generator.exe",
            deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
        )
    )
    confirm = Mock(side_effect=AssertionError("Unrelated broken mod must not block a tool"))
    result = manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirm)
    assert result.successful == [item]
    assert db.get_local_file_status(game, item[2]) == ModStatus.ACTIVE_TOOL
    assert (root / "Data/tools/generator.exe").read_bytes() == b"MZtest"
    confirm.assert_not_called()


def test_replacing_existing_corrupt_plugin_with_new_corrupt_payload_is_still_rejected(
    bethesda_batch,
):
    game, root, db, _, manager, stage, _ = bethesda_batch
    (root / "Data").mkdir()
    (root / "Data/Broken.esp").write_bytes(b"existing corruption")
    (root / "plugins.txt").write_bytes(b"*Broken.esp\r\n")
    item, _ = stage("Broken.esp", b"new corruption")
    with pytest.raises(LoadOrderValidationError) as error:
        manager.enable_mods_batch(game, [item])
    assert set(error.value.report.malformed_headers) == {"Broken.esp"}
    assert (root / "Data/Broken.esp").read_bytes() == b"existing corruption"
    assert db.get_local_file_status(game, item[2]) == ModStatus.DISABLED


def test_new_mod_depending_on_an_existing_broken_mod_still_warns(bethesda_batch):
    game, root, _, _, manager, stage, _ = bethesda_batch
    _existing_plugin(root, "Existing.esp", ["Absent.esm"])
    (root / "plugins.txt").write_bytes(b"*Existing.esp\r\n")
    item, _ = stage("New.esp", _build_tes4_record(masters=["Existing.esp"]))
    reports = []

    def confirm(report):
        reports.append(report)
        assert report.missing_masters == {"Existing.esp": ["Absent.esm"]}
        return False

    with pytest.raises(CancelledError):
        manager.enable_mods_batch(game, [item], confirm_bethesda_dependencies=confirm)
    assert len(reports) == 1
    assert not (root / "Data/New.esp").exists()


def test_new_mod_requiring_an_existing_corrupt_master_is_rejected(bethesda_batch):
    game, root, _, _, manager, stage, _ = bethesda_batch
    (root / "Data").mkdir()
    (root / "Data/Broken.esm").write_bytes(b"corrupt")
    (root / "plugins.txt").write_bytes(b"*Broken.esm\r\n")
    item, _ = stage("New.esp", _build_tes4_record(masters=["Broken.esm"]))
    with pytest.raises(LoadOrderValidationError) as error:
        manager.enable_mods_batch(game, [item])
    assert set(error.value.report.malformed_headers) == {"Broken.esm"}
    assert not (root / "Data/New.esp").exists()


def test_installer_reconfiguration_compares_state_before_replacing_linked_payload(
    bethesda_batch, batch_manager_env
):
    from dunamodmanager.core.fomod import FOMODFileInstall
    from dunamodmanager.core.plugins.models import DeploymentRule
    from dunamodmanager.core.services.mod_service import ModService

    game, root, db, plugin, manager, _, _ = bethesda_batch
    plugin.deployment_rules.insert(0, DeploymentRule("option/**", "ignore"))
    item, directory = batch_manager_env[-1](
        "Installer",
        {
            "Data/Child.esp": _build_tes4_record(),
            "option/Child.esp": _build_tes4_record(masters=["Absent.esm"]),
        },
        enabled=False,
    )
    manager.stage_mod(game, *item)
    manager.enable_mod(game, *item)
    before = (root / "plugins.txt").read_bytes()
    with pytest.raises(LoadOrderValidationError) as error:
        ModService.apply_fomod_installation_transaction(
            manager,
            game,
            *item,
            directory,
            [FOMODFileInstall(source="option/Child.esp", destination="Data/Child.esp")],
        )
    assert error.value.report.missing_masters == {"Child.esp": ["Absent.esm"]}
    assert (root / "plugins.txt").read_bytes() == before
    assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED
    header = BethesdaHeaderParser().parse_header(root / "Data/Child.esp")
    assert header is not None and header.masters == ()


def test_snapshot_preserves_implicit_master_order_and_excludes_absent_optional_masters(
    bethesda_batch,
):
    _, root, db, plugin, manager, _, _ = bethesda_batch
    plugin.deploy_order.hardcoded_masters = ["Required.esm", "Optional.esm"]
    plugin.deploy_order.optional_masters = ["Optional.esm"]
    plugin.deploy_order.ccc_file_path = str(root / "Game.ccc")
    _existing_plugin(root, "Required.esm")
    _existing_plugin(root, "ZParent.esm")
    _existing_plugin(root, "AChild.esm", ["ZParent.esm"])
    (root / "Game.ccc").write_text("ZParent.esm\nAChild.esm\n")
    state = PluginsTxtSyncService(
        db, deploy_order_service=manager.deploy_order_service
    ).capture_deployment_state(plugin, frozenset())
    assert state.plugin_order == ("required.esm", "zparent.esm", "achild.esm")
    assert state.report.full_plugin_count == 3
    assert not state.report.has_fatal_errors


def test_failed_batch_member_does_not_reactivate_its_externally_disabled_plugin(
    bethesda_batch, monkeypatch
):
    import errno

    from dunamodmanager.core.services import mod_service

    game, root, _, _, manager, stage, _ = bethesda_batch
    _existing_plugin(root, "Existing.esp")
    (root / "plugins.txt").write_bytes(b"*Existing.esp\r\n")
    failed, failed_dir = stage("Failed.esp", _build_tes4_record())
    manager.enable_mods_batch(game, [failed])
    (root / "plugins.txt").write_bytes(b"*Existing.esp\r\n")
    successful, _ = stage("New.esp", _build_tes4_record())
    original = mod_service.staging_enable_mod

    def fail_one(directory, *args, **kwargs):
        result = original(directory, *args, **kwargs)
        if directory == failed_dir:
            raise OSError(errno.ENOSPC, "disk full")
        return result

    monkeypatch.setattr(mod_service, "staging_enable_mod", fail_one)
    result = manager.enable_mods_batch(game, [failed, successful])
    assert result.successful == [successful]
    assert [item for item, _ in result.failed] == [failed]
    entries = (root / "plugins.txt").read_text().splitlines()
    assert "*New.esp" in entries and "*Existing.esp" in entries
    assert "Failed.esp" in entries and "*Failed.esp" not in entries
