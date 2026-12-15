from types import SimpleNamespace

from dunamodmanager.core.models.enums import ModTier
from dunamodmanager.core.utils.search import score_search_match


def test_score_search_match_exact_provider_id():
    """Exact provider mod IDs match with highest score."""
    item = {
        "mod_uid": "1397d482-b207-4df1-bed5-f16dd4492018",
        "provider_mod_id": "200",
        "title": "Synthetic Item",
    }
    assert score_search_match(item, "200") == 2000.0
    assert score_search_match(item, "#200") == 2000.0

    # Namespace / package provider ID (e.g. GitHub or Thunderstore)
    pkg_item = {
        "mod_uid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "provider_mod_id": "author/package",
        "title": "Community Package",
    }
    assert score_search_match(pkg_item, "author/package") == 2000.0


def test_score_search_match_exact_library_uuid():
    """Exact library UUID identities match with highest score."""
    uid = "1397d482-b207-4df1-bed5-f16dd4492018"
    item = {
        "mod_uid": uid,
        "provider_mod_id": "200",
        "title": "Synthetic Item",
    }
    assert score_search_match(item, uid) == 2000.0


def test_score_search_match_partial_uuid():
    """Partial UUID matching according to established contract for non-numeric queries."""
    uid = "1397d482-b207-4df1-bed5-f16dd4492018"
    item = {
        "mod_uid": uid,
        "provider_mod_id": "200",
        "title": "Synthetic Item",
    }
    # 8-character hex prefix
    assert score_search_match(item, "1397d482") > 0.0
    # Hyphenated prefix segment
    assert score_search_match(item, "1397d482-b207") > 0.0
    # Non-numeric internal chunk
    assert score_search_match(item, "b207") > 0.0
    assert score_search_match(item, "bed5") > 0.0


def test_score_search_match_numeric_query_inside_uuid_rejected():
    """Numeric queries absent from provider ID do not match partial UUID substrings."""
    uid = "1397d482-b207-4df1-bed5-f16dd4492018"
    item = {
        "mod_uid": uid,
        "provider_mod_id": "200",
        "title": "Synthetic Item",
    }
    # Sanity check: UUID contains substrings "201" and "2018"
    assert "201" in uid
    assert "2018" in uid

    # Numeric queries absent from provider ID ("200") must return 0
    assert score_search_match(item, "201") == 0.0
    assert score_search_match(item, "#201") == 0.0
    assert score_search_match(item, "2018") == 0.0


def test_score_search_match_numeric_query_in_title_or_provider_id():
    """Numeric queries match when present in title or as provider ID partial."""
    # Item with number in title
    title_item = {
        "mod_uid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "provider_mod_id": "200",
        "title": "Vault 201 Overhaul",
    }
    assert score_search_match(title_item, "201") > 0.0

    # Partial provider ID matching
    partial_provider_item = {
        "mod_uid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "provider_mod_id": "2005",
        "title": "Synthetic Item",
    }
    assert score_search_match(partial_provider_item, "200") > 0.0


def test_score_search_match_object_polymorphism():
    """score_search_match accepts both dictionaries and objects with attributes."""
    uid = "1397d482-b207-4df1-bed5-f16dd4492018"
    obj = SimpleNamespace(
        mod_uid=uid,
        provider_mod_id="200",
        title="Synthetic Item",
        author="AuthorName",
        status="enabled",
        tier=ModTier.ENGINE,
        is_extender=True,
        is_framework=False,
    )
    assert score_search_match(obj, "200") == 2000.0
    assert score_search_match(obj, uid) == 2000.0
    assert score_search_match(obj, "1397d482") > 0.0
    assert score_search_match(obj, "201") == 0.0
    assert score_search_match(obj, "AuthorName") > 0.0


def test_score_search_match_empty_and_whitespace():
    """Empty or whitespace queries return 0.0."""
    item = {
        "mod_uid": "1397d482-b207-4df1-bed5-f16dd4492018",
        "provider_mod_id": "200",
        "title": "Synthetic Item",
    }
    assert score_search_match(item, "") == 0.0
    assert score_search_match(item, "   ") == 0.0
    assert score_search_match(item, "#") == 0.0
