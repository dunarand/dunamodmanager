"""Unit tests for the mod URL and freeform text parser."""

from dunamodmanager.core.utils.mod_url_parser import parse_mod_links


def test_parse_empty_or_whitespace():
    assert parse_mod_links("") == []
    assert parse_mod_links("   \n\t  ") == []


def test_parse_newline_delimited_urls():
    text = (
        "https://www.nexusmods.com/test_game/mods/107\n"
        "https://nexusmods.com/other_game/mods/12345\n"
        "https://next.nexusmods.com/third_game/mods/999?tab=files\n"
    )
    links = parse_mod_links(text)
    assert len(links) == 3

    assert links[0].game_domain == "test_game"
    assert links[0].provider_mod_id == "107"
    assert links[0].file_id is None

    assert links[1].game_domain == "other_game"
    assert links[1].provider_mod_id == "12345"

    assert links[2].game_domain == "third_game"
    assert links[2].provider_mod_id == "999"


def test_parse_comma_and_semicolon_delimited_urls():
    text = (
        "https://www.nexusmods.com/test_game/mods/107, "
        "https://www.nexusmods.com/test_game/mods/108; "
        "https://www.nexusmods.com/test_game/mods/109"
    )
    links = parse_mod_links(text)
    assert len(links) == 3
    assert [item.provider_mod_id for item in links] == ["107", "108", "109"]


def test_parse_nxm_urls():
    text = (
        "nxm://test_game/mods/107/files/54321?key=abc123xyz&expires=1720000000\n"
        "nxm://fourth_game/mods/42\n"
    )
    links = parse_mod_links(text)
    assert len(links) == 2

    assert links[0].game_domain == "test_game"
    assert links[0].provider_mod_id == "107"
    assert links[0].file_id == "54321"

    assert links[1].game_domain == "fourth_game"
    assert links[1].provider_mod_id == "42"
    assert links[1].file_id is None


def test_parse_markdown_hyperlinks_with_titles():
    text = (
        "Here is my mod list:\n"
        "- [Core Framework](https://www.nexusmods.com/test_game/mods/107)\n"
        "- [Plugin Support](https://www.nexusmods.com/test_game/mods/5432/files/1000)\n"
        "- Check out [Simple Flashlight](nxm://test_game/mods/2913/files/1234)\n"
    )
    links = parse_mod_links(text)
    assert len(links) == 3

    assert links[0].provider_mod_id == "107"
    assert links[0].title_hint == "Core Framework"

    assert links[1].provider_mod_id == "5432"
    assert links[1].file_id == "1000"
    assert links[1].title_hint == "Plugin Support"

    assert links[2].provider_mod_id == "2913"
    assert links[2].file_id == "1234"
    assert links[2].title_hint == "Simple Flashlight"


def test_parse_freeform_text_with_line_prefixes():
    text = (
        "Recommended Core Engine Mods:\n"
        "1. Core Framework - https://www.nexusmods.com/test_game/mods/107\n"
        "2. Native Settings UI: https://www.nexusmods.com/test_game/mods/3518\n"
        "3. Archive Library | https://www.nexusmods.com/test_game/mods/4198\n"
    )
    links = parse_mod_links(text)
    assert len(links) == 3

    assert links[0].provider_mod_id == "107"
    assert links[0].title_hint == "Core Framework"

    assert links[1].provider_mod_id == "3518"
    assert links[1].title_hint == "Native Settings UI"

    assert links[2].provider_mod_id == "4198"
    assert links[2].title_hint == "Archive Library"


def test_parse_deduplication_and_merging():
    text = (
        "https://www.nexusmods.com/test_game/mods/107\n"
        "[Core Framework](https://www.nexusmods.com/test_game/mods/107/files/999)\n"
        "https://www.nexusmods.com/test_game/mods/107\n"
    )
    links = parse_mod_links(text)
    assert len(links) == 2
    assert {link.file_id for link in links} == {None, "999"}
    explicit_file = next(link for link in links if link.file_id == "999")
    assert explicit_file.provider_mod_id == "107"
    assert explicit_file.title_hint == "Core Framework"


def test_parse_game_filtering():
    text = (
        "https://www.nexusmods.com/test_game/mods/107\n"
        "https://www.nexusmods.com/other_game/mods/200\n"
        "https://www.nexusmods.com/test_game/mods/108\n"
    )
    cp_links = parse_mod_links(text, filter_game="test_game")
    assert len(cp_links) == 2
    assert [item.provider_mod_id for item in cp_links] == ["107", "108"]

    other_game_links = parse_mod_links(text, filter_game="other_game")
    assert len(other_game_links) == 1
    assert other_game_links[0].provider_mod_id == "200"


def test_parse_ror2mm_and_thunderstore_in_mod_links():
    text = (
        "- [Framework Pack](ror2mm://v1/install/thunderstore.io/denikson/Framework_Pack/5.4.2351/)\n"
        "ror2mm://v1/install/thunderstore.io/test_community/Utility/2.20.0/\n"
        "https://thunderstore.io/c/test_community/p/denikson/Framework_Pack/5.4.2351/\n"
    )
    links = parse_mod_links(text)
    assert len(links) == 2

    assert links[0].version == "5.4.2351"
    assert links[0].title_hint == "Framework Pack"
    assert links[0].provider_mod_id == "denikson/Framework_Pack"

    assert links[1].version == "2.20.0"
    assert links[1].title_hint == "Utility"
    assert links[1].provider_mod_id == "test_community/Utility"

    assert links[0].community == "test_community"
