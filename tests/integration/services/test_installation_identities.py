"""Installation/persisted workflows keep parent, provider, file and component identities apart."""

import errno
import json
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.repositories.overwrite_repo import OverwriteCycleError
from dunamodmanager.core.models import ModSourceType, ModStatus, ProviderModReference, StagingRecipe
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.models.profile_draft import ProfileDraftSession
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.models.tool_config import PreconfiguredTool, ToolMatchRule
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
from dunamodmanager.core.services.conflict_service import ConflictService, make_component_key
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.manifest.base import (
    ManifestEntry,
    ManifestSerializationError,
)
from dunamodmanager.core.services.manifest.lsx_writer import LsxManifestWriter
from dunamodmanager.core.services.manifest.metadata import extract_mod_manifest_metadata
from dunamodmanager.core.services.manifest.xml_writer import XmlListManifestWriter
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.services.profile_importers import ProfileTranslationEngine
from dunamodmanager.core.services.profile_service import ProfileService
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService
from dunamodmanager.core.staging import (
    build_staging_index,
    extract_mod_to_staging,
    get_mod_staging_dir,
    stage_mod,
)
from tests.integration.identity_helpers import local_mod_identity


def _mod(db, raw="100", source=ModSourceType.NEXUS, game="test_game"):
    identity = db.identities.get_or_create(ProviderModReference(game, source, raw))
    db.save_mod_metadata(game, identity.mod_uid, {"name": "Test Mod", "version": "1"})
    return identity.mod_uid


def _archive(db, uid, filename, fid="1", title="Test Mod", version="1"):
    root = config.get_game_download_dir("test_game")
    root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(root / filename, "w") as archive:
        archive.writestr("payload.txt", "payload")
    db.save_mod_files(
        "test_game",
        uid,
        [dict(row) for row in db.get_mod_files_all("test_game", uid)]
        + [
            {
                "file_id": fid,
                "file_name": filename,
                "name": title,
                "version": version,
                "category_id": 1,
                "category_name": "MAIN",
            }
        ],
    )
    db.save_downloaded_archive("test_game", uid, fid, filename, 7, "hash")
    db.save_local_file("test_game", uid, filename, ModStatus.DOWNLOADED)
    return root / filename


def test_scanner_resolves_raw_filename_to_uuid_and_reuses_it(isolated_db):
    db = isolated_db
    uid = _mod(db)
    _archive(db, uid, "Test Mod-100-1-0-1700000000.zip")
    # Remove registration to exercise raw parser -> identity lookup, not archive-map lookup.
    db.delete_downloaded_archive_by_name("test_game", "Test Mod-100-1-0-1700000000.zip")
    with db.get_connection() as conn:
        conn.execute("DELETE FROM local_files")
    scanner = LocalModScanner(db)
    first = scanner.scan_local_mods("test_game")
    second = scanner.scan_local_mods("test_game")
    assert first and second
    assert first[0]["mod_uid"] == second[0]["mod_uid"] == uid
    assert first[0]["provider_mod_id"] == "100"
    assert first[0]["url"].endswith("/mods/100")


def test_registered_archive_wins_over_nexus_looking_filename(isolated_db):
    db = isolated_db
    nexus = _mod(db)
    github = _mod(db, "TestTeam/Package", ModSourceType.GITHUB)
    _archive(db, github, "Test Mod-100-1-0-1700000000.zip")
    mods = LocalModScanner(db).scan_local_mods("test_game")
    assert len(mods) == 1
    assert mods[0]["mod_uid"] == github != nexus
    assert mods[0]["url"] == "https://github.com/TestTeam/Package"
    assert mods[0]["files"][0]["file_id"] == "1"


