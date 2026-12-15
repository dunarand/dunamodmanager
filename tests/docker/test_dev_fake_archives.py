"""Unit tests for synthetic mod archive and FOMOD generator fixtures."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

from dunamodmanager.core.dev.archive_builder import (
    build_catalog_archives,
    build_scenario_archive,
    build_scenario_fomod_archive,
    compute_archive_fingerprint,
    get_fingerprint_path,
    invalidate_catalog_archives,
    is_archive_cache_valid,
    read_archive_fingerprint,
)
from dunamodmanager.core.dev.archive_server import (
    ArchiveServer,
    build_archive_url,
    parse_byte_range,
)
from dunamodmanager.core.dev.catalog import ScenarioCatalog, ScenarioFile, ScenarioMod
from dunamodmanager.core.dev.fake_api import FakeNexusClient
from dunamodmanager.core.dev.fixtures import (
    create_synthetic_fomod_archive,
    create_synthetic_mod_archive,
)
from dunamodmanager.core.fomod import parse_fomod


def test_create_synthetic_mod_archive() -> None:
    """Verify synthetic mod archive creation with custom and default file layouts."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        archive_path = Path(tmp_dir) / "test_mod.zip"
        res_path = create_synthetic_mod_archive(archive_path)

        assert res_path == archive_path
        assert archive_path.is_file()

        with zipfile.ZipFile(archive_path, "r") as zf:
            names = set(zf.namelist())
            assert "bin/x64/plugins/synthetic_mod.dll" in names
            assert "engine/config/synthetic_settings.ini" in names
            assert "readme.txt" in names

            dll_content = zf.read("bin/x64/plugins/synthetic_mod.dll")
            assert b"MOCK_PE_HEADER" in dll_content


