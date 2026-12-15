"""Exercise packed Larian modules through the normal deployment lifecycle."""

import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from struct import pack
from zipfile import ZipFile

import pytest
from lz4 import block

from dunamodmanager.core.config import config
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.manifest.base import ManifestSerializationError
from dunamodmanager.core.services.manifest.larian_pak import zstd
from dunamodmanager.core.services.manifest.lsx_writer import GUSTAV_X_FOLDER, GUSTAV_X_UUID
from dunamodmanager.core.services.manifest.sync_service import ManifestSyncService
from dunamodmanager.core.staging import get_mod_staging_dir


def _module(number: int) -> dict[str, str]:
    return {
        "UUID": f"11111111-2222-3333-4444-{number:012d}",
        "Folder": f"FixtureModule{number}",
        "Name": f"Fixture & Module {number}",
        "Version64": str(36028797018963968 + number),
        "MD5": f"{number:032d}",
        "PublishHandle": str(number),
    }


def _metadata_xml(module: dict[str, str]) -> bytes:
    root = ET.Element("save")
    region = ET.SubElement(root, "region", id="Config")
    children = ET.SubElement(ET.SubElement(region, "node", id="root"), "children")
    info = ET.SubElement(children, "node", id="ModuleInfo")
    for key, value in module.items():
        ET.SubElement(info, "attribute", id=key, value=value)
    dependency = ET.SubElement(
        ET.SubElement(ET.SubElement(children, "node", id="Dependencies"), "children"),
        "node",
        id="ModuleShortDesc",
    )
    for key, value in _module(99).items():
        ET.SubElement(dependency, "attribute", id=key, value=value)
    return ET.tostring(root)


def _package(
    modules: list[dict[str, str]], *, method: int = 2, version: int = 18, invalid_xml: bool = False
) -> bytes:
    header_size = 38 if version == 15 else 40
    data = bytearray()
    entries = bytearray()

    def raw_lz4(value):
        return block.compress(value, store_size=False)

    compress = {0: bytes, 1: zlib.compress, 2: raw_lz4, 3: zstd.compress}[method]
    files = [(r"MODS\unused\other.lsx", b"Unrelated file")]
    files.extend(
        (rf"MODS\{module['Folder']}\META.LSX", b"<save" if invalid_xml else _metadata_xml(module))
        for module in modules
    )
    for name, content in files:
        encoded = compress(content)
        offset = header_size + len(data)
        size = len(content) if method else 0
        flags = 0x20 | method
        if version == 18:
            entries.extend(
                pack("<256sIHBBII", name.encode(), offset, 0, 0, flags, len(encoded), size)
            )
        else:
            entries.extend(
                pack("<256sQQQIIII", name.encode(), offset, len(encoded), size, 0, flags, 0, 0)
            )
        data.extend(encoded)
    toc = raw_lz4(entries)
    header = pack(
        "<4sIQIBB16s", b"LSPK", version, header_size + len(data), len(toc) + 8, 2, 0, bytes(16)
    )
    if version != 15:
        header += pack("<H", 1)
    return header + data + pack("<II", len(files), len(toc)) + toc


@pytest.fixture
def installation(tmp_path, monkeypatch, isolated_db):
    game = tmp_path / "game"
    game.mkdir()
    downloads = tmp_path / "downloads"
    mods = tmp_path / "data/Mods"
    target = tmp_path / "data/PlayerProfiles/Public/modsettings.lsx"
    plugin = BaseGamePlugin.from_dict(
        {
            "game_id": "Test Game",
            "domain_name": "test_game",
            "deployment_root": str(game),
            "target_roots": {"user_mods": {"path": str(mods)}},
            "deployment_rules": [
                {"pattern": "*.pak", "strategy": "hardlink", "target_root": "user_mods"}
            ],
            "deploy_order": {
                "enabled": True,
                "strategy": "lsx_manifest",
                "output_file": str(target),
                "target_patterns": ["*.pak"],
            },
        }
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: downloads)
    domain = plugin.domain_name
    isolated_db.profiles.ensure_default_profile(domain)
    with ModManager(db=isolated_db) as manager:
        yield manager, plugin, downloads, mods, target


def _import_and_stage(installation, tmp_path: Path, number: int, pak: bytes):
    manager, plugin, downloads, _, _ = installation
    domain = plugin.domain_name
    title = f"Fixture Package {number}"
    package_name = f"abbreviated-{number}.PAK"
    source = tmp_path / f"fixture-{number}.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr(package_name, pak)
    uid = manager.db.identities.get_or_create(
        ProviderModReference(domain, ModSourceType.NEXUS, str(number))
    ).mod_uid
    manager.db.save_mod_metadata(domain, uid, {"name": title})
    archive_path = manager.offsite_service.import_archive(source, downloads, domain, uid)
    manager.stage_mod(domain, uid, title, archive_path.name)
    staged = get_mod_staging_dir(domain, uid, title, file_name=archive_path.name)
    assert (staged / package_name).read_bytes() == pak
    return uid, title, archive_path.name, package_name, staged


def _module_descriptions(target: Path) -> list[dict[str, str]]:
    return [
        {attr.attrib["id"]: attr.attrib["value"] for attr in node.findall("attribute")}
        for node in ET.parse(target).findall(
            ".//node[@id='Mods']/children/node[@id='ModuleShortDesc']"
        )
    ]