def test_scanner_multiple_components_and_tool_reference(isolated_db):
    db = isolated_db
    uid = _mod(db)
    _archive(db, uid, "first.zip", "1", "First Component")
    _archive(db, uid, "second.zip", "2", "Second Component")
    db.tools.save_tool(Tool("test_tool", "test_game", "Test Tool", "tool.exe", mod_uid=uid))
    mods = LocalModScanner(db).scan_local_mods("test_game", mod_uids=[uid])
    assert {m["mod_uid"] for m in mods} == {uid}
    assert {f["file_name"] for m in mods for f in m["files"]} == {"first.zip", "second.zip"}
    assert all(m["is_tool"] for m in mods)
    assert LocalModScanner(db).scan_local_mods("test_game", mod_uids=[str(uuid4())]) == []


def test_scanner_update_chains_do_not_cross_parent_ids(isolated_db):
    db = isolated_db
    first, second = _mod(db, "100"), _mod(db, "200")
    _archive(db, first, "first.zip", "1")
    _archive(db, second, "second.zip", "1")
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO mod_file_updates "
            "(game_id, mod_uid, old_file_id, new_file_id, uploaded_timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            ("test_game", second, "1", "9", 10),
        )
    # Renamed optional files only form a lineage through a parent-scoped chain.
    for uid in [first, second]:
        db.save_mod_files(
            "test_game",
            uid,
            [
                {
                    "file_id": "1",
                    "name": "Old component",
                    "version": "1",
                    "category_id": 3,
                    "category_name": "OPTIONAL",
                },
                {
                    "file_id": "9",
                    "name": "New renamed component",
                    "version": "2",
                    "uploaded_timestamp": 10,
                    "category_id": 3,
                    "category_name": "OPTIONAL",
                },
            ],
        )
    mods = LocalModScanner(db).scan_local_mods("test_game")
    by_uid = {mod["mod_uid"]: mod for mod in mods}
    assert by_uid[first]["files"][0]["update_file_id"] == ""
    assert by_uid[second]["files"][0]["update_file_id"] == "9"


def test_component_rules_store_real_parent_fks_and_choose_variant(isolated_db):
    db = isolated_db
    uid = _mod(db)
    first, second = make_component_key(uid, "first"), make_component_key(uid, "second")
    db.overwrites.set_mod_overwrite(
        "test_game", "default", uid, uid, dominant_component="first", subordinate_component="second"
    )
    row = db.overwrites.get_mod_overwrites("test_game", "default")[0]
    assert row["dominant_mod_uid"] == row["subordinate_mod_uid"] == uid
    assert row["dominant_component"] == "first"
    assert row["subordinate_component"] == "second"
    assert db.overwrites.get_dominant_mod("test_game", "default", [first, second]) == first
    assert (
        db.overwrites.get_dominant_mod(
            "test_game", "default", [first, make_component_key(uid, "third")]
        )
        is None
    )
    with pytest.raises(OverwriteCycleError):
        db.overwrites.set_mod_overwrite(
            "test_game",
            "default",
            uid,
            uid,
            dominant_component="second",
            subordinate_component="first",
        )
    assert len(db.overwrites.get_mod_overwrites("test_game", "default")) == 1


def test_parent_rule_applies_to_components_and_checks_mixed_scope_cycles(isolated_db):
    db = isolated_db
    first, second = _mod(db, "100"), _mod(db, "200")
    db.overwrites.set_mod_overwrite("test_game", "default", first, second)
    a, b = make_component_key(first, "a"), make_component_key(second, "b")
    assert db.overwrites.get_dominant_mod("test_game", "default", [a, b]) == a
    assert db.overwrites.would_create_cycle(
        "test_game", "default", second, first, dominant_component="b", subordinate_component="a"
    )
    with pytest.raises(OverwriteCycleError):
        db.overwrites.set_mod_overwrite(
            "test_game", "default", second, first, dominant_component="b", subordinate_component="a"
        )


@pytest.mark.parametrize("bad_component", ["../outside", "/absolute", "..", "folder\\child"])
def test_component_traversal_is_rejected(isolated_db, bad_component):
    db = isolated_db
    uid = _mod(db)
    with pytest.raises(ValueError):
        ModComponent(uid, bad_component)
    assert db.overwrites.get_mod_overwrites("test_game", "default") == []