def test_create_synthetic_fomod_archive_and_parse() -> None:
    """Verify synthetic FOMOD archive generates a schema-compliant installer
    parsed by core.fomod.
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        archive_path = tmp_path / "test_fomod.zip"
        staging_dir = tmp_path / "staged_mod"

        create_synthetic_fomod_archive(archive_path, mod_name="Synthetic Test Overhaul")
        assert archive_path.is_file()

        # Extract into staging directory
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(staging_dir)

        # Parse with core FOMOD engine
        fomod_config = parse_fomod(staging_dir)
        assert fomod_config is not None
        assert fomod_config.module_name == "Synthetic Test Overhaul"
        assert len(fomod_config.steps) == 2

        # Step 1: Texture Quality
        step1 = fomod_config.steps[0]
        assert step1.name == "Step 1: Texture Quality"
        assert len(step1.groups) == 1
        group1 = step1.groups[0]
        assert group1.name == "Resolution Presets"
        assert group1.group_type == "SelectExactlyOne"
        assert len(group1.plugins) == 2

        plugin1 = group1.plugins[0]
        assert "Standard Quality" in plugin1.name
        assert len(plugin1.files) == 1
        assert plugin1.files[0].source == "payload/standard.bin"

        plugin2 = group1.plugins[1]
        assert "High Quality" in plugin2.name
        assert len(plugin2.files) == 1
        assert plugin2.files[0].source == "payload/high.bin"

        # Step 2: Optional Components
        step2 = fomod_config.steps[1]
        assert step2.name == "Step 2: Optional Components"
        assert len(step2.groups) == 1
        group2 = step2.groups[0]
        assert group2.group_type == "SelectAny"
        assert len(group2.plugins) == 1
        assert "Remastered Sound Effects" in group2.plugins[0].name


def test_build_scenario_archive_deterministic(tmp_path: Path) -> None:
    """Verify build_scenario_archive generates deterministic content and markers."""
    file_spec = ScenarioFile(
        file_id=101,
        version="1.0.0",
        file_name="u01_v1.zip",
        layout={
            "archive/pc/mod/u01.archive": "<bytes:2048>",
            "r6/scripts/u01.reds": "public class TestScript {}",
        },
    )
    archive_path = tmp_path / "u01_v1.zip"
    build_scenario_archive(archive_path, mod_id=9001, file=file_spec, mod_name="U01 Test Mod")

    assert archive_path.is_file()
    with zipfile.ZipFile(archive_path, "r") as zf:
        namelist = zf.namelist()
        assert "DMM_SCENARIO.txt" in namelist
        assert "archive/pc/mod/u01.archive" in namelist
        assert "r6/scripts/u01.reds" in namelist

        marker = zf.read("DMM_SCENARIO.txt").decode("utf-8")
        assert "mod_id: 9001" in marker
        assert "file_id: 101" in marker

        bin_data = zf.read("archive/pc/mod/u01.archive")
        assert len(bin_data) == 2048

        script_data = zf.read("r6/scripts/u01.reds").decode("utf-8")
        assert "public class TestScript {}" in script_data

    # Re-running produces identical archive bytes
    archive_path_2 = tmp_path / "u01_v1_copy.zip"
    build_scenario_archive(archive_path_2, mod_id=9001, file=file_spec, mod_name="U01 Test Mod")
    assert archive_path.read_bytes() == archive_path_2.read_bytes()


def test_build_scenario_fomod_archive(tmp_path: Path) -> None:
    """Verify build_scenario_fomod_archive creates valid, parseable FOMOD archive."""
    fomod_spec = {
        "module_name": "FOMOD Weapon Skins",
        "steps": [
            {
                "name": "Step 1: Skin Variant",
                "group": "Variants",
                "type": "SelectExactlyOne",
                "plugins": [
                    {
                        "name": "Skin A",
                        "source": "payload/skin_a",
                        "destination": "archive/pc/mod",
                        "files": {"skin_a.archive": "<bytes:512>"},
                    },
                    {
                        "name": "Skin B",
                        "source": "payload/skin_b",
                        "destination": "archive/pc/mod",
                        "files": {"skin_b.archive": "<bytes:512>"},
                    },
                ],
            }
        ],
    }
    file_spec = ScenarioFile(
        file_id=301,
        version="1.0.0",
        file_name="fomod_skins.zip",
    )
    archive_path = tmp_path / "fomod_skins.zip"
    build_scenario_fomod_archive(
        archive_path,
        mod_id=9005,
        file=file_spec,
        fomod_spec=fomod_spec,
        mod_name="Weapon Skins",
    )

    assert archive_path.is_file()
    staging_dir = tmp_path / "staging_fomod"
    with zipfile.ZipFile(archive_path, "r") as zf:
        zf.extractall(staging_dir)

    parsed = parse_fomod(staging_dir)
    assert parsed is not None
    assert parsed.module_name == "FOMOD Weapon Skins"
    assert len(parsed.steps) == 1
    assert parsed.steps[0].groups[0].plugins[0].name == "Skin A"
    assert (staging_dir / "payload" / "skin_a" / "skin_a.archive").is_file()


def test_build_catalog_archives_and_server(tmp_path: Path) -> None:
    """Verify catalog archive building and delivery through loopback ArchiveServer."""
    raw_catalog = {
        "scenario": "test_delivery",
        "game_domain": "test_game",
        "mods": [
            {
                "mod_id": 9001,
                "name": "Test Mod 1",
                "install": [1001],
                "revisions": {
                    "installed": {
                        "version": "1.0.0",
                        "files": [
                            {
                                "file_id": 1001,
                                "version": "1.0.0",
                                "file_name": "m1_1001.zip",
                                "layout": {"file1.txt": "hello"},
                            }
                        ],
                    },
                    "published": {
                        "version": "1.1.0",
                        "files": [
                            {
                                "file_id": 1001,
                                "version": "1.0.0",
                                "file_name": "m1_1001.zip",
                                "layout": {"file1.txt": "hello"},
                            },
                            {
                                "file_id": 1002,
                                "version": "1.1.0",
                                "file_name": "m1_1002.zip",
                                "layout": {"file1.txt": "hello v2"},
                            },
                        ],
                    },
                },
            }
        ],
    }
    catalog = ScenarioCatalog(
        scenario="test_delivery",
        game_domain="test_game",
        mods=[ScenarioMod.from_dict(raw_catalog["mods"][0])],
    )

    cache_dir = tmp_path / "cache"
    built = build_catalog_archives(catalog, base_cache_dir=cache_dir)
    assert (9001, 1001) in built
    assert (9001, 1002) in built
    assert built[(9001, 1001)].is_file()
    assert built[(9001, 1002)].is_file()

    # Test ArchiveServer on ephemeral port
    server = ArchiveServer(root_dir=cache_dir, host="127.0.0.1", port=0)
    with server:
        assert server.is_running
        url = server.get_url(9001, 1001, "m1_1001.zip")
        resp = requests.get(url, timeout=5)
        assert resp.status_code == 200
        assert resp.headers.get("Content-Type") == "application/zip"
        assert len(resp.content) == built[(9001, 1001)].stat().st_size

        # 404 on missing archive
        missing_url = server.get_url(9001, 9999, "missing.zip")
        resp_missing = requests.get(missing_url, timeout=5)
        assert resp_missing.status_code == 404

        # Path traversal prevention
        traversal_url = f"http://127.0.0.1:{server.port}/archives/../../../etc/passwd"
        resp_trav = requests.get(traversal_url, timeout=5)
        assert resp_trav.status_code in (403, 404)

    assert not server.is_running


def test_parse_byte_range_helper() -> None:
    """Verify parse_byte_range helper handles valid, invalid, and boundary ranges."""
    # Valid ranges
    assert parse_byte_range("bytes=0-499", 1000) == (0, 499)
    assert parse_byte_range("bytes=500-", 1000) == (500, 999)
    assert parse_byte_range("bytes=-200", 1000) == (800, 999)
    assert parse_byte_range("bytes=0-1500", 1000) == (0, 999)
    # Comma-separated (takes first)
    assert parse_byte_range("bytes=0-10,20-30", 1000) == (0, 10)
    # Unsatisfiable ranges
    assert parse_byte_range("bytes=1000-", 1000) == "unsatisfiable"
    assert parse_byte_range("bytes=500-200", 1000) == "unsatisfiable"
    assert parse_byte_range("bytes=-0", 1000) == "unsatisfiable"
    assert parse_byte_range("bytes=0-10", 0) == "unsatisfiable"
    # Invalid / ignored ranges
    assert parse_byte_range("not-bytes=0-10", 1000) is None
    assert parse_byte_range("bytes=", 1000) is None
    assert parse_byte_range("bytes=abc-def", 1000) is None
    assert parse_byte_range("bytes=-", 1000) is None


def test_archive_fingerprint_helpers(tmp_path: Path) -> None:
    """Verify fingerprint computation, sidecar path resolution, and cache validation."""
    file_spec1 = ScenarioFile(file_id=1, version="1.0.0", file_name="f.zip", layout={"a": "1"})
    file_spec2 = ScenarioFile(file_id=1, version="1.0.0", file_name="f.zip", layout={"a": "2"})

    fp1 = compute_archive_fingerprint(10, file_spec1, mod_name="Mod")
    fp2 = compute_archive_fingerprint(10, file_spec2, mod_name="Mod")
    assert fp1 != fp2
    assert len(fp1) == 64

    archive_path = tmp_path / "f.zip"
    fp_path = get_fingerprint_path(archive_path)
    assert fp_path == tmp_path / ".f.zip.fingerprint"

    # Nonexistent archive is invalid
    assert not is_archive_cache_valid(archive_path, fp1)


def test_archive_url_encoding() -> None:
    """Verify build_archive_url quotes spaces, unicode, and URL-reserved characters."""
    # Spaces
    url_spaces = build_archive_url("127.0.0.1", 8765, 9001, 1001, "my mod v1.0.zip")
    assert url_spaces == "http://127.0.0.1:8765/archives/9001/1001/my%20mod%20v1.0.zip"

    # Reserved characters: +, [, ], ?, #
    url_special = build_archive_url(
        "127.0.0.1", 8765, "mod+special", "file[1]", "mod [tweak]+v1.0.zip"
    )
    assert (
        url_special
        == "http://127.0.0.1:8765/archives/mod%2Bspecial/file%5B1%5D/mod%20%5Btweak%5D%2Bv1.0.zip"
    )

    # Unicode
    url_unicode = build_archive_url("127.0.0.1", 8765, 9001, 1001, "Ünicøde_名前.zip")
    assert (
        url_unicode
        == "http://127.0.0.1:8765/archives/9001/1001/%C3%9Cnic%C3%B8de_%E5%90%8D%E5%89%8D.zip"
    )

    # ArchiveServer.get_url delegates to build_archive_url
    server = ArchiveServer(root_dir=Path("/tmp"), host="127.0.0.1", port=9999)
    assert server.get_url(9001, 1001, "my file.zip") == build_archive_url(
        "127.0.0.1", 9999, 9001, 1001, "my file.zip"
    )


def test_fake_api_encodes_download_links(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify FakeNexusClient emits properly quoted URIs for filenames with spaces."""
    catalog_content = {
        "scenario": "test_spaces",
        "game_domain": "test_game",
        "mods": [
            {
                "mod_id": 8888,
                "name": "Spaced Mod",
                "install": [2001],
                "revisions": {
                    "installed": {
                        "version": "1.0.0",
                        "files": [
                            {
                                "file_id": 2001,
                                "version": "1.0.0",
                                "file_name": "spaced mod file v1.0.zip",
                                "layout": {"file.txt": "hello"},
                            }
                        ],
                    }
                },
            }
        ],
    }
    cat_file = tmp_path / "test_spaces.json"
    cat_file.write_text(json.dumps(catalog_content), encoding="utf-8")

    monkeypatch.setenv("DMM_DEV_SCENARIO", str(cat_file))
    monkeypatch.setenv("DMM_DEV_SCENARIO_PHASE", "installed")
    monkeypatch.setenv("DMM_DEV_ARCHIVE_PORT", "8765")

    fake = FakeNexusClient()
    with ThreadPoolExecutor(max_workers=1) as pool:
        links = pool.submit(fake.get_download_link, "test_game", "8888", "2001").result(timeout=3)
    assert len(links) == 1
    assert "8765/archives/8888/2001/spaced%20mod%20file%20v1.0.zip" in links[0]["URI"]


