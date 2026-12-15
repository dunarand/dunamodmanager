"""Unit tests for dictionary deep merge and sparse delta diff utilities."""

from dunamodmanager.core.utils.dict_overlay import (
    clean_empty_structures,
    deep_merge,
    sparse_delta_diff,
)


def test_deep_merge_scalars() -> None:
    base = {"a": 1, "b": "hello", "c": True}
    overlay = {"b": "world", "d": 42}
    merged = deep_merge(base, overlay)
    assert merged == {"a": 1, "b": "world", "c": True, "d": 42}


def test_deep_merge_nested_dicts() -> None:
    base = {"config": {"retries": 3, "timeout": 30}, "enabled": True}
    overlay = {"config": {"timeout": 60, "debug": True}}
    merged = deep_merge(base, overlay)
    assert merged == {
        "config": {"retries": 3, "timeout": 60, "debug": True},
        "enabled": True,
    }


def test_deep_merge_lists_replace() -> None:
    base = {"items": [1, 2, 3], "tags": ["a", "b"]}
    overlay = {"items": [4, 5]}
    merged = deep_merge(base, overlay)
    assert merged == {"items": [4, 5], "tags": ["a", "b"]}


def test_deep_merge_immutability() -> None:
    base = {"nested": {"count": 1}}
    overlay = {"nested": {"count": 2}}
    merged = deep_merge(base, overlay)
    assert base["nested"]["count"] == 1
    assert overlay["nested"]["count"] == 2
    assert merged["nested"]["count"] == 2


def test_sparse_delta_diff_identical() -> None:
    base = {"a": 1, "b": {"c": 2, "d": [1, 2]}}
    current = {"a": 1, "b": {"c": 2, "d": [1, 2]}}
    delta = sparse_delta_diff(base, current)
    assert delta == {}


def test_sparse_delta_diff_nested_changes() -> None:
    base = {
        "deployment_root": None,
        "steam_app_id": "1091500",
        "nested": {"key1": "val1", "key2": "val2"},
    }
    current = {
        "deployment_root": "/custom/path",
        "steam_app_id": "1091500",
        "nested": {"key1": "val1", "key2": "modified"},
    }
    delta = sparse_delta_diff(base, current)
    assert delta == {
        "deployment_root": "/custom/path",
        "nested": {"key2": "modified"},
    }


def test_sparse_delta_diff_new_keys() -> None:
    base = {"a": 1}
    current = {"a": 1, "custom_field": "test_value"}
    delta = sparse_delta_diff(base, current)
    assert delta == {"custom_field": "test_value"}


def test_clean_empty_structures() -> None:
    d = {"a": 1, "b": {}, "c": {"d": {}, "e": 2}}
    cleaned = clean_empty_structures(d)
    assert cleaned == {"a": 1, "c": {"e": 2}}