def test_component_fk_scope_and_failure_are_atomic(isolated_db):
    db = isolated_db
    uid = _mod(db)
    other = _mod(db, game="other_game")
    with pytest.raises(sqlite3.IntegrityError):
        db.overwrites.set_mod_overwrite(
            "test_game",
            "new_profile",
            uid,
            other,
            dominant_component="a",
            subordinate_component="b",
        )
    assert db.profiles.get_profiles("test_game") == []
    with pytest.raises(ValueError):
        db.overwrites.set_mod_overwrite("test_game", "default", make_component_key(uid, "a"), uid)


def test_conflict_resolution_persists_separate_selectors(isolated_db, request):
    db = isolated_db
    uid = _mod(db)
    staging_root = config.get_game_staging_dir("test_game")
    first_folder, second_folder = f"First_{uid}", f"Second_{uid}"
    for folder in (first_folder, second_folder):
        s_dir = staging_root / folder
        s_dir.mkdir(parents=True, exist_ok=True)
        (s_dir / ".dmm_staged").write_text(f"{folder}.zip", encoding="utf-8")
        (s_dir / "shared.txt").write_text(folder, encoding="utf-8")
    service = ConflictService(db)
    request.addfinalizer(service.close)
    first, second = make_component_key(uid, first_folder), make_component_key(uid, second_folder)
    try:
        service.apply_conflict_resolution("test_game", "default", first, [first, second])
        assert service.resolve_winner([first, second], "test_game", "default") == first
    finally:
        from dunamodmanager.core.events import ProfileActivated, event_bus

        event_bus.unsubscribe(ProfileActivated, service._on_profile_activated)


def test_profile_duplication_preserves_component_rules_and_recipe_variants(isolated_db):
    db = isolated_db
    uid = _mod(db)
    db.profiles.create_profile("test_game", "source", "Source")
    db.profiles.save_profile_state(
        "test_game",
        "source",
        [{"mod_uid": uid, "file_name": "first.zip", "status": ModStatus.ENABLED}],
    )
    db.overwrites.set_mod_overwrite(
        "test_game", "source", uid, uid, dominant_component="first", subordinate_component="second"
    )
    variant = StagingRecipe.make_variant_key("First", "first.zip")
    db.save_staging_recipe(
        StagingRecipe("test_game", uid, profile_id="source", variant_key=variant)
    )
    cloned = ProfileService(db).duplicate_profile("test_game", "source", "Clone")
    assert db.profiles.get_profile_states("test_game", cloned)[0]["mod_uid"] == uid
    assert db.overwrites.get_mod_overwrites("test_game", cloned)[0]["dominant_component"] == "first"
    recipe = db.get_staging_recipe("test_game", uid, cloned, variant_key=variant)
    assert recipe is not None and recipe.mod_uid == uid and recipe.variant_key == variant


def test_profile_url_import_uses_provider_tuple_and_exact_file(isolated_db, tmp_path):
    db = isolated_db
    first = _mod(db)
    second = _mod(db, "TestTeam/Package", ModSourceType.GITHUB)
    _archive(db, first, "nexus.zip", "9")
    _archive(db, second, "github.zip", "9")
    local = LocalModScanner(db).scan_local_mods("test_game")
    result = ProfileTranslationEngine.parse_text(
        "https://www.nexusmods.com/test_game/mods/100/files/9", "test_game", local
    )
    assert result.matched_count == 1
    assert result.states[0]["mod_uid"] == first
    assert result.states[0]["file_name"] == "nexus.zip"
    profile = tmp_path / "urls.txt"
    profile.write_text("https://www.nexusmods.com/test_game/mods/300/files/9")
    service = ProfileService(db)
    profile_id, imported = service.import_profile_detailed("test_game", profile, local_mods=local)
    stub = db.identities.get_by_provider(
        ProviderModReference("test_game", ModSourceType.NEXUS, "300")
    )
    assert stub is not None and imported.matched_count == 0
    assert db.profiles.get_profile_states("test_game", profile_id)[0]["mod_uid"] == stub.mod_uid
    again, _ = service.import_profile_detailed("test_game", profile, local_mods=local)
    assert db.profiles.get_profile_states("test_game", again)[0]["mod_uid"] == stub.mod_uid
    assert db.mods.count_local_files_for_mod("test_game", stub.mod_uid) == 0