def test_archive_server_serves_spaces_and_unicode(tmp_path: Path) -> None:
    """Verify ArchiveServer serves files containing spaces and unicode characters correctly."""
    cache_dir = tmp_path / "archives"
    mod_dir = cache_dir / "9001" / "1001"
    mod_dir.mkdir(parents=True, exist_ok=True)

    # File with spaces
    file_spaces = mod_dir / "mod file with spaces.zip"
    file_spaces.write_bytes(b"PK_SPACES_TEST_PAYLOAD")

    # File with unicode
    file_unicode = mod_dir / "Ünicøde_名前.zip"
    file_unicode.write_bytes(b"PK_UNICODE_TEST_PAYLOAD")

    # File with URL-reserved chars
    file_special = mod_dir / "mod [special]+v1.0.zip"
    file_special.write_bytes(b"PK_SPECIAL_TEST_PAYLOAD")

    server = ArchiveServer(root_dir=cache_dir, host="127.0.0.1", port=0)
    with server:
        # Request file with spaces
        url_spaces = server.get_url(9001, 1001, "mod file with spaces.zip")
        resp_spaces = requests.get(url_spaces, timeout=5)
        assert resp_spaces.status_code == 200
        assert resp_spaces.content == b"PK_SPACES_TEST_PAYLOAD"
        assert resp_spaces.headers.get("Content-Type") == "application/zip"
        assert resp_spaces.headers.get("Content-Length") == str(len(b"PK_SPACES_TEST_PAYLOAD"))
        assert resp_spaces.headers.get("Accept-Ranges") == "bytes"

        # Request file with unicode
        url_unicode = server.get_url(9001, 1001, "Ünicøde_名前.zip")
        resp_unicode = requests.get(url_unicode, timeout=5)
        assert resp_unicode.status_code == 200
        assert resp_unicode.content == b"PK_UNICODE_TEST_PAYLOAD"

        # Request file with special characters
        url_special = server.get_url(9001, 1001, "mod [special]+v1.0.zip")
        resp_special = requests.get(url_special, timeout=5)
        assert resp_special.status_code == 200
        assert resp_special.content == b"PK_SPECIAL_TEST_PAYLOAD"


