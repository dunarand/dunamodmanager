"""Unit tests for load-order manifest writers (txt, xml, lsx) and metadata extraction."""

import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services.manifest import (
    LsxManifestWriter,
    ManifestEntry,
    ManifestSerializationError,
    TxtLinesManifestWriter,
    XmlListManifestWriter,
    extract_mod_manifest_metadata,
    get_manifest_writer,
)
from dunamodmanager.core.services.manifest.lsx_writer import GUSTAV_X_UUID
from dunamodmanager.core.services.manifest.sync_service import ManifestSyncService


def _create_mock_plugin(strategy: str, mapping: dict | None = None) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy=strategy,
            output_file="loadorder.txt",
            entry_mapping=mapping or {},
        ),
    )


def test_txt_lines_manifest_writer(tmp_path: Path) -> None:
    plugin = _create_mock_plugin("text_lines")
    writer = TxtLinesManifestWriter()

    entries = [
        ManifestEntry(
            mod_uid="2df141d1-4517-5148-8259-ba73a581f972",
            name="Mod A",
            folder_name="ModA_Folder",
            enabled=True,
        ),
        ManifestEntry(
            mod_uid="c2408a40-9ab7-5be3-a727-eee836d96fe0",
            name="Mod B",
            folder_name="ModB_Folder",
            enabled=False,
        ),
        ManifestEntry(
            mod_uid="71b95046-ef28-52af-8368-b0b06a9fc459",
            name="Mod C",
            folder_name="ModC_Folder",
            enabled=True,
        ),
    ]

    content = writer.generate_content(entries, plugin)
    assert content == "ModA_Folder\nModC_Folder\n"

    parsed = writer.parse_content("# Comment\nModA_Folder\n\nModC_Folder\n// Another comment")
    assert parsed == ["ModA_Folder", "ModC_Folder"]

    # Test atomic write and backup rotation
    target_file = tmp_path / "mod_order.txt"
    writer.write(entries, target_file, plugin, retention=3)
    assert target_file.read_text(encoding="utf-8") == content

    # Modify entries and write again -> triggers backup
    entries_v2 = [
        ManifestEntry(
            mod_uid="2df141d1-4517-5148-8259-ba73a581f972",
            name="Mod A",
            folder_name="ModA_Folder",
            enabled=True,
        )
    ]
    writer.write(entries_v2, target_file, plugin, retention=3)

    assert target_file.read_text(encoding="utf-8") == "ModA_Folder\n"
    backup = tmp_path / "mod_order.txt.dmm.bak"
    assert backup.exists()
    assert backup.read_text(encoding="utf-8") == content

    # Test restore backup
    writer.restore_backup(target_file, backup)
    assert target_file.read_text(encoding="utf-8") == content


def test_restore_backup_source_disappears_without_leaking_descriptor(tmp_path, monkeypatch):
    manifest_dir = tmp_path / "manifests"
    manifest_dir.mkdir()
    target = manifest_dir / "loadorder.txt"
    target.write_text("current")
    backup = manifest_dir / "loadorder.bak"
    backup.write_text("previous")
    open_file = open
    mkstemp = tempfile.mkstemp
    descriptors = []

    def remove_source_on_open(path, *args, **kwargs):
        if path == backup:
            backup.unlink()
        return open_file(path, *args, **kwargs)

    def record_descriptor(*args, **kwargs):
        fd, path = mkstemp(*args, **kwargs)
        descriptors.append(fd)
        return fd, path

    monkeypatch.setattr("builtins.open", remove_source_on_open)
    monkeypatch.setattr(tempfile, "mkstemp", record_descriptor)
    with pytest.raises(FileNotFoundError):
        TxtLinesManifestWriter().restore_backup(target, backup)

    assert target.read_text() == "current"
    assert list(manifest_dir.iterdir()) == [target]
    for fd in descriptors:
        try:
            with pytest.raises(OSError):
                os.fstat(fd)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


def test_xml_list_manifest_writer(tmp_path: Path) -> None:
    plugin = _create_mock_plugin(
        "xml_manifest",
        mapping={
            "root_tag": "ModsConfigData",
            "container_tag": "activeMods",
            "item_tag": "li",
            "id_field": "package_id",
        },
    )
    writer = XmlListManifestWriter()

    entries = [
        ManifestEntry(
            mod_uid="7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
            name="Mod 1",
            enabled=True,
            metadata={"package_id": "author.mod.core"},
        ),
        ManifestEntry(
            mod_uid="40689e5a-7d46-5d47-8d0a-054b57c8de99",
            name="Mod 2",
            enabled=True,
            metadata={"package_id": "author.mod.exp"},
        ),
    ]

    content = writer.generate_content(entries, plugin)
    assert "<activeMods>" in content
    assert "<li>author.mod.core</li>" in content
    assert "<li>author.mod.exp</li>" in content

    parsed = writer.parse_content(content)
    assert parsed == ["author.mod.core", "author.mod.exp"]