@pytest.mark.parametrize("existing_profile", [False, True])
def test_packed_modules_follow_enable_reorder_and_disable(installation, tmp_path, existing_profile):
    manager, plugin, _, mods, target = installation
    domain = plugin.domain_name
    if existing_profile:
        target.parent.mkdir(parents=True)
        target.write_text(
            f"""<save>
            <version major="4" minor="8" revision="0" build="987"/>
            <region id="ModuleSettings"><node id="root"><children><node id="Mods"><children>
                <node id="ModuleShortDesc">
                    <attribute id="Folder" value="{GUSTAV_X_FOLDER}" type="LSString"/>
                    <attribute id="UUID" value="{GUSTAV_X_UUID}" type="guid"/>
                    <attribute id="Version64" value="42" type="int64"/>
                    <attribute id="MD5" value="campaign-md5" type="LSString"/>
                </node>
            </children></node></children></node></region></save>""",
            encoding="utf-8",
        )
    groups = [[_module(1), _module(2)], [_module(3)], [_module(4)], [_module(5)]]
    sources = [
        _package(group, version=version, method=method)
        for group, version, method in zip(groups, [18, 18, 15, 16], [2, 0, 1, 3], strict=True)
    ]
    packages = []
    for number, pak in enumerate(sources, 1):
        uid, title, archive, package_name, staged = _import_and_stage(
            installation, tmp_path, number, pak
        )
        packages.append((uid, title, archive, package_name))
        manager.enable_mod(domain, uid, title, archive)
        assert (mods / package_name).samefile(staged / package_name)
        assert manager.db.get_local_file_status(domain, archive) == ModStatus.ENABLED

    sync = ManifestSyncService(manager.db, manager.deploy_order_service)
    uids = [package[0] for package in packages]
    manager.reorder_mods(domain, uids)
    modules = [module for group in groups for module in group]
    assert sync.read_manifest_order(plugin) == [GUSTAV_X_UUID, *(m["UUID"] for m in modules)]
    assert _module_descriptions(target)[1:] == modules

    manager.reorder_mods(domain, list(reversed(uids)))
    reversed_modules = [module for group in reversed(groups) for module in group]
    assert _module_descriptions(target)[1:] == reversed_modules
    first_uid, first_title, first_archive, first_pak = packages[0]
    manager.disable_mod(domain, first_uid, first_title, first_archive)
    assert manager.db.get_local_file_status(domain, first_archive) == ModStatus.DISABLED
    assert not (mods / first_pak).exists()
    assert _module_descriptions(target)[1:] == reversed_modules[:-2]
    assert sync.read_manifest_order(plugin) == [
        GUSTAV_X_UUID,
        *(m["UUID"] for m in reversed_modules[:-2]),
    ]
    root = ET.parse(target)
    assert root.find(".//node[@id='ModOrder']") is None
    assert all(
        attribute.get("type") == "guid"
        for attribute in root.findall(".//node[@id='ModuleShortDesc']/attribute[@id='UUID']")
    )
    if existing_profile:
        assert root.find("version").get("build") == "987"
        campaign = _module_descriptions(target)[0]
        assert campaign["Version64"] == "42"
        assert campaign["MD5"] == "campaign-md5"


@pytest.mark.parametrize(
    ("corruption", "error"),
    [
        ("version", "Unsupported LSPK version"),
        ("truncated", "Truncated LSPK file list"),
        ("count", "LSPK file list exceeds size limit"),
        ("xml", "META.LSX"),
        ("missing_uuid", "missing or invalid UUID"),
    ],
)
def test_enable_invalid_pak_preserves_existing_deployment(
    installation, tmp_path, corruption, error
):
    manager, plugin, _, mods, target = installation
    domain = plugin.domain_name
    uid, title, archive, package_name, staged = _import_and_stage(
        installation, tmp_path, 1, _package([_module(1)])
    )
    manager.enable_mod(domain, uid, title, archive)

    module = _module(2)
    if corruption == "missing_uuid":
        del module["UUID"]
    invalid = _package([module], invalid_xml=corruption == "xml")
    if corruption == "version":
        invalid = invalid[:4] + pack("<I", 99) + invalid[8:]
    elif corruption == "truncated":
        invalid = invalid[:-1]
    elif corruption == "count":
        toc = int.from_bytes(invalid[8:16], "little")
        invalid = invalid[:toc] + pack("<I", 1_000_000) + invalid[toc + 4 :]
    bad_uid, bad_title, bad_archive, bad_pak, _ = _import_and_stage(
        installation, tmp_path, 2, invalid
    )
    committed = target.read_bytes()
    order = manager.db.deploy_order.snapshot_profile_orders(domain, "default")
    previous_status = manager.db.get_local_file_status(domain, bad_archive)
    with pytest.raises(ManifestSerializationError, match=error) as exc:
        manager.enable_mod(domain, bad_uid, bad_title, bad_archive)

    assert bad_pak in str(exc.value)
    assert target.read_bytes() == committed
    assert manager.db.deploy_order.snapshot_profile_orders(domain, "default") == order
    assert manager.db.get_local_file_status(domain, archive) == ModStatus.ENABLED
    assert manager.db.get_local_file_status(domain, bad_archive) == previous_status
    assert not (mods / bad_pak).exists()
    assert (mods / package_name).samefile(staged / package_name)