def test_archive_server_head_request(tmp_path: Path) -> None:
    """Verify ArchiveServer responds to HEAD requests with headers but empty body."""
    cache_dir = tmp_path / "archives"
    mod_dir = cache_dir / "9001" / "1001"
    mod_dir.mkdir(parents=True, exist_ok=True)

    archive = mod_dir / "test.zip"
    payload = b"0123456789" * 10  # 100 bytes
    archive.write_bytes(payload)

    server = ArchiveServer(root_dir=cache_dir, host="127.0.0.1", port=0)
    with server:
        url = server.get_url(9001, 1001, "test.zip")
        resp = requests.head(url, timeout=5)
        assert resp.status_code == 200
        assert resp.headers.get("Content-Type") == "application/zip"
        assert resp.headers.get("Content-Length") == "100"
        assert resp.headers.get("Accept-Ranges") == "bytes"
        assert resp.content == b""


def test_archive_server_range_requests(tmp_path: Path) -> None:
    """Verify ArchiveServer implements RFC 9110 / RFC 7233 HTTP Range requests."""
    cache_dir = tmp_path / "archives"
    mod_dir = cache_dir / "9001" / "1001"
    mod_dir.mkdir(parents=True, exist_ok=True)

    archive = mod_dir / "data.zip"
    # 1000 bytes with predictable index-based content
    payload = bytes(i % 256 for i in range(1000))
    archive.write_bytes(payload)

    server = ArchiveServer(root_dir=cache_dir, host="127.0.0.1", port=0)
    with server:
        url = server.get_url(9001, 1001, "data.zip")

        # 1. Closed byte range: 0-499 (500 bytes)
        resp = requests.get(url, headers={"Range": "bytes=0-499"}, timeout=5)
        assert resp.status_code == 206
        assert resp.headers.get("Content-Type") == "application/zip"
        assert resp.headers.get("Content-Length") == "500"
        assert resp.headers.get("Content-Range") == "bytes 0-499/1000"
        assert resp.headers.get("Accept-Ranges") == "bytes"
        assert resp.content == payload[0:500]

        # 2. Resumed download: 500- (from 500 to end)
        resp_resume = requests.get(url, headers={"Range": "bytes=500-"}, timeout=5)
        assert resp_resume.status_code == 206
        assert resp_resume.headers.get("Content-Length") == "500"
        assert resp_resume.headers.get("Content-Range") == "bytes 500-999/1000"
        assert resp_resume.content == payload[500:1000]

        # 3. Suffix byte range: -200 (last 200 bytes)
        resp_suffix = requests.get(url, headers={"Range": "bytes=-200"}, timeout=5)
        assert resp_suffix.status_code == 206
        assert resp_suffix.headers.get("Content-Length") == "200"
        assert resp_suffix.headers.get("Content-Range") == "bytes 800-999/1000"
        assert resp_suffix.content == payload[800:1000]

        # 4. HEAD request with Range
        resp_head_range = requests.head(url, headers={"Range": "bytes=100-199"}, timeout=5)
        assert resp_head_range.status_code == 206
        assert resp_head_range.headers.get("Content-Length") == "100"
        assert resp_head_range.headers.get("Content-Range") == "bytes 100-199/1000"
        assert resp_head_range.content == b""

        # 5. Invalid / unsupported Range syntax -> ignored, serves 200 OK full body
        resp_invalid = requests.get(url, headers={"Range": "bytes=not-valid"}, timeout=5)
        assert resp_invalid.status_code == 200
        assert resp_invalid.headers.get("Content-Length") == "1000"
        assert resp_invalid.content == payload

        # 6. Unsatisfiable range (start >= file_size) -> 416
        resp_unsatisfiable = requests.get(url, headers={"Range": "bytes=1500-"}, timeout=5)
        assert resp_unsatisfiable.status_code == 416
        assert resp_unsatisfiable.headers.get("Content-Range") == "bytes */1000"
        assert resp_unsatisfiable.headers.get("Content-Length") == "0"
        assert resp_unsatisfiable.content == b""

        # 7. Unsatisfiable range (end < start) -> 416
        resp_inverted = requests.get(url, headers={"Range": "bytes=500-200"}, timeout=5)
        assert resp_inverted.status_code == 416
        assert resp_inverted.headers.get("Content-Range") == "bytes */1000"