def test_lsx_manifest_writer(tmp_path: Path) -> None:
    plugin = _create_mock_plugin("lsx_manifest")
    writer = LsxManifestWriter()

    entries = [
        ManifestEntry(
            mod_uid="7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
            name="Custom Mod",
            folder_name="CustomMod",
            uuid="11111111-2222-3333-4444-555555555555",
            version="144115188075855872",
            enabled=True,
        )
    ]

    content = writer.generate_content(entries, plugin)
    assert "CustomMod" in content
    assert writer.parse_content(content) == [GUSTAV_X_UUID, entries[0].uuid]


def test_extract_mod_manifest_metadata(tmp_path: Path) -> None:
    # 1. Test info.json extraction
    mod_dir_bg3 = tmp_path / "bg3_mod"
    mod_dir_bg3.mkdir()
    (mod_dir_bg3 / "info.json").write_text(
        """{
            "mods": [{
                "Name": "Example Spell",
                "Folder": "ExampleSpell",
                "UUID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                "Version64": "36028797018963968"
            }]
        }""",
        encoding="utf-8",
    )

    meta_bg3 = extract_mod_manifest_metadata(mod_dir_bg3)
    assert meta_bg3["uuid"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert meta_bg3["folder_name"] == "ExampleSpell"
    assert meta_bg3["name"] == "Example Spell"

    # 2. Test RimWorld About/About.xml extraction
    mod_dir_rw = tmp_path / "rw_mod"
    about_dir = mod_dir_rw / "About"
    about_dir.mkdir(parents=True)
    (about_dir / "About.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
        <ModMetaData>
            <name>Awesome Mod</name>
            <packageId>creator.awesomemod</packageId>
        </ModMetaData>""",
        encoding="utf-8",
    )

    meta_rw = extract_mod_manifest_metadata(mod_dir_rw)
    assert meta_rw["package_id"] == "creator.awesomemod"
    assert meta_rw["uuid"] == "creator.awesomemod"
    assert meta_rw["name"] == "Awesome Mod"


def test_get_manifest_writer_factory() -> None:
    assert isinstance(get_manifest_writer("text_lines"), TxtLinesManifestWriter)
    assert isinstance(get_manifest_writer("xml_manifest"), XmlListManifestWriter)
    assert isinstance(get_manifest_writer("lsx_manifest"), LsxManifestWriter)
    assert get_manifest_writer("prefix_rename") is None
    assert get_manifest_writer("unknown") is None


def test_extract_mod_manifest_metadata_pak_and_mapping(tmp_path: Path) -> None:
    # 1. Test pak stem fallback when no info.json/meta.lsx is present
    mod_dir_pak = tmp_path / "pak_mod"
    mod_dir_pak.mkdir()
    (mod_dir_pak / "CoolMod.pak").write_text("data", encoding="utf-8")

    meta_pak = extract_mod_manifest_metadata(
        mod_dir_pak,
        entry_mapping={"mapped_id": "{folder}_custom", "direct": "folder"},
    )
    assert meta_pak["folder"] == "CoolMod"
    assert meta_pak["name"] == "CoolMod"
    assert meta_pak["mapped_id"] == "CoolMod_custom"
    assert meta_pak["direct"] == "CoolMod"

    # 2. Test detected folder from .dmm_manifest.json
    mod_dir_manifest = tmp_path / "101_Sanitized_Title"
    mod_dir_manifest.mkdir()
    (mod_dir_manifest / ".dmm_manifest.json").write_text(
        (
            '{"mod_uid":"00000000-0000-4000-8000-000000000101","deployed_files": [{"rel_path": "'
            'Mods/modExampleMod/content/scripts.ws", "strategy": "symlink"}]}'
        ),
        encoding="utf-8",
    )
    meta_manifest = extract_mod_manifest_metadata(mod_dir_manifest)
    assert meta_manifest["folder"] == "modExampleMod"
    assert meta_manifest["name"] == "modExampleMod"


def test_build_manifest_entries_with_ordered_mods(tmp_path: Path) -> None:
    plugin = _create_mock_plugin("text_lines")
    mock_dos = MagicMock()
    mock_dos.get_ordered_mods.return_value = [
        {
            "mod_uid": "8445745e-c524-5369-82cf-45014f45c4f3",
            "title": "Mod Title",
            "is_enabled": True,
            "order_index": None,
        },
        {
            "mod_uid": "a8b1c891-2159-55c2-919c-25228e41aa91",
            "title": "Disabled Mod",
            "is_enabled": False,
            "order_index": 10,
        },
    ]

    service = ManifestSyncService(db=MagicMock(), deploy_order_service=mock_dos)
    entries = service.build_manifest_entries(plugin)
    assert len(entries) == 1
    assert entries[0].mod_uid == "8445745e-c524-5369-82cf-45014f45c4f3"
    assert entries[0].name == "Mod Title"
    assert entries[0].order_index == 0


def test_manifest_sync_service_import_from_manifest(tmp_path: Path) -> None:
    manifest_file = tmp_path / "loadorder.txt"
    manifest_file.write_text("Mod B\nMod A\n", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deployment_root=tmp_path,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file=str(manifest_file),
            step_size=10,
        ),
    )

    mock_db = MagicMock()
    mock_dos = MagicMock()
    mock_dos.get_ordered_mods.return_value = [
        {
            "mod_uid": "8445745e-c524-5369-82cf-45014f45c4f3",
            "title": "Mod A",
            "is_enabled": True,
            "order_index": 1010,
        },
        {
            "mod_uid": "a8b1c891-2159-55c2-919c-25228e41aa91",
            "title": "Mod B",
            "is_enabled": True,
            "order_index": 1020,
        },
    ]

    service = ManifestSyncService(db=mock_db, deploy_order_service=mock_dos)
    success = service.import_from_manifest(plugin)
    assert success is True

    mock_db.deploy_order.set_batch_mod_orders.assert_called_once()
    call_args = mock_db.deploy_order.set_batch_mod_orders.call_args[0]
    domain_arg, prof_arg, new_orders = call_args
    assert domain_arg == "test_domain"
    assert new_orders[0][0] == "a8b1c891-2159-55c2-919c-25228e41aa91"
    assert new_orders[0][3] == 1010
    assert new_orders[1][0] == "8445745e-c524-5369-82cf-45014f45c4f3"
    assert new_orders[1][3] == 1020


def test_txt_lines_manifest_writer_template_context_and_precedence() -> None:
    # 1. Verify {uuid} template formatting with normal metadata dictionary
    plugin = _create_mock_plugin("text_lines", mapping={"line_template": "{uuid}"})
    writer = TxtLinesManifestWriter()

    entry = ManifestEntry(
        mod_uid="mod_1",
        name="Test Name",
        folder_name="TestFolder",
        uuid="test-uuid-1234",
        version="1.0",
        enabled=True,
        metadata={
            "name": "Test Name",
            "uuid": "test-uuid-1234",
            "version": "1.0",
            "folder_name": "TestFolder",
        },
    )

    content = writer.generate_content([entry], plugin)
    # Must emit test-uuid-1234, NOT TestFolder
    assert content == "test-uuid-1234\n"

    # 2. Key precedence: canonical non-empty fields override metadata
    entry_override = ManifestEntry(
        mod_uid="mod_2",
        name="CanonicalName",
        folder_name="CanonicalFolder",
        uuid="canonical-uuid",
        version="2.0",
        enabled=True,
        metadata={
            "name": "MetaName",
            "uuid": "meta-uuid",
            "version": "1.0",
            "folder_name": "MetaFolder",
            "Author": "ModAuthor",
            "MD5": "abc123md5",
        },
    )
    plugin_multi = _create_mock_plugin(
        "text_lines",
        mapping={"line_template": "{uuid} | {name} | {version} | {folder_name} | {Author}"},
    )
    content_multi = writer.generate_content([entry_override], plugin_multi)
    assert content_multi == "canonical-uuid | CanonicalName | 2.0 | CanonicalFolder | ModAuthor\n"

    # 3. Canonical empty fields fall back to metadata values
    entry_fallback = ManifestEntry(
        mod_uid="mod_3",
        name="",
        folder_name="",
        uuid="",
        version="",
        enabled=True,
        metadata={
            "name": "FallbackName",
            "uuid": "fallback-uuid",
            "version": "3.5",
            "folder_name": "FallbackFolder",
        },
    )
    plugin_fallback = _create_mock_plugin(
        "text_lines",
        mapping={"line_template": "{uuid} | {name} | {version} | {folder_name}"},
    )
    content_fallback = writer.generate_content([entry_fallback], plugin_fallback)
    assert content_fallback == "fallback-uuid | FallbackName | 3.5 | FallbackFolder\n"


def test_txt_lines_manifest_writer_template_rejections(tmp_path: Path) -> None:
    writer = TxtLinesManifestWriter()

    # 1. Unknown placeholder raises ManifestSerializationError
    plugin_unknown = _create_mock_plugin(
        "text_lines", mapping={"line_template": "{uuid} - {nonexistent_placeholder}"}
    )
    entry = ManifestEntry(mod_uid="mod_1", name="Mod1", uuid="uuid-1", enabled=True)
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry], plugin_unknown)
    assert "unknown placeholder 'nonexistent_placeholder'" in str(exc_info.value)

    # 2. Malformed template format raises ManifestSerializationError
    plugin_malformed = _create_mock_plugin(
        "text_lines", mapping={"line_template": "{uuid:badformat}"}
    )
    with pytest.raises(ManifestSerializationError):
        writer.generate_content([entry], plugin_malformed)

    # 3. Required identity placeholder ({uuid}) with empty value raises ManifestSerializationError
    plugin_uuid = _create_mock_plugin("text_lines", mapping={"line_template": "{uuid}"})
    entry_empty_uuid = ManifestEntry(mod_uid="mod_2", name="Mod2", uuid="", enabled=True)
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry_empty_uuid], plugin_uuid)
    assert "empty value for required placeholder 'uuid'" in str(exc_info.value)

    # 4. Empty evaluated line raises ManifestSerializationError
    plugin_spaces = _create_mock_plugin("text_lines", mapping={"line_template": "   "})
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry], plugin_spaces)
    assert "evaluated to empty string" in str(exc_info.value)


def test_txt_lines_manifest_writer_no_silent_fallback() -> None:
    writer = TxtLinesManifestWriter()

    # Configured id_field="uuid" must not fall back to package_id or folder_name
    plugin_uuid = _create_mock_plugin("text_lines", mapping={"id_field": "uuid"})
    entry_no_uuid = ManifestEntry(
        mod_uid="mod_1",
        name="Mod1",
        package_id="pkg.mod1",
        folder_name="Mod1Folder",
        uuid="",
        enabled=True,
    )
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry_no_uuid], plugin_uuid)
    assert "missing required identity field 'uuid'" in str(exc_info.value)

    # Configured id_field="package_id" must not fall back
    plugin_pkg = _create_mock_plugin("text_lines", mapping={"id_field": "package_id"})
    entry_no_pkg = ManifestEntry(
        mod_uid="mod_2",
        name="Mod2",
        package_id="",
        folder_name="Mod2Folder",
        uuid="uuid-2",
        enabled=True,
    )
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry_no_pkg], plugin_pkg)
    assert "missing required identity field 'package_id'" in str(exc_info.value)


def test_xml_list_manifest_writer_no_silent_fallback() -> None:
    writer = XmlListManifestWriter()

    # id_field="package_id" with empty package_id must raise, not fall back to folder_name
    plugin = _create_mock_plugin("xml_manifest", mapping={"id_field": "package_id"})
    entry_no_id = ManifestEntry(
        mod_uid="mod_1",
        name="Mod1",
        package_id="",
        folder_name="Mod1_Folder",
        enabled=True,
    )
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry_no_id], plugin)
    assert "missing required identity field 'package_id'" in str(exc_info.value)


def test_lsx_manifest_writer_validates_uuid_identity() -> None:
    writer = LsxManifestWriter()
    plugin = _create_mock_plugin("lsx_manifest")

    # 1. Enabled entry with missing UUID raises ManifestSerializationError
    entry_missing_uuid = ManifestEntry(
        mod_uid="mod_1",
        name="Missing UUID Mod",
        folder_name="MissingUUIDMod",
        uuid="",
        enabled=True,
    )
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry_missing_uuid], plugin)
    assert "missing required UUID identity" in str(exc_info.value)
    assert "Missing UUID Mod" in str(exc_info.value)

    # 2. Disabled entry with missing UUID is safely ignored
    entry_disabled = ManifestEntry(
        mod_uid="mod_2",
        name="Disabled Mod",
        uuid="",
        enabled=False,
    )
    valid_entry = ManifestEntry(
        mod_uid="mod_3",
        name="Valid Mod",
        uuid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        enabled=True,
    )
    content = writer.generate_content([entry_disabled, valid_entry], plugin)
    assert "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" in content
    assert "Disabled Mod" not in content

    # 3. Unresolved packed metadata explicitly reported
    entry_packed = ManifestEntry(
        mod_uid="mod_4",
        name="Packed Mod",
        enabled=True,
        metadata={
            "unresolved_packed_metadata": True,
            "unresolved_packed_file": "PackedMod.pak",
        },
    )
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry_packed], plugin)
    assert "PackedMod.pak" in str(exc_info.value)
    assert "unresolved metadata" in str(exc_info.value)


def test_manifest_writers_preserve_existing_file_on_error(tmp_path: Path) -> None:
    # 1. Text writer preserves existing output on failure
    txt_file = tmp_path / "mod_order.txt"
    original_txt = "KeepThis_Mod1\nKeepThis_Mod2\n"
    txt_file.write_text(original_txt, encoding="utf-8")

    plugin_txt = _create_mock_plugin(
        "text_lines", mapping={"line_template": "{uuid} - {nonexistent}"}
    )
    writer_txt = TxtLinesManifestWriter()
    entry = ManifestEntry(mod_uid="mod_1", name="Bad Mod", uuid="123", enabled=True)

    with pytest.raises(ManifestSerializationError):
        writer_txt.write([entry], txt_file, plugin_txt)

    assert txt_file.read_text(encoding="utf-8") == original_txt
    assert not (tmp_path / "mod_order.txt.dmm.bak").exists()

    # 2. LSX writer preserves existing output on failure
    lsx_file = tmp_path / "modsettings.lsx"
    original_lsx = "<save><version/></save>\n"
    lsx_file.write_text(original_lsx, encoding="utf-8")

    plugin_lsx = _create_mock_plugin("lsx_manifest")
    writer_lsx = LsxManifestWriter()
    bad_lsx_entry = ManifestEntry(mod_uid="mod_2", name="Bad LSX", uuid="", enabled=True)

    with pytest.raises(ManifestSerializationError):
        writer_lsx.write([bad_lsx_entry], lsx_file, plugin_lsx)

    assert lsx_file.read_text(encoding="utf-8") == original_lsx
    assert not (tmp_path / "modsettings.lsx.dmm.bak").exists()


def test_manifest_sync_service_import_matches_all_canonical_identifiers(tmp_path: Path) -> None:
    """import_from_manifest matches entries via mod_uid and metadata identifier keys."""
    manifest_file = tmp_path / "loadorder.txt"
    disk_order = [
        "uid-entry-1",
        "META-UUID-2",
        "MetaFolder3",
        "meta-id-4",
        "meta-mod-id-5",
        "meta_folder_name_6",
        "MetaDisplayName7",
    ]
    manifest_file.write_text("\n".join(disk_order) + "\n", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deployment_root=tmp_path,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file=str(manifest_file),
            step_size=10,
        ),
    )

    entries = [
        ManifestEntry(mod_uid="mod-7", name="Title 7", metadata={"Name": "MetaDisplayName7"}),
        ManifestEntry(
            mod_uid="mod-6", name="Title 6", metadata={"folder_name": "meta_folder_name_6"}
        ),
        ManifestEntry(mod_uid="mod-5", name="Title 5", metadata={"mod_id": "meta-mod-id-5"}),
        ManifestEntry(mod_uid="mod-4", name="Title 4", metadata={"id": "meta-id-4"}),
        ManifestEntry(mod_uid="mod-3", name="Title 3", metadata={"Folder": "MetaFolder3"}),
        ManifestEntry(mod_uid="mod-2", name="Title 2", metadata={"UUID": "meta-uuid-2"}),
        ManifestEntry(mod_uid="uid-entry-1", name="Title 1", metadata={}),
    ]

    mock_db = MagicMock()
    mock_dos = MagicMock()
    mock_dos.get_active_profile_id.return_value = "default"

    service = ManifestSyncService(db=mock_db, deploy_order_service=mock_dos)
    service.build_manifest_entries = MagicMock(return_value=entries)  # type: ignore[method-assign]

    assert service.import_from_manifest(plugin) is True

    mock_db.deploy_order.set_batch_mod_orders.assert_called_once()
    _domain, _prof, new_orders = mock_db.deploy_order.set_batch_mod_orders.call_args[0]
    assert [row[0] for row in new_orders] == [
        "uid-entry-1",
        "mod-2",
        "mod-3",
        "mod-4",
        "mod-5",
        "mod-6",
        "mod-7",
    ]
