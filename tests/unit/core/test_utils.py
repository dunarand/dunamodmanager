"""Unit tests for core formatting, fs, version, and strings utilities."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.utils.formatting import (
    format_bytes,
    format_date,
    format_relative_time,
    format_version,
    parse_iso_timestamp,
)
from dunamodmanager.core.utils.fs import (
    atomic_write_bytes,
    atomic_write_json,
    get_directory_size,
    is_safe_path,
    safe_rmtree,
    scan_staged_dirs,
)
from dunamodmanager.core.utils.strings import (
    calculate_name_similarity,
    canonicalize_mod_title,
    clean_title_for_grouping,
    extract_mod_uid_from_staging_dir_name,
    is_thunderstore_url,
    parse_github_release_tag,
    parse_github_repo_url,
    parse_thunderstore_package_url,
)
from dunamodmanager.core.utils.version import is_version_newer, parse_version


def test_format_bytes():
    assert format_bytes(0) == "0 B"
    assert format_bytes(None) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1024) == "1 KB"
    assert format_bytes(1536) == "2 KB"
    assert format_bytes(1048576) == "1.0 MB"
    assert format_bytes(1073741824) == "1.0 GB"


def test_format_date():
    assert format_date(None) == "Unknown"
    assert format_date(0) == "Unknown"
    assert format_date("1700000000") == "2023-11-14 22:13"
    assert format_date(1700000000) == "2023-11-14 22:13"


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (0, "Just now"),
        (59, "Just now"),
        (60, "1 minute ago"),
        (3599, "59 minutes ago"),
        (3600, "1 hour ago"),
        (86399, "23 hours ago"),
        (86400, "1 day ago"),
        (604799, "6 days ago"),
        (604800, "1 week ago"),
        (2591999, "4 weeks ago"),
        (2592000, "1 month ago"),
        (31535999, "12 months ago"),
        (31536000, "1 year ago"),
        (63072000, "2 years ago"),
    ],
)
def test_format_relative_time_unit_boundaries(monkeypatch, age, expected):
    now = 1700000000
    monkeypatch.setattr("dunamodmanager.core.utils.formatting.time.time", lambda: now)
    assert format_relative_time(now - age) == expected


def test_date_and_relative_time_use_the_active_locale(tmp_path, monkeypatch):
    from dunamodmanager.core import i18n

    catalog = {
        "ui": {"common": {"unknown": "Inconnu"}},
        "formatting": {
            "relative_time": {
                "just_now": "À l’instant",
                "minutes_ago": {
                    "one": "Il y a {count} minute",
                    "other": "Il y a {count} minutes",
                },
            },
        },
    }
    english = i18n._default_manager.translations_dir / "en-US.json"
    (tmp_path / "en-US.json").write_bytes(english.read_bytes())
    (tmp_path / "fr-FR.json").write_text(json.dumps(catalog), encoding="utf-8")
    manager = i18n.I18nManager(tmp_path)
    monkeypatch.setattr(i18n, "_default_manager", manager)
    now = 1700000000
    monkeypatch.setattr("dunamodmanager.core.utils.formatting.time.time", lambda: now)
    i18n.set_locale("fr-FR")

    assert format_date(" ") == "Inconnu"
    assert format_date(float("nan")) == "Inconnu"
    assert format_date(" invalid date ") == "invalid date"
    assert format_relative_time(0) == ""
    assert format_relative_time(now + 10) == "À l’instant"
    assert format_relative_time(now - 60) == "Il y a 1 minute"
    assert format_relative_time(now - 120) == "Il y a 2 minutes"


def test_parse_iso_timestamp():
    assert parse_iso_timestamp(None) is None
    assert parse_iso_timestamp("") is None
    assert parse_iso_timestamp("   ") is None
    assert parse_iso_timestamp(1700000000) == 1700000000.0
    assert parse_iso_timestamp("1700000000") == 1700000000.0
    assert parse_iso_timestamp("invalid-date") is None
    ts = parse_iso_timestamp("2023-11-14T22:13:20Z")
    assert ts is not None
    assert int(ts) == 1700000000


def test_format_version():
    assert format_version(None) == ""
    assert format_version("v1.2.3") == "1.2.3"
    assert format_version("V2.0") == "2.0"
    assert format_version("1.0") == "1.0"
    assert format_version("vanilla") == "vanilla"


def test_fs_utilities(tmp_path: Path):
    sub = tmp_path / "subdir"
    sub.mkdir()
    f1 = sub / "file1.txt"
    f1.write_bytes(b"12345")
    f2 = sub / "file2.bin"
    f2.write_bytes(b"1234567890")

    assert get_directory_size(sub) == 15
    assert get_directory_size(tmp_path / "nonexistent") == 0

    staged = scan_staged_dirs(tmp_path)
    assert "subdir" in staged

    # Atomic writes
    target_json = tmp_path / "test.json"
    atomic_write_json(target_json, {"key": "value"})
    assert json.loads(target_json.read_text()) == {"key": "value"}

    target_bin = tmp_path / "test.bin"
    atomic_write_bytes(target_bin, b"binary_data")
    assert target_bin.read_bytes() == b"binary_data"

    # Path safety
    assert is_safe_path(tmp_path, sub / "file1.txt") is True
    assert is_safe_path(tmp_path, Path("/etc/passwd")) is False


def test_safe_rmtree_directory(tmp_path: Path):
    target = tmp_path / "test_dir"
    target.mkdir()
    (target / "nested").mkdir()
    (target / "nested" / "file.txt").write_text("hello")

    assert target.exists()
    safe_rmtree(target)
    assert not target.exists()


def test_safe_rmtree_nonexistent(tmp_path: Path):
    target = tmp_path / "does_not_exist"
    safe_rmtree(target)
    assert not target.exists()


def test_safe_rmtree_retry_on_not_empty(tmp_path: Path, monkeypatch):
    import errno
    import shutil

    target = tmp_path / "stubborn_dir"
    target.mkdir()
    (target / "file.txt").write_text("content")

    real_rmtree = shutil.rmtree
    calls = 0

    def flaky_rmtree(path, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.ENOTEMPTY, "Directory not empty")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("shutil.rmtree", flaky_rmtree)
    safe_rmtree(target, max_retries=3, base_delay=0.01)
    assert calls == 2
    assert not target.exists()


def test_version_utilities():
    assert parse_version("1.0.0") < parse_version("1.0.1")
    assert parse_version("1.2") < parse_version("1.10")
    assert parse_version("v1.0.0-rc1") < parse_version("v1.0.0")
    assert is_version_newer("1.1.0", "1.0.0") is True
    assert is_version_newer("1.0.0", "1.1.0") is False
    assert is_version_newer("1.0.0", "1.0.0") is False
    assert is_version_newer("2.0.0", None) is True
    assert is_version_newer(None, "1.0.0") is False


def test_normalize_dependency_name():
    from dunamodmanager.core.utils.strings import normalize_dependency_name

    assert normalize_dependency_name(None) == ""
    assert normalize_dependency_name("") == ""
    assert normalize_dependency_name("TestFramework") == "testframework"
    assert normalize_dependency_name("TestFramework - 1.12.0") == "testframework"
    assert normalize_dependency_name("TestFramework.zip") == "testframework"
    assert normalize_dependency_name("0-Engine") == "0engine"
    assert normalize_dependency_name("0-Engine (v0.18.6)") == "0engine"
    assert normalize_dependency_name("TestExtender (v1.12.0)") == "testextender"
    assert normalize_dependency_name("Test Engine Tweaks") == "testenginetweaks"


def test_strings_utilities():
    assert calculate_name_similarity("Test Engine Tweaks", "Test Engine Tweaks") == 1.0
    assert calculate_name_similarity("TET - Test Engine Tweaks", "Test Engine Tweaks") > 0.6
    assert calculate_name_similarity(None, "Mod") == 0.0

    assert canonicalize_mod_title("Test Engine Tweaks [v1.2] (Fix).zip") == "Test Engine Tweaks"
    assert clean_title_for_grouping("Test_Engine_Tweaks-1.2.3.zip") == "testenginetweaks"
    assert clean_title_for_grouping("Test_Engine_Tweaks_1.2.3.zip") == "testenginetweaks"
    assert clean_title_for_grouping("Test_Engine_Tweaks.1.2.3.zip") == "testenginetweaks"
    assert clean_title_for_grouping("TestEngineTweaksv1.2.3.zip") == "testenginetweaks"


def test_safe_markup():
    from dunamodmanager.gui.utils.markup import safe_markup, safe_markup_escape

    assert (
        safe_markup_escape("A & B <C> 'D' \"E\"")
        == "A &amp; B &lt;C&gt; &apos;D&apos; &quot;E&quot;"
    )
    assert safe_markup_escape(None) == ""
    assert safe_markup_escape(123) == "123"

    res = safe_markup(
        "<small>↳ Resolved: <tt>{path}</tt> ({status})</small>",
        path="/home/user/Games & Mods/TestGame",
        status="Found & Valid",
    )
    assert res == (
        "<small>↳ Resolved: "
        "<tt>/home/user/Games &amp; Mods/TestGame</tt> (Found &amp; Valid)</small>"
    )


def test_parent_source_is_explicit_and_independent_of_uuid():
    from dunamodmanager.core.models import ModIdentity

    uid = str(uuid4())
    local = ModIdentity(uid, "test_game", ModSourceType.OFFSITE)
    github = ModIdentity(uid, "test_game", ModSourceType.GITHUB, "Owner/Repo")
    assert github.mod_uid == local.mod_uid
    assert github.source == ModSourceType.GITHUB and local.source == ModSourceType.OFFSITE
    assert github.provider_mod_id == "Owner/Repo" and local.provider_mod_id is None


def test_staging_suffix_accepts_only_parent_uuid():
    uid = str(uuid4())
    assert extract_mod_uid_from_staging_dir_name(f"Test_Mod_{uid}") == uid
    assert extract_mod_uid_from_staging_dir_name(uid) == uid
    for invalid in ("Test_Mod_100", "Test_Mod_offsite_slug_12345678", "", None):
        assert extract_mod_uid_from_staging_dir_name(invalid) == ""


def test_parse_github_repo_url_and_id_resolution():
    assert parse_github_repo_url("https://github.com/example-author/my-mod") == (
        "example-author",
        "my-mod",
    )
    assert parse_github_repo_url(
        "https://www.github.com/example-author/my-mod.git/releases/tag/v1.2.0?tab=assets#readme"
    ) == ("example-author", "my-mod")
    assert parse_github_repo_url("github.com/org_name/mod.name/releases/download/v1.0/mod.zip") == (
        "org_name",
        "mod.name",
    )

    # Release tag extraction
    assert (
        parse_github_release_tag(
            "https://www.github.com/example-author/my-mod.git/releases/tag/v1.2.0?tab=assets#readme"
        )
        == "v1.2.0"
    )
    assert (
        parse_github_release_tag("https://github.com/TestLoader/TestLoader/releases/tag/19.0")
        == "19.0"
    )
    assert parse_github_release_tag("https://github.com/example-author/my-mod") is None
    assert parse_github_release_tag("") is None
    assert parse_github_release_tag(None) is None

    # Negative / rejected inputs
    assert parse_github_repo_url(None) is None
    assert parse_github_repo_url("") is None
    assert parse_github_repo_url("https://www.nexusmods.com/testgame/mods/100") is None
    assert parse_github_repo_url("https://github.com/settings/profile") is None
    assert parse_github_repo_url("https://github.com/owner_only") is None


def test_parse_thunderstore_package_url_and_id_resolution():
    # 1. Modern community URL
    assert parse_thunderstore_package_url(
        "https://thunderstore.io/c/test-community/p/SampleAuthor/Sample_Package/"
    ) == ("test-community", "SampleAuthor", "Sample_Package", None)

    assert parse_thunderstore_package_url(
        "https://thunderstore.io/c/test-community/p/SampleAuthor/Sample_Package/v/2.4.1/"
    ) == ("test-community", "SampleAuthor", "Sample_Package", "2.4.1")

    # 2. Legacy subdomain URL
    assert parse_thunderstore_package_url(
        "https://test-community.thunderstore.io/package/SampleAuthor/Sample_Package/"
    ) == ("test-community", "SampleAuthor", "Sample_Package", None)

    # 3. Global package URL
    assert parse_thunderstore_package_url(
        "https://thunderstore.io/package/SampleAuthor/Sample_Package/"
    ) == (None, "SampleAuthor", "Sample_Package", None)

    # 4. Direct CDN download URL
    assert parse_thunderstore_package_url(
        "https://thunderstore.io/package/download/SampleAuthor/Sample_Package/5.4.2351/"
    ) == (None, "SampleAuthor", "Sample_Package", "5.4.2351")

    # 5. ror2mm:// 1-click protocol URI
    assert parse_thunderstore_package_url(
        "ror2mm://v1/install/thunderstore.io/SampleAuthor/Sample_Package/5.4.2351/"
    ) == (None, "SampleAuthor", "Sample_Package", "5.4.2351")

    # 6. Dependency string & archive filename
    assert parse_thunderstore_package_url("SampleAuthor-Sample_Package-5.4.2351") == (
        None,
        "SampleAuthor",
        "Sample_Package",
        "5.4.2351",
    )
    assert parse_thunderstore_package_url("SampleAuthor-Sample_Package-5.4.2351.zip") == (
        None,
        "SampleAuthor",
        "Sample_Package",
        "5.4.2351",
    )

    # 7. Shorthand namespace/name slug
    assert parse_thunderstore_package_url("SampleAuthor/Sample_Package") == (
        None,
        "SampleAuthor",
        "Sample_Package",
        None,
    )

    # Negative / rejected inputs
    assert parse_thunderstore_package_url(None) is None
    assert parse_thunderstore_package_url("") is None
    assert parse_thunderstore_package_url("https://github.com/author/repo") is None
    assert parse_thunderstore_package_url("https://www.nexusmods.com/testgame/mods/100") is None


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://thunderstore.io/c/test-game/p/SampleAuthor/SamplePackage/", True),
        ("https://THUNDERSTORE.IO/package/SampleAuthor/SamplePackage/", True),
        ("https://community.thunderstore.io/package/SampleAuthor/SamplePackage/", True),
        ("https://thunderstore.io:443/package/SampleAuthor/SamplePackage/", True),
        ("http://thunderstore.io/c/test-game/", True),
        ("ror2mm://v1/install/thunderstore.io/SampleAuthor/SamplePackage/1.2.3/", True),
        ("https://evil.example/thunderstore.io/c/test-game/p/SampleAuthor/SamplePackage/", False),
        ("https://evil.example/?next=https://thunderstore.io/package/a/b/", False),
        ("https://evil-thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://thunderstore.io.evil.example/package/SampleAuthor/SamplePackage/", False),
        ("https://thunderstore.io@evil.example/package/SampleAuthor/SamplePackage/", False),
        ("https://user:pass@thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://evil.example\\.thunderstore.io/c/test-game/p/SampleAuthor/SamplePackage/", False),
        ("https://evil.example\r\n.thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://evil.example\t.thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://a b.thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://evil.example%2f.thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://-bad.thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://.thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://bad..thunderstore.io/package/SampleAuthor/SamplePackage/", False),
        ("https://thunderstore.io:badport/package/SampleAuthor/SamplePackage/", False),
        ("https://thunderstore.io:99999/package/SampleAuthor/SamplePackage/", False),
        ("javascript://thunderstore.io/%0aalert(1)", False),
        ("ror2mm://v1/install/evil.example/SampleAuthor/SamplePackage/1.2.3/", False),
        ("https://[invalid-ipv6-thunderstore.io/", False),
        ("", False),
        (None, False),
    ],
)
def test_is_thunderstore_url_validates_host_and_rejects_spoofed_substrings(
    url: str | None, expected: bool
) -> None:
    assert is_thunderstore_url(url) is expected


@pytest.mark.parametrize(
    "invalid",
    ["00000000-0000-4000-8000-000000000004", "owner/repo", "github_old", "offsite_old", "0"],
)
def test_nexus_transport_rejects_non_provider_ids_before_requests(monkeypatch, invalid):
    from dunamodmanager.core.api.client import NexusAPIClient

    client = NexusAPIClient()

    def unexpected(*args, **kwargs):
        raise AssertionError("Invalid provider ID reached transport")

    monkeypatch.setattr(client, "_request_with_backoff", unexpected)
    for method in (
        client.get_mod,
        client.get_mod_files,
        client.get_mod_v3,
        client.get_mod_requirements,
        client.endorse_mod,
        client.abstain_mod,
        client.track_mod,
        client.untrack_mod,
    ):
        with pytest.raises(ValueError):
            method("test_game", invalid)
    with pytest.raises(ValueError):
        client.get_download_link("test_game", invalid, "1")
    with pytest.raises(ValueError):
        client.get_mods_batch("test_game", ["100", invalid])