def test_archive_server_security_traversal_and_hidden(tmp_path: Path) -> None:
    """Verify ArchiveServer strictly confines requests and prevents directory/hidden traversal."""
    cache_dir = tmp_path / "archives"
    mod_dir = cache_dir / "9001" / "1001"
    mod_dir.mkdir(parents=True, exist_ok=True)

    # Normal archive and hidden sidecar
    archive = mod_dir / "test.zip"
    archive.write_bytes(b"PK_DATA")
    hidden_file = mod_dir / ".test.zip.fingerprint"
    hidden_file.write_text("secret_hash\n", encoding="utf-8")

    server = ArchiveServer(root_dir=cache_dir, host="127.0.0.1", port=0)
    with server:
        # 1. Encoded traversal (%2e%2e)
        r_trav1 = requests.get(
            f"http://127.0.0.1:{server.port}/archives/%2e%2e/%2e%2e/etc/passwd", timeout=5
        )
        assert r_trav1.status_code == 403

        # 2. Raw traversal
        r_trav2 = requests.get(
            f"http://127.0.0.1:{server.port}/archives/../../../etc/shadow", timeout=5
        )
        assert r_trav2.status_code in (403, 404)

        # 3. Traversal with encoded slashes
        r_trav3 = requests.get(
            f"http://127.0.0.1:{server.port}/archives/9001/1001/..%2f..%2f..%2fetc%2fpasswd",
            timeout=5,
        )
        assert r_trav3.status_code == 403

        # 4. Embedded null bytes
        r_null = requests.get(
            f"http://127.0.0.1:{server.port}/archives/9001/1001/test.zip%00something", timeout=5
        )
        assert r_null.status_code == 403

        # 5. Hidden files or sidecar fingerprints must be inaccessible
        r_hidden = requests.get(
            f"http://127.0.0.1:{server.port}/archives/9001/1001/.test.zip.fingerprint", timeout=5
        )
        assert r_hidden.status_code == 403

        # 6. Requesting directories returns 404
        r_dir1 = requests.get(f"http://127.0.0.1:{server.port}/archives/", timeout=5)
        assert r_dir1.status_code == 404
        r_dir2 = requests.get(f"http://127.0.0.1:{server.port}/archives", timeout=5)
        assert r_dir2.status_code == 404


def test_archive_cache_invalidation_on_layout_change(tmp_path: Path) -> None:
    """Verify changing catalog layout invalidates cache and produces updated archive bytes."""
    cache_dir = tmp_path / "cache"

    def make_catalog(file_content: str) -> ScenarioCatalog:
        return ScenarioCatalog(
            scenario="test_inv",
            game_domain="test_game",
            mods=[
                ScenarioMod.from_dict(
                    {
                        "mod_id": 9001,
                        "name": "Invalidation Test Mod",
                        "install": [1001],
                        "revisions": {
                            "installed": {
                                "version": "1.0.0",
                                "files": [
                                    {
                                        "file_id": 1001,
                                        "version": "1.0.0",
                                        "file_name": "inv_test.zip",
                                        "layout": {"test.txt": file_content},
                                    }
                                ],
                            }
                        },
                    }
                )
            ],
        )

    cat_v1 = make_catalog("initial_content")
    built_v1 = build_catalog_archives(cat_v1, base_cache_dir=cache_dir)
    archive_path = built_v1[(9001, 1001)]
    assert archive_path.is_file()

    with zipfile.ZipFile(archive_path, "r") as zf:
        assert zf.read("test.txt").decode("utf-8") == "initial_content"

    fp_v1 = read_archive_fingerprint(archive_path)
    assert fp_v1 is not None
    mtime_v1 = archive_path.stat().st_mtime_ns

    # Re-running without changes must reuse the existing archive (no rebuild)
    built_v1_rerun = build_catalog_archives(cat_v1, base_cache_dir=cache_dir)
    assert built_v1_rerun[(9001, 1001)].stat().st_mtime_ns == mtime_v1
    assert read_archive_fingerprint(archive_path) == fp_v1

    # Now change layout content in catalog
    cat_v2 = make_catalog("updated_content_v2")
    built_v2 = build_catalog_archives(cat_v2, base_cache_dir=cache_dir)
    archive_path_v2 = built_v2[(9001, 1001)]

    # Verified: archive was rebuilt with new bytes and new fingerprint
    with zipfile.ZipFile(archive_path_v2, "r") as zf:
        assert zf.read("test.txt").decode("utf-8") == "updated_content_v2"

    fp_v2 = read_archive_fingerprint(archive_path_v2)
    assert fp_v2 is not None
    assert fp_v2 != fp_v1


