"""Integration tests for manifest serialization validation and module identities.

Verifies:
- One template context with explicit key precedence without duplicate keyword errors.
- Removal of silent fallback to another identifier type.
- Rejection of invalid required placeholders and enabled LSX entries without required identity.
- Explicit surfacing of unresolved packed metadata and metadata-discovery failures.
- Preservation of existing manifest output on errors.
- Retention of all active modules in successful output.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.metadata_limits import MetadataLimitError
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services.manifest import (
    LsxManifestWriter,
    ManifestEntry,
    ManifestSerializationError,
    ManifestSyncService,
    TxtLinesManifestWriter,
    XmlListManifestWriter,
    extract_all_mod_manifest_metadata,
    extract_mod_manifest_metadata,
)
from dunamodmanager.core.services.manifest import metadata as manifest_metadata
from dunamodmanager.core.services.manifest.lsx_writer import GUSTAV_X_UUID


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("info.json", b'{"Folder":"Example"}'),
        ("meta.lsx", b'<save><attribute id="Folder" value="Example"/></save>'),
        ("About/About.xml", b"<ModMetaData><packageId>Example</packageId></ModMetaData>"),
        ("SubModule.xml", b'<Module><Id value="Example"/></Module>'),
    ],
)
def test_staged_manifest_document_budget(tmp_path, monkeypatch, name, content):
    metadata_path = tmp_path / name
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_bytes(content)
    assert extract_mod_manifest_metadata(tmp_path)["folder"] == "Example"
    monkeypatch.setattr(manifest_metadata, "MAX_MANIFEST_DOCUMENT_BYTES", len(content) - 1)
    with pytest.raises(MetadataLimitError, match="size limit"):
        extract_mod_manifest_metadata(tmp_path)
    assert metadata_path.read_bytes() == content


@pytest.mark.parametrize(
    ("limit", "value", "error"),
    [
        ("MAX_MANIFEST_TOTAL_BYTES", 25, "size limit"),
        ("MAX_MANIFEST_RECORDS", 1, "record count limit"),
        ("MAX_MANIFEST_DOCUMENTS", 1, "document count limit"),
        ("MAX_MANIFEST_TOTAL_JSON_TOKENS", 6, "structure limit"),
    ],
)
def test_manifest_sync_budget_is_shared_and_keeps_the_committed_file(
    tmp_path, monkeypatch, limit, value, error
):
    game = tmp_path / "game"
    game.mkdir()
    plugin = _create_test_plugin(game, "text_lines", "mod_order.txt")
    deploy_order = MagicMock()
    staging = {}
    for uid, name in [
        ("11111111-1111-4111-8111-111111111111", "Old"),
        ("22222222-2222-4222-8222-222222222222", "New"),
    ]:
        directory = tmp_path / name
        directory.mkdir()
        (directory / "info.json").write_text(f'{{"Folder":"{name}"}}')
        staging[uid] = directory
    deploy_order.get_enabled_staging_dirs.side_effect = lambda _domain, uid, *a, **kw: [
        staging[uid]
    ]
    first, second = [{"mod_uid": uid, "enabled": True} for uid in staging]
    deploy_order.get_ordered_mods.return_value = [first]
    service = ManifestSyncService(db=MagicMock(), deploy_order_service=deploy_order)
    assert service.sync_manifest(plugin, profile_id="fixture") is True
    target = game / "mod_order.txt"
    assert target.read_bytes() == b"Old\n"

    deploy_order.get_ordered_mods.return_value = [first, second]
    monkeypatch.setattr(manifest_metadata, limit, value)
    assert service.sync_manifest(plugin, profile_id="fixture") is False
    assert isinstance(service.last_error, MetadataLimitError)
    assert error in str(service.last_error)
    assert target.read_bytes() == b"Old\n"


def _create_test_plugin(
    target_dir: Path,
    strategy: str,
    output_filename: str = "loadorder.txt",
    mapping: dict | None = None,
) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deployment_root=target_dir,
        staging_root=target_dir / "staging",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy=strategy,
            output_file=str(target_dir / output_filename),
            backup_retention=3,
            entry_mapping=mapping or {},
        ),
    )


def test_manifest_template_context_and_formatting(tmp_path: Path) -> None:
    """Metadata-rich entry serializes exact line_template without duplicate kwargs."""
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    mod_dir = staging_root / "mod_alpha"
    mod_dir.mkdir()

    # Normal extracted metadata containing name, uuid, version, and folder_name
    (mod_dir / "info.json").write_text(
        """{
            "mods": [{
                "Name": "Alpha Module",
                "Folder": "AlphaFolder",
                "UUID": "11111111-aaaa-bbbb-cccc-111111111111",
                "Version64": "36028797018963968",
                "Author": "AlphaAuthor"
            }]
        }""",
        encoding="utf-8",
    )

    modules_meta = extract_all_mod_manifest_metadata(mod_dir)
    assert len(modules_meta) == 1
    meta = modules_meta[0]

    entry = ManifestEntry(
        mod_uid="uid_alpha",
        name=meta["name"],
        folder_name=meta["folder_name"],
        uuid=meta["uuid"],
        version=meta["version"],
        enabled=True,
        metadata=meta,
    )

    # 1. Configured template {uuid} must emit test UUID, NOT folder_name
    plugin_uuid = _create_test_plugin(tmp_path, "text_lines", mapping={"line_template": "{uuid}"})
    writer = TxtLinesManifestWriter()
    content_uuid = writer.generate_content([entry], plugin_uuid)
    assert content_uuid == "11111111-aaaa-bbbb-cccc-111111111111\n"

    # 2. Configured template with multiple fields including custom metadata
    plugin_rich = _create_test_plugin(
        tmp_path,
        "text_lines",
        mapping={"line_template": "{uuid} = {folder_name} (v{version}) by {Author}"},
    )
    content_rich = writer.generate_content([entry], plugin_rich)
    expected_rich = (
        "11111111-aaaa-bbbb-cccc-111111111111 = AlphaFolder (v36028797018963968) by AlphaAuthor\n"
    )
    assert content_rich == expected_rich


def test_manifest_key_precedence_canonical_over_metadata(tmp_path: Path) -> None:
    """Verifies documented key precedence: populated canonical attributes override metadata."""
    entry = ManifestEntry(
        mod_uid="canonical_mod_uid",
        name="CanonicalName",
        package_id="canonical.pkg",
        folder_name="CanonicalFolder",
        uuid="canonical-uuid-9999",
        version="9.9.9",
        order_index=42,
        enabled=True,
        metadata={
            "name": "MetaName",
            "package_id": "meta.pkg",
            "folder_name": "MetaFolder",
            "uuid": "meta-uuid-0000",
            "version": "0.0.1",
            "order_index": 1,
            "CustomField": "CustomValue",
        },
    )

    plugin = _create_test_plugin(
        tmp_path,
        "text_lines",
        mapping={
            "line_template": (
                "{name}|{package_id}|{folder_name}|{uuid}|{version}|{order_index}|{CustomField}"
            )
        },
    )
    writer = TxtLinesManifestWriter()
    content = writer.generate_content([entry], plugin)
    expected = (
        "CanonicalName|canonical.pkg|CanonicalFolder|canonical-uuid-9999|9.9.9|42|CustomValue\n"
    )
    assert content == expected


def test_manifest_reject_invalid_template_placeholders_and_preserve_file(tmp_path: Path) -> None:
    """Verifies unknown/bad placeholders raise ManifestSerializationError and preserve file."""
    manifest_file = tmp_path / "loadorder.txt"
    original_text = "# Preserved manifest\nmod_original\n"
    manifest_file.write_text(original_text, encoding="utf-8")

    plugin = _create_test_plugin(
        tmp_path,
        "text_lines",
        output_filename="loadorder.txt",
        mapping={"line_template": "{uuid} - {nonexistent_placeholder}"},
    )

    entry = ManifestEntry(
        mod_uid="uid_1",
        name="Mod1",
        uuid="uuid-1",
        enabled=True,
    )

    writer = TxtLinesManifestWriter()
    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.write([entry], manifest_file, plugin)

    assert "unknown placeholder 'nonexistent_placeholder'" in str(exc_info.value)
    # Existing manifest on disk must remain strictly unchanged
    assert manifest_file.read_text(encoding="utf-8") == original_text


def test_manifest_reject_missing_identity_without_silent_fallback(tmp_path: Path) -> None:
    """Verifies missing identity fields raise ManifestSerializationError, not falling back."""
    # 1. Text lines with id_field="uuid"
    plugin_txt = _create_test_plugin(tmp_path, "text_lines", mapping={"id_field": "uuid"})
    entry_no_uuid = ManifestEntry(
        mod_uid="uid_1",
        name="Mod1",
        folder_name="Mod1Folder",
        package_id="pkg.mod1",
        uuid="",  # missing UUID
        enabled=True,
    )
    writer_txt = TxtLinesManifestWriter()
    with pytest.raises(ManifestSerializationError) as exc_txt:
        writer_txt.generate_content([entry_no_uuid], plugin_txt)
    assert "missing required identity field 'uuid'" in str(exc_txt.value)

    # 2. XML list with id_field="package_id"
    plugin_xml = _create_test_plugin(tmp_path, "xml_manifest", mapping={"id_field": "package_id"})
    entry_no_pkg = ManifestEntry(
        mod_uid="uid_2",
        name="Mod2",
        folder_name="Mod2Folder",
        package_id="",  # missing package_id
        enabled=True,
    )
    writer_xml = XmlListManifestWriter()
    with pytest.raises(ManifestSerializationError) as exc_xml:
        writer_xml.generate_content([entry_no_pkg], plugin_xml)
    assert "missing required identity field 'package_id'" in str(exc_xml.value)


def test_manifest_lsx_rejects_missing_uuid_and_preserves_file(tmp_path: Path) -> None:
    """Verifies LSX serializer rejects enabled entries with empty UUID rather than dropping them."""
    manifest_file = tmp_path / "modsettings.lsx"
    original_lsx = "<save><version/><region id='ModuleSettings'/></save>\n"
    manifest_file.write_text(original_lsx, encoding="utf-8")

    plugin = _create_test_plugin(tmp_path, "lsx_manifest", output_filename="modsettings.lsx")
    writer = LsxManifestWriter()

    # Enabled mod lacking UUID
    bad_entry = ManifestEntry(
        mod_uid="uid_no_uuid",
        name="Mod Without UUID",
        folder_name="ModWithoutUUID",
        uuid="",
        enabled=True,
    )

    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.write([bad_entry], manifest_file, plugin)

    assert "missing required UUID identity" in str(exc_info.value)
    assert "Mod Without UUID" in str(exc_info.value)
    # Target file preserved
    assert manifest_file.read_text(encoding="utf-8") == original_lsx


def test_manifest_unresolved_packed_metadata_reported_explicitly(tmp_path: Path) -> None:
    """Verifies boundary: packed metadata that cannot yet be resolved is reported explicitly."""
    staging_dir = tmp_path / "staging_packed"
    staging_dir.mkdir()
    (staging_dir / "ComplexMod.pak").write_text("binary pak data", encoding="utf-8")

    # Extract metadata for mod with only *.pak file
    meta = extract_mod_manifest_metadata(staging_dir)
    assert meta["unresolved_packed_metadata"] is True
    assert meta["unresolved_packed_file"] == "ComplexMod.pak"

    entry = ManifestEntry(
        mod_uid="uid_packed",
        name=meta["name"],
        folder_name=meta["folder_name"],
        uuid=meta["uuid"],  # empty
        enabled=True,
        metadata=meta,
    )

    plugin = _create_test_plugin(tmp_path, "lsx_manifest")
    writer = LsxManifestWriter()

    with pytest.raises(ManifestSerializationError) as exc_info:
        writer.generate_content([entry], plugin)

    err_str = str(exc_info.value)
    assert "ComplexMod.pak" in err_str
    assert "unresolved metadata" in err_str


def test_manifest_metadata_discovery_failures_surfaced(tmp_path: Path) -> None:
    """Verifies corrupted metadata files are captured during extraction and surfaced."""
    # 1. Corrupt info.json
    staged_corrupt_json = tmp_path / "staged_json"
    staged_corrupt_json.mkdir()
    (staged_corrupt_json / "info.json").write_text("INVALID JSON { unclosed", encoding="utf-8")

    meta_json = extract_mod_manifest_metadata(staged_corrupt_json)
    assert "metadata_error" in meta_json
    assert "Failed reading info.json" in meta_json["metadata_error"]

    entry_json = ManifestEntry(
        mod_uid="uid_json",
        name="Corrupt JSON Mod",
        enabled=True,
        metadata=meta_json,
    )
    plugin_txt = _create_test_plugin(tmp_path, "text_lines")
    with pytest.raises(ManifestSerializationError) as exc_json:
        TxtLinesManifestWriter().generate_content([entry_json], plugin_txt)
    assert "Failed reading info.json" in str(exc_json.value)

    # 2. Corrupt About.xml
    staged_corrupt_xml = tmp_path / "staged_xml" / "About"
    staged_corrupt_xml.mkdir(parents=True)
    (staged_corrupt_xml / "About.xml").write_text("<ModMetaData><unclosed", encoding="utf-8")

    meta_xml = extract_mod_manifest_metadata(staged_corrupt_xml.parent)
    assert "metadata_error" in meta_xml
    assert "Failed parsing About.xml" in meta_xml["metadata_error"]

    entry_xml = ManifestEntry(
        mod_uid="uid_xml",
        name="Corrupt XML Mod",
        enabled=True,
        metadata=meta_xml,
    )
    plugin_xml = _create_test_plugin(tmp_path, "xml_manifest")
    with pytest.raises(ManifestSerializationError) as exc_xml:
        XmlListManifestWriter().generate_content([entry_xml], plugin_xml)
    assert "Failed parsing About.xml" in str(exc_xml.value)


def test_manifest_successful_output_retains_every_active_module(tmp_path: Path) -> None:
    """Verifies that successful serialization retains every supported active module."""
    writer_lsx = LsxManifestWriter()
    plugin_lsx = _create_test_plugin(tmp_path, "lsx_manifest")

    entries = [
        ManifestEntry(
            mod_uid="uid_1",
            name="Spell Expansion",
            folder_name="SpellExpansion",
            uuid="11111111-1111-1111-1111-111111111111",
            version="144115188075855872",
            enabled=True,
        ),
        ManifestEntry(
            mod_uid="uid_2",
            name="Class Overhaul",
            folder_name="ClassOverhaul",
            uuid="22222222-2222-2222-2222-222222222222",
            version="72057594037927936",
            enabled=True,
        ),
        ManifestEntry(
            mod_uid="uid_3",
            name="Disabled Mod",
            folder_name="DisabledMod",
            uuid="33333333-3333-3333-3333-333333333333",
            enabled=False,
        ),
    ]

    content = writer_lsx.generate_content(entries, plugin_lsx)
    parsed = writer_lsx.parse_content(content)

    assert parsed[0] == GUSTAV_X_UUID
    # Both active modules retained
    assert "11111111-1111-1111-1111-111111111111" in parsed
    assert "22222222-2222-2222-2222-222222222222" in parsed
    # Disabled mod omitted
    assert "33333333-3333-3333-3333-333333333333" not in parsed


def test_manifest_sync_manifest_raises_on_error_and_preserves_state(tmp_path: Path) -> None:
    """Verifies sync_manifest(..., raise_on_error=True) reaches callers and preserves state."""
    target_dir = tmp_path / "game_dir"
    target_dir.mkdir()
    manifest_file = target_dir / "loadorder.txt"
    manifest_file.write_text("ExistingMod\n", encoding="utf-8")

    plugin = _create_test_plugin(
        target_dir,
        "text_lines",
        output_filename="loadorder.txt",
        mapping={"line_template": "{uuid}"},
    )

    mock_db = MagicMock()
    mock_dos = MagicMock()
    # Mod has valid UUID for DMM internal ID, but no game manifest UUID
    mock_dos.get_ordered_mods.return_value = [
        {
            "mod_uid": "11111111-1111-1111-1111-111111111111",
            "name": "Mod 1",
            "enabled": True,
            "order_index": 100,
        }
    ]

    svc = ManifestSyncService(db=mock_db, deploy_order_service=mock_dos)

    # With raise_on_error=True, raises ManifestSerializationError
    with pytest.raises(ManifestSerializationError):
        svc.sync_manifest(plugin, raise_on_error=True)

    # File on disk preserved
    assert manifest_file.read_text(encoding="utf-8") == "ExistingMod\n"

    # Default call returns False and records last_error
    ok = svc.sync_manifest(plugin)
    assert ok is False
    assert isinstance(svc.last_error, ManifestSerializationError)