def test_native_profile_roundtrip_keeps_parent_uuid(isolated_db, tmp_path):
    db = isolated_db
    uid = _mod(db)
    db.profiles.create_profile("test_game", "original", "Original")
    db.profiles.save_profile_state(
        "test_game",
        "original",
        [{"mod_uid": uid, "file_name": "payload.zip", "status": ModStatus.ENABLED}],
    )
    service = ProfileService(db)
    path = tmp_path / "profile.json"
    service.export_profile("test_game", "original", path)
    assert json.loads(path.read_text())["states"][0]["mod_uid"] == uid
    imported, _ = service.import_profile_detailed("test_game", path, local_mods=[])
    assert db.profiles.get_profile_states("test_game", imported)[0]["mod_uid"] == uid


def test_recipe_service_keeps_variants_under_parent(isolated_db):
    db = isolated_db
    uid = _mod(db)
    service = StagingRecipeService(db)
    keys = [StagingRecipe.make_variant_key("Component", name) for name in ["one.zip", "two.zip"]]
    for key in keys:
        service.save_recipe(StagingRecipe("test_game", uid, variant_key=key))
    assert service.get_recipe("test_game", uid, variant_key=keys[0]).mod_uid == uid
    assert service.delete_recipe("test_game", uid, variant_key=keys[0])
    assert service.get_recipe("test_game", uid, variant_key=keys[1]) is not None


def test_transform_recipe_uses_variant_key_and_uuid(isolated_db, tmp_path):
    db = isolated_db
    uid = _mod(db)
    stage = tmp_path / "stage"
    (stage / "Wrapper" / "Data").mkdir(parents=True)
    (stage / "Wrapper" / "Data" / "payload.txt").write_text("payload")
    plugin = SimpleNamespace(
        domain_name="test_game",
        archive_transforms=[],
        allowed_custom_folders=["Data"],
        allowed_root_files=[],
        protected_binaries=[],
    )
    recipe = ArchiveTransformEngine().evaluate_transforms(stage, plugin, uid, "Test", "one.zip")
    assert recipe is not None
    assert recipe.mod_uid == uid
    assert recipe.variant_key == StagingRecipe.make_variant_key("Test", "one.zip")


@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOSPC])
def test_extraction_failure_preserves_prior_variant(isolated_db, tmp_path, monkeypatch, failure):
    db = isolated_db
    uid = _mod(db)
    archive = _archive(db, uid, "payload.zip")
    target = get_mod_staging_dir("test_game", uid, "Test")
    target.mkdir(parents=True)
    (target / "keep.txt").write_text("old")

    def fail(source, destination):
        (destination / "partial.txt").write_text("partial")
        raise OSError(failure, "failure")

    monkeypatch.setattr("dunamodmanager.core.staging.extract_archive", fail)
    with pytest.raises(OSError) as caught:
        extract_mod_to_staging(archive, "test_game", uid, "Test")
    assert caught.value.errno == failure
    assert (target / "keep.txt").read_text() == "old"
    assert not list(target.parent.glob("*.extract.*"))


def test_staging_paths_and_manifests_share_parent_uuid(isolated_db):
    db = isolated_db
    uid = _mod(db)
    first = get_mod_staging_dir("test_game", uid, "First Component")
    second = get_mod_staging_dir("test_game", uid, "Second Component")
    assert first != second
    first.mkdir(parents=True)
    second.mkdir()
    index = build_staging_index("test_game")
    assert set(index.mod_uid_dirs[uid]) == {first, second}
    deployment = first.parent / "deployment"
    deployment.mkdir()
    stage_mod(first, deployment, plugin=SimpleNamespace(), is_isolated_tool=True)
    manifest = DeploymentManifest.load(first / ".dmm_manifest.json")
    assert manifest is not None and manifest.mod_uid == uid
    assert str(UUID(manifest.mod_uid)) == uid
    with pytest.raises(ValueError):
        get_mod_staging_dir("test_game", "../outside", "Test")