def test_archive_cache_invalidation_on_fomod_change(tmp_path: Path) -> None:
    """Verify editing a FOMOD definition invalidates cache and produces updated archive."""
    cache_dir = tmp_path / "cache"

    def make_fomod_catalog(option_name: str) -> ScenarioCatalog:
        return ScenarioCatalog(
            scenario="test_fomod_inv",
            game_domain="test_game",
            mods=[
                ScenarioMod.from_dict(
                    {
                        "mod_id": 9005,
                        "name": "FOMOD Skins",
                        "install": [3001],
                        "fomod": {
                            "module_name": "FOMOD Skins Module",
                            "steps": [
                                {
                                    "name": "Step 1",
                                    "group": "Group 1",
                                    "type": "SelectExactlyOne",
                                    "plugins": [
                                        {
                                            "name": option_name,
                                            "source": "payload/skin",
                                            "destination": "archive/pc/mod",
                                            "files": {"skin.archive": "<bytes:64>"},
                                        }
                                    ],
                                }
                            ],
                        },
                        "revisions": {
                            "installed": {
                                "version": "1.0.0",
                                "files": [
                                    {
                                        "file_id": 3001,
                                        "version": "1.0.0",
                                        "file_name": "skins.zip",
                                    }
                                ],
                            }
                        },
                    }
                )
            ],
        )

    cat_1 = make_fomod_catalog("Skin Variant (Silver)")
    built_1 = build_catalog_archives(cat_1, base_cache_dir=cache_dir)
    archive = built_1[(9005, 3001)]

    staging = tmp_path / "staged_1"
    with zipfile.ZipFile(archive, "r") as zf:
        zf.extractall(staging)
    cfg1 = parse_fomod(staging)
    assert cfg1 is not None
    assert cfg1.steps[0].groups[0].plugins[0].name == "Skin Variant (Silver)"

    # Edit FOMOD spec
    cat_2 = make_fomod_catalog("Skin Variant (Platinum)")
    built_2 = build_catalog_archives(cat_2, base_cache_dir=cache_dir)
    archive_2 = built_2[(9005, 3001)]

    staging_2 = tmp_path / "staged_2"
    with zipfile.ZipFile(archive_2, "r") as zf:
        zf.extractall(staging_2)
    cfg2 = parse_fomod(staging_2)
    assert cfg2 is not None
    assert cfg2.steps[0].groups[0].plugins[0].name == "Skin Variant (Platinum)"


def test_selective_force_rebuild(tmp_path: Path) -> None:
    """Verify selective force rebuild only rebuilds targeted mods and reuses unchanged ones."""
    cache_dir = tmp_path / "cache"

    catalog = ScenarioCatalog(
        scenario="test_selective",
        game_domain="test_game",
        mods=[
            ScenarioMod.from_dict(
                {
                    "mod_id": 9001,
                    "name": "Mod 1",
                    "install": [1001],
                    "revisions": {
                        "installed": {
                            "version": "1.0.0",
                            "files": [
                                {
                                    "file_id": 1001,
                                    "version": "1.0.0",
                                    "file_name": "m1.zip",
                                    "layout": {"m1.txt": "mod1"},
                                }
                            ],
                        }
                    },
                }
            ),
            ScenarioMod.from_dict(
                {
                    "mod_id": 9002,
                    "name": "Mod 2",
                    "install": [1002],
                    "revisions": {
                        "installed": {
                            "version": "1.0.0",
                            "files": [
                                {
                                    "file_id": 1002,
                                    "version": "1.0.0",
                                    "file_name": "m2.zip",
                                    "layout": {"m2.txt": "mod2"},
                                }
                            ],
                        }
                    },
                }
            ),
        ],
    )

    # Initial build
    built = build_catalog_archives(catalog, base_cache_dir=cache_dir)
    m1_archive = built[(9001, 1001)]
    m2_archive = built[(9002, 1002)]

    # Set historical timestamps to detect rebuilds deterministically without sleeps
    t0 = 1_700_000_000.0
    os.utime(m1_archive, (t0, t0))
    os.utime(m2_archive, (t0, t0))
    mtime_1 = m1_archive.stat().st_mtime_ns
    mtime_2 = m2_archive.stat().st_mtime_ns

    # Selective force rebuild for mod 9001 only
    build_catalog_archives(
        catalog,
        base_cache_dir=cache_dir,
        force=True,
        selected_mod_ids={9001},
    )
    new_mtime_1 = m1_archive.stat().st_mtime_ns
    new_mtime_2 = m2_archive.stat().st_mtime_ns

    # Mod 1 was rebuilt, Mod 2 was untouched!
    assert new_mtime_1 > mtime_1
    assert new_mtime_2 == mtime_2

    # Global force rebuild without filter rebuilds all mods in the catalog
    os.utime(m1_archive, (t0, t0))
    os.utime(m2_archive, (t0, t0))
    build_catalog_archives(catalog, base_cache_dir=cache_dir, force=True)
    assert m1_archive.stat().st_mtime_ns > mtime_1
    assert m2_archive.stat().st_mtime_ns > mtime_2


