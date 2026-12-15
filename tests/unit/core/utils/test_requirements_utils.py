from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.utils import (
    extract_nexus_mod_id_from_url,
    generate_external_requirement_id,
)


def test_smart_keyword_matching():
    """Test is_notes_matching_optional evaluation."""
    with ModManager() as manager:
        assert manager.is_notes_matching_optional("Optional - only for VR mode")
        assert manager.is_notes_matching_optional("Not required for main game")
        assert manager.is_notes_matching_optional("Recommended but not mandatory")
        assert not manager.is_notes_matching_optional("Strictly required core mod")
        assert not manager.is_notes_matching_optional("")
        assert not manager.is_notes_matching_optional(None)


def test_extract_nexus_mod_id_from_url():
    # Valid Nexus mod URLs
    assert extract_nexus_mod_id_from_url("https://www.nexusmods.com/test_game/mods/4197") == "4197"
    assert extract_nexus_mod_id_from_url("http://nexusmods.com/test_game/mods/4197") == "4197"
    assert (
        extract_nexus_mod_id_from_url(
            "https://next.nexusmods.com/test_game/mods/5114?tab=description"
        )
        == "5114"
    )
    assert (
        extract_nexus_mod_id_from_url(
            "https://www.nexusmods.com/test_game/mods/4654?tab=files&file_id=68836"
        )
        == "4654"
    )
    assert extract_nexus_mod_id_from_url("/test_game/mods/8327") == "8327"
    assert extract_nexus_mod_id_from_url("www.nexusmods.com/mods/1234") == "1234"

    # Non-Nexus or invalid URLs
    assert extract_nexus_mod_id_from_url("https://github.com/test_game/mods/4197") is None
    assert extract_nexus_mod_id_from_url("https://example.com/mods/4197") is None
    assert extract_nexus_mod_id_from_url("") is None
    assert extract_nexus_mod_id_from_url(None) is None
    assert extract_nexus_mod_id_from_url("https://www.nexusmods.com/test_game/mods/0") is None


def test_generate_external_requirement_id():
    assert (
        generate_external_requirement_id("Docker Desktop", "https://www.docker.com/")
        == "ext_docker_desktop"
    )
    assert (
        generate_external_requirement_id("Python 3.10+", "https://www.python.org/")
        == "ext_python_3_10"
    )
    assert (
        generate_external_requirement_id(
            "Spotify Premium and a free developer client ID",
            "https://developer.spotify.com/dashboard",
        )
        == "ext_spotify_premium_and_a_free_developer_client_id"
    )
    assert (
        generate_external_requirement_id(None, "https://vb-audio.com/Cable/")
        == "ext_vb_audio_com_cable"
    )
    assert generate_external_requirement_id("", "", index=4) == "ext_req_4"