def test_game_manifest_identity_is_independent_of_library_uuid(isolated_db, tmp_path):
    db = isolated_db
    uid = _mod(db)
    (tmp_path / "About").mkdir()
    (tmp_path / "About" / "About.xml").write_text(
        "<ModMetaData><packageId>test.author.package</packageId></ModMetaData>"
    )
    metadata = extract_mod_manifest_metadata(tmp_path)
    entry = ManifestEntry(uid, "Test", package_id=metadata["package_id"], metadata=metadata)
    plugin = SimpleNamespace(game_id="test_game", deploy_order=SimpleNamespace(entry_mapping={}))
    output = XmlListManifestWriter().generate_content([entry], plugin)
    assert "test.author.package" in output and uid not in output

    with pytest.raises(ManifestSerializationError):
        LsxManifestWriter().generate_content([ManifestEntry(uid, "Missing package UUID")], plugin)

    valid_lsx_entry = ManifestEntry(uid, "Valid Entry", uuid="33333333-4444-5555-6666-777777777777")
    lsx_out = LsxManifestWriter().generate_content([valid_lsx_entry], plugin)
    assert "33333333-4444-5555-6666-777777777777" in lsx_out and uid not in lsx_out


def test_tool_rules_match_provider_id_using_registry(isolated_db):
    db = isolated_db
    uid = _mod(db)
    other = _mod(db, "TestTeam/Package", ModSourceType.GITHUB)
    service = ToolDiscoveryService(db=db)
    rule = PreconfiguredTool("configured", "Configured", match=ToolMatchRule(nexus_mod_ids=["100"]))

    def tool(parent):
        return Tool("unrelated", "test_game", "Unrelated", "unrelated.exe", mod_uid=parent)

    matching = service.create_detection_snapshot(
        "test_game", [tool(uid)], [], nexus_mod_ids=rule.match.nexus_mod_ids
    ).state_for(rule)
    unrelated = service.create_detection_snapshot(
        "test_game", [tool(other)], [], nexus_mod_ids=rule.match.nexus_mod_ids
    ).state_for(rule)
    assert matching.registered
    assert not unrelated.registered


def test_profile_draft_exports_uuid_and_rejects_empty_identity(isolated_db):
    db = isolated_db
    uid = _mod(db)
    draft = ProfileDraftSession(
        "test_game",
        "draft",
        "Draft",
        {"first.zip": {"mod_uid": uid, "status": ModStatus.DOWNLOADED}},
    )
    draft.toggle_mod("first.zip")
    states = draft.export_states_for_db()
    assert states == [{"mod_uid": uid, "file_name": "first.zip", "status": ModStatus.ENABLED}]
    db.profiles.create_profile("test_game", "draft", "Draft")
    db.profiles.save_profile_state("test_game", "draft", states)
    assert db.profiles.get_profile_states("test_game", "draft")[0]["mod_uid"] == uid
    missing = ProfileDraftSession(
        "test_game", "missing", "Missing", {"unknown.zip": ModStatus.ENABLED}
    )
    with pytest.raises(KeyError):
        missing.export_states_for_db()


@pytest.mark.parametrize("operation", ["stage_mod", "enable_mod", "delete_local_file"])
def test_installation_rejects_mismatched_archive_owner_before_io(isolated_db, operation):
    db = isolated_db
    first, second = _mod(db, "100"), _mod(db, "200")
    archive = _archive(db, first, "payload.zip")
    service = ModService(db)
    with pytest.raises(ValueError):
        if operation == "delete_local_file":
            service.delete_local_file("test_game", archive.name, mod_uid=second)
        else:
            getattr(service, operation)("test_game", second, "Test", archive.name)
    assert archive.exists()
    assert db.get_local_file_status("test_game", archive.name) == ModStatus.DOWNLOADED