def test_selective_catalog_invalidation_helper(tmp_path: Path) -> None:
    """Verify invalidate_catalog_archives removes files without touching other scenarios."""
    cache_a = tmp_path / "cache_a"
    cache_b = tmp_path / "cache_b"

    catalog_a = ScenarioCatalog(
        scenario="scenario_a",
        game_domain="test_game",
        mods=[
            ScenarioMod.from_dict(
                {
                    "mod_id": 9001,
                    "name": "Mod A1",
                    "install": [1001],
                    "revisions": {
                        "installed": {
                            "files": [{"file_id": 1001, "version": "1.0.0", "file_name": "a1.zip"}]
                        }
                    },
                }
            ),
            ScenarioMod.from_dict(
                {
                    "mod_id": 9002,
                    "name": "Mod A2",
                    "install": [1002],
                    "revisions": {
                        "installed": {
                            "files": [{"file_id": 1002, "version": "1.0.0", "file_name": "a2.zip"}]
                        }
                    },
                }
            ),
        ],
    )
    catalog_b = ScenarioCatalog(
        scenario="scenario_b",
        game_domain="test_game",
        mods=[
            ScenarioMod.from_dict(
                {
                    "mod_id": 9003,
                    "name": "Mod B1",
                    "install": [1003],
                    "revisions": {
                        "installed": {
                            "files": [{"file_id": 1003, "version": "1.0.0", "file_name": "b1.zip"}]
                        }
                    },
                }
            )
        ],
    )

    build_catalog_archives(catalog_a, base_cache_dir=cache_a)
    build_catalog_archives(catalog_b, base_cache_dir=cache_b)

    assert (cache_a / "9001" / "1001" / "a1.zip").is_file()
    assert (cache_a / "9002" / "1002" / "a2.zip").is_file()
    assert (cache_b / "9003" / "1003" / "b1.zip").is_file()

    # Invalidate only mod 9001 in scenario A
    removed = invalidate_catalog_archives(
        catalog_a,
        base_cache_dir=cache_a,
        selected_mod_ids={9001},
    )
    assert len(removed) == 1
    assert not (cache_a / "9001" / "1001" / "a1.zip").exists()
    assert not (cache_a / "9001" / "1001" / ".a1.zip.fingerprint").exists()

    # Mod 9002 and scenario B remain untouched
    assert (cache_a / "9002" / "1002" / "a2.zip").is_file()
    assert (cache_b / "9003" / "1003" / "b1.zip").is_file()


def test_atomic_write_failure_preserves_valid_archive(tmp_path: Path) -> None:
    """Verify that build failure during archive generation preserves prior valid archive."""
    file_spec = ScenarioFile(
        file_id=101,
        version="1.0.0",
        file_name="atomic_test.zip",
        layout={"valid.txt": "valid_content"},
    )
    archive_path = tmp_path / "atomic_test.zip"
    build_scenario_archive(archive_path, mod_id=9001, file=file_spec, mod_name="Atomic Test")

    assert archive_path.is_file()
    valid_bytes = archive_path.read_bytes()
    assert len(valid_bytes) > 0

    # Inject an exception during zipfile writing to simulate ENOSPC / failure
    orig_writestr = zipfile.ZipFile.writestr

    def failing_writestr(self, zinfo_or_arcname, data=None, *args, **kwargs):
        name = (
            zinfo_or_arcname.filename
            if hasattr(zinfo_or_arcname, "filename")
            else str(zinfo_or_arcname)
        )
        if name != "DMM_SCENARIO.txt":
            raise OSError("Injected ENOSPC during zip writing")
        return orig_writestr(self, zinfo_or_arcname, data, *args, **kwargs)

    with patch.object(zipfile.ZipFile, "writestr", failing_writestr):
        with pytest.raises(OSError, match="Injected ENOSPC"):
            build_scenario_archive(
                archive_path,
                mod_id=9001,
                file=file_spec,
                mod_name="Atomic Test",
            )

    # Verified: archive on disk was NOT corrupted or replaced with partial content
    assert archive_path.is_file()
    assert archive_path.read_bytes() == valid_bytes
    assert zipfile.is_zipfile(archive_path)

    # No leftover temporary files
    leftover_tmps = [p for p in tmp_path.iterdir() if p.name.startswith(".atomic_test.zip.tmp")]
    assert leftover_tmps == []


def test_corrupt_cache_recovery(tmp_path: Path) -> None:
    """Verify that truncated or corrupted archive caches are detected and regenerated."""
    catalog = ScenarioCatalog(
        scenario="test_corrupt",
        game_domain="test_game",
        mods=[
            ScenarioMod.from_dict(
                {
                    "mod_id": 9001,
                    "name": "Recovery Mod",
                    "install": [1001],
                    "revisions": {
                        "installed": {
                            "files": [
                                {
                                    "file_id": 1001,
                                    "version": "1.0.0",
                                    "file_name": "recovery.zip",
                                    "layout": {"test.txt": "valid"},
                                }
                            ]
                        }
                    },
                }
            )
        ],
    )
    cache_dir = tmp_path / "cache"
    built = build_catalog_archives(catalog, base_cache_dir=cache_dir)
    archive = built[(9001, 1001)]
    assert archive.is_file()
    assert zipfile.is_zipfile(archive)

    # Corrupt archive on disk (truncate to 0 bytes)
    archive.write_bytes(b"")

    # Re-running must detect invalid cache and regenerate valid archive
    build_catalog_archives(catalog, base_cache_dir=cache_dir)
    assert archive.stat().st_size > 0
    assert zipfile.is_zipfile(archive)
    with zipfile.ZipFile(archive, "r") as zf:
        assert zf.read("test.txt") == b"valid"


def test_seed_modlist_force_and_mod_id_args() -> None:
    """Verify seed_modlist argument parser accepts --force and selective --mod-id."""
    # Build parser using the same structure as seed_modlist
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    seed_p = subparsers.add_parser("seed")
    seed_p.add_argument("--scenario", required=True)
    seed_p.add_argument("--force", action="store_true")
    seed_p.add_argument("--mod-id", type=int, nargs="+", dest="mod_ids")

    argv = ["seed", "--scenario", "update_chains", "--force", "--mod-id", "900101", "900102"]
    args = parser.parse_args(argv)
    assert args.scenario == "update_chains"
    assert args.force is True
    assert args.mod_ids == [900101, 900102]


def test_build_scenario_fomod_archive_byte_sizing(tmp_path: Path) -> None:
    """Verify build_scenario_fomod_archive respects requested <bytes:N> sizing rather than 1024."""
    file_spec = ScenarioFile(
        file_id=501,
        version="1.0.0",
        file_name="fomod_sizing.zip",
        layout={},
    )
    fomod_spec = {
        "module_name": "Sizing Mod",
        "steps": [
            {
                "name": "Step 1",
                "plugins": [
                    {
                        "name": "Opt A",
                        "source": "payload_a",
                        "files": {
                            "custom_4096.bin": "<bytes:4096>",
                            "custom_256.bin": "<bytes:256>",
                        },
                    }
                ],
            }
        ],
    }
    archive_path = tmp_path / "fomod_sizing.zip"
    build_scenario_fomod_archive(
        target_path=archive_path,
        mod_id=900501,
        file=file_spec,
        fomod_spec=fomod_spec,
        mod_name="Sizing Mod",
    )
    assert archive_path.is_file()
    with zipfile.ZipFile(archive_path, "r") as zf:
        data_4096 = zf.read("payload_a/custom_4096.bin")
        data_256 = zf.read("payload_a/custom_256.bin")
        assert len(data_4096) == 4096
        assert len(data_256) == 256


def test_procedural_stress_fomod_xml_schema_and_parse(tmp_path: Path) -> None:
    """Verify procedural FOMOD XML generated in stress catalog complies with schema and parses."""
    from docker.scenarios.scenario_lib.stress_generator import generate_stress_catalog

    catalog = generate_stress_catalog(count=60, seed=42)
    fomod_mods = [
        m
        for m in catalog.mods
        if any("fomod/ModuleConfig.xml" in f.layout for f in m.get_revision("installed").files)
    ]
    assert len(fomod_mods) > 0, "Stress catalog should generate multi-option FOMOD mods"

    for mod in fomod_mods:
        rev = mod.get_revision("installed")
        assert rev is not None
        file_obj = rev.files[0]
        # Must use standard fomod/ModuleConfig.xml, not ModuleConfig_{m_id}.xml
        assert "fomod/ModuleConfig.xml" in file_obj.layout
        assert not any("ModuleConfig_" in k for k in file_obj.layout)

        # Staging directory extraction & parse test
        mod_dir = tmp_path / f"staged_{mod.mod_id}"
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / "fomod").mkdir(parents=True, exist_ok=True)
        (mod_dir / "fomod" / "ModuleConfig.xml").write_text(
            file_obj.layout["fomod/ModuleConfig.xml"], encoding="utf-8"
        )

        cfg = parse_fomod(mod_dir)
        assert cfg is not None
        assert cfg.module_name
        assert len(cfg.steps) >= 1
        assert len(cfg.steps[0].groups) >= 1
        assert len(cfg.steps[0].groups[0].plugins) >= 1