def test_profile_text_import_preserves_missing_reference_without_installing_it(isolated_db):
    db = isolated_db
    service = ProfileService(db)
    first, result = service.import_profile_from_text(
        "test_game", "https://github.com/TestTeam/Package", local_mods=[]
    )
    assert result.matched_count == 0
    uid = db.profiles.get_profile_states("test_game", first)[0]["mod_uid"]
    identity = db.identities.get(uid)
    assert identity is not None and identity.provider_mod_id == "TestTeam/Package"
    assert db.mods.count_local_files_for_mod("test_game", uid) == 0
    second, _ = service.import_profile_from_text(
        "test_game", "https://github.com/TestTeam/Package", local_mods=[]
    )
    assert db.profiles.get_profile_states("test_game", second)[0]["mod_uid"] == uid


@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOSPC])
def test_failed_staging_backup_keeps_old_content(isolated_db, monkeypatch, failure):
    db = isolated_db
    uid = _mod(db)
    archive = _archive(db, uid, "payload.zip")
    target = get_mod_staging_dir("test_game", uid, "Test")
    target.mkdir(parents=True)
    (target / "keep.txt").write_text("old")
    original = Path.rename

    def fail_backup(self, destination):
        if self == target:
            raise OSError(failure, "cannot preserve old staging")
        return original(self, destination)

    monkeypatch.setattr(Path, "rename", fail_backup)
    with pytest.raises(OSError):
        extract_mod_to_staging(archive, "test_game", uid, "Test")
    assert (target / "keep.txt").read_text() == "old"
    assert not list(target.parent.glob("*.extract.*"))


@pytest.fixture
def installation_plugin(tmp_path):
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule
    from dunamodmanager.core.plugins.registry import plugin_registry

    deployment = tmp_path / "game"
    deployment.mkdir()
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=deployment,
        deployment_rules=[DeploymentRule("**", "symlink")],
    )
    plugin_registry._plugins[plugin.game_id] = plugin
    return plugin


def test_installation_lifecycle_preserves_parent_and_file_records(isolated_db, installation_plugin):
    db = isolated_db
    uid = _mod(db)
    _archive(db, uid, "payload.zip")
    service = ModService(db)
    service.stage_mod("test_game", uid, "Test Mod", "payload.zip")
    assert db.get_local_file_status("test_game", "payload.zip") == ModStatus.DISABLED
    service.enable_mod("test_game", uid, "Test Mod", "payload.zip")
    deployed = installation_plugin.deployment_root / "payload.txt"
    assert deployed.is_symlink() and deployed.read_text() == "payload"
    assert db.get_local_file_status("test_game", "payload.zip") == ModStatus.ENABLED
    service.disable_mod("test_game", uid, "Test Mod", "payload.zip")
    assert not deployed.exists()
    assert db.get_local_file_status("test_game", "payload.zip") == ModStatus.DISABLED
    service.unstage_mod("test_game", uid, "Test Mod", "payload.zip")
    assert db.get_local_file_status("test_game", "payload.zip") == ModStatus.DOWNLOADED
    assert db.identities.get(uid) is not None
    assert db.get_downloaded_archive_filename("test_game", uid, "1") == "payload.zip"


def test_component_fallback_keeps_another_enabled_component_of_same_parent(
    isolated_db, installation_plugin, request
):
    db = isolated_db
    from dunamodmanager.core.staging import disable_mod

    uid = _mod(db)
    directories = []
    for title, filename in [("First", "first.zip"), ("Second", "second.zip")]:
        directory = get_mod_staging_dir("test_game", uid, title)
        directory.mkdir(parents=True)
        (directory / ".dmm_staged").write_text(filename)
        (directory / "shared.txt").write_text(title)
        db.save_local_file("test_game", uid, filename, ModStatus.ENABLED)
        db.set_active_file("test_game", uid, title, filename)
        stage_mod(directory, installation_plugin.deployment_root, plugin=installation_plugin)
        directories.append(directory)
    db.overwrites.set_mod_overwrite(
        "test_game",
        "default",
        uid,
        uid,
        dominant_component=directories[1].name,
        subordinate_component=directories[0].name,
    )
    service = ConflictService(db)
    request.addfinalizer(service.close)
    try:
        candidates = service.get_active_providers_for_path(
            "test_game",
            "shared.txt",
            exclude_mod_uid=uid,
            exclude_source_folder=directories[1].name,
        )
        assert len(candidates) == 1
        assert candidates[0]["source_folder"] == directories[0].name
        assert service.get_path_superseded_by(
            "test_game", "default", uid, "shared.txt", source_folder=directories[0].name
        ) == make_component_key(uid, directories[1].name)
        disable_mod(
            directories[1],
            installation_plugin.deployment_root,
            plugin=installation_plugin,
            conflict_service=service,
            game_id="test_game",
            profile_id="default",
        )
        assert (installation_plugin.deployment_root / "shared.txt").read_text() == "First"
    finally:
        from dunamodmanager.core.events import ProfileActivated, event_bus

        event_bus.unsubscribe(ProfileActivated, service._on_profile_activated)


def test_deploy_order_relinks_all_enabled_components_under_one_parent(
    isolated_db, installation_plugin
):
    db = isolated_db
    from dunamodmanager.core.plugins.models import DeployOrderConfig
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService

    installation_plugin.deploy_order = DeployOrderConfig(enabled=True, target_patterns=["*.pak"])
    uid = _mod(db)
    db.profiles.create_profile("test_game", "default", "Default")
    for title, filename in [("First", "first.zip"), ("Second", "second.zip")]:
        directory = get_mod_staging_dir("test_game", uid, title)
        directory.mkdir(parents=True)
        (directory / ".dmm_staged").write_text(filename)
        (directory / f"{title}.pak").write_text(title)
        db.save_local_file("test_game", uid, filename, ModStatus.ENABLED)
        db.set_active_file("test_game", uid, title, filename)
        stage_mod(
            directory,
            installation_plugin.deployment_root,
            plugin=installation_plugin,
            order_index=1,
            tier="HEAD",
        )
    db.deploy_order.set_batch_mod_orders("test_game", "default", [(uid, "HEAD", 1, 20)])
    service = DeployOrderService(db)
    touched = service.relink_mod("test_game", uid, profile_id="default")
    assert isinstance(touched, list) and len(touched) == 2
    assert (installation_plugin.deployment_root / "0020_First.pak").read_text() == "First"
    assert (installation_plugin.deployment_root / "0020_Second.pak").read_text() == "Second"
    db.deploy_order.set_batch_mod_orders("test_game", "default", [(uid, "HEAD", 1, 30)])
    result = service.relink_all_orders("test_game", profile_id="default")
    assert isinstance(result, dict) and len(result[uid]) == 2
    assert (installation_plugin.deployment_root / "0030_First.pak").read_text() == "First"
    assert (installation_plugin.deployment_root / "0030_Second.pak").read_text() == "Second"


def test_profile_links_keep_two_files_under_one_parent(isolated_db):
    db = isolated_db
    uid = _mod(db)
    _archive(db, uid, "first.zip", "1", "First")
    _archive(db, uid, "second.zip", "2", "Second")
    local = LocalModScanner(db).scan_local_mods("test_game")
    result = ProfileTranslationEngine.parse_text(
        "https://www.nexusmods.com/test_game/mods/100/files/1\n"
        "https://www.nexusmods.com/test_game/mods/100/files/2",
        "test_game",
        local,
    )
    assert result.matched_count == 2
    assert {row["mod_uid"] for row in result.states} == {uid}
    assert {row["file_name"] for row in result.states} == {"first.zip", "second.zip"}


def test_profile_import_does_not_choose_arbitrary_file_when_parent_is_ambiguous(isolated_db):
    db = isolated_db
    uid = _mod(db)
    _archive(db, uid, "first.zip", "1", "First")
    _archive(db, uid, "second.zip", "2", "Second")
    local = LocalModScanner(db).scan_local_mods("test_game")
    profile, result = ProfileService(db).import_profile_from_text(
        "test_game", "https://www.nexusmods.com/test_game/mods/100", local_mods=local
    )
    assert result.matched_count == 0
    state = db.profiles.get_profile_states("test_game", profile)[0]
    assert state["mod_uid"] == uid and state["file_name"].startswith("external:")


def test_invalid_profile_uuid_does_not_create_profile(isolated_db, tmp_path):
    db = isolated_db
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"states": [{"mod_uid": "100", "file_name": "bad.zip"}]}))
    with pytest.raises(ValueError):
        ProfileService(db).import_profile("test_game", path)
    assert db.profiles.get_profiles("test_game") == []


def test_orderability_cache_is_scoped_to_component(isolated_db, installation_plugin):
    db = isolated_db
    from dunamodmanager.core.plugins.models import DeployOrderConfig
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService

    installation_plugin.deploy_order = DeployOrderConfig(enabled=True, target_patterns=["*.pak"])
    uid = _mod(db)
    first = get_mod_staging_dir("test_game", uid, "First")
    second = get_mod_staging_dir("test_game", uid, "Second")
    first.mkdir(parents=True)
    second.mkdir()
    (first / "unorderable.txt").write_text("plain")
    (second / "orderable.pak").write_text("orderable")
    service = DeployOrderService(db)
    assert not service.has_orderable_files("test_game", uid, staging_dir=first)
    assert service.has_orderable_files("test_game", uid, staging_dir=second)


def test_corrupt_profile_archive_does_not_create_empty_profile(isolated_db, tmp_path):
    db = isolated_db
    path = tmp_path / "corrupt.zip"
    path.write_bytes(b"not an archive")
    with pytest.raises(zipfile.BadZipFile):
        ProfileService(db).import_profile("test_game", path)
    assert db.profiles.get_profiles("test_game") == []


@pytest.mark.parametrize("source", list(ModSourceType))
def test_targeted_scan_resolves_only_encountered_identities(isolated_db, monkeypatch, source):
    db = isolated_db
    if source == ModSourceType.OFFSITE:
        uid = local_mod_identity(db, "test_game").mod_uid
        db.save_mod_metadata("test_game", uid, {"name": "Local Package", "version": "1"})
    else:
        raw = "100" if source == ModSourceType.NEXUS else "TestOwner/TestPackage"
        uid = _mod(db, raw, source)
    unrelated = _mod(db, "200")
    _archive(db, uid, "Test Mod-100-1-0-1700000000.zip", "1", "First Component")
    _archive(db, uid, "second.zip", "2", "Second Component")
    _archive(db, unrelated, "unrelated.zip")
    scanner = LocalModScanner(db)
    expected = [mod for mod in scanner.scan_local_mods("test_game") if mod["mod_uid"] == uid]
    assert expected

    def reject_whole_game_read(game):
        raise AssertionError("A targeted scan must not fetch the entire identity table")

    monkeypatch.setattr(db.identities, "list_for_game", reject_whole_game_read)
    actual = scanner.scan_local_mods("test_game", target_ids={uid})
    assert {mod["title"] for mod in actual} == {mod["title"] for mod in expected}
    assert {f["file_name"] for mod in actual for f in mod["files"]} == {
        "Test Mod-100-1-0-1700000000.zip",
        "second.zip",
    }
    assert all(mod["mod_uid"] == uid and mod["source"] == source for mod in actual)
    assert scanner.scan_local_mods("test_game", mod_uids=[str(uuid4())]) == []
    assert db.identities.get(uid) is not None
