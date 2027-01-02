"""Unit tests for internationalization (i18n) translation engine."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dunamodmanager.core import i18n
from dunamodmanager.core.i18n import (
    I18nManager,
    get_locale,
    safe_markup_escape,
    set_locale,
    t,
    translate,
    translate_markup,
    translate_plural,
)
from dunamodmanager.core.i18n.plurals import get_plural_category


@pytest.mark.parametrize(
    ("locale", "expected_at_zero"),
    [("pt-BR", "one"), ("pt_BR", "one"), ("pt", "other"), ("pt-PT", "other")],
)
def test_portuguese_plural_rules(locale: str, expected_at_zero: str) -> None:
    assert get_plural_category(locale, 0) == expected_at_zero
    assert get_plural_category(locale, 1) == "one"
    assert get_plural_category(locale, 2) == "other"


@pytest.fixture
def custom_i18n(tmp_path: Path) -> I18nManager:
    """Create an I18nManager with controlled JSON translation catalogs."""
    translations_dir = tmp_path / "translations"
    translations_dir.mkdir(parents=True, exist_ok=True)

    en_catalog = {
        "ui": {
            "common": {
                "ok": "OK",
                "cancel": "Cancel",
                "welcome_user": "Welcome, {username}!",
                "item_count": {
                    "zero": "No items found",
                    "one": "1 item found",
                    "other": "{count} items found",
                },
                "markup_msg": "Found <code>{path}</code> with {status}",
                "broken_markup": "Broken <b>{text}</b",
            },
            "only_in_en": "English Exclusive",
        }
    }

    de_catalog = {
        "ui": {
            "common": {
                "ok": "Bestätigen",
                "welcome_user": "Willkommen, {username}!",
                "item_count": {
                    "zero": "Keine Elemente gefunden",
                    "one": "1 Element gefunden",
                    "other": "{count} Elemente gefunden",
                },
            }
        }
    }

    ru_catalog = {
        "ui": {
            "common": {
                "item_count": {
                    "one": "{count} файл",
                    "few": "{count} файла",
                    "many": "{count} файлов",
                    "other": "{count} файла",
                }
            }
        }
    }

    (translations_dir / "en-US.json").write_text(json.dumps(en_catalog), encoding="utf-8")
    (translations_dir / "de-DE.json").write_text(json.dumps(de_catalog), encoding="utf-8")
    (translations_dir / "ru-RU.json").write_text(json.dumps(ru_catalog), encoding="utf-8")

    return I18nManager(translations_dir=translations_dir, default_locale="en-US")


def test_locale_switching(custom_i18n: I18nManager) -> None:
    """Verify switching locales returns appropriate language strings."""
    assert custom_i18n.translate("ui.common.ok") == "OK"

    custom_i18n.set_locale("de-DE")
    assert custom_i18n.get_locale() == "de-DE"
    assert custom_i18n.translate("ui.common.ok") == "Bestätigen"


def test_fallback_chain(custom_i18n: I18nManager) -> None:
    """Verify fallback hierarchy: active locale -> en-US -> default arg -> key."""
    custom_i18n.set_locale("de-DE")

    # 1. Missing in de-DE, falls back to en-US
    assert custom_i18n.translate("ui.common.cancel") == "Cancel"
    assert custom_i18n.translate("ui.only_in_en") == "English Exclusive"

    # 2. Missing in both, falls back to default argument
    assert custom_i18n.translate("ui.nonexistent", default="Fallback Value") == "Fallback Value"

    # 3. Missing in both, no default argument -> returns key string itself
    assert custom_i18n.translate("ui.missing.key") == "ui.missing.key"


def test_plugin_catalogs_use_the_app_locale_and_fall_back_per_key(
    custom_i18n: I18nManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_catalogs = custom_i18n.translations_dir / "game_plugins"
    plugin_catalogs.mkdir()
    (plugin_catalogs / "en-US.json").write_text(
        json.dumps({"ui": {"plugin": {"title": "Inspect", "hint": "Inspect {path}"}}}),
        encoding="utf-8",
    )
    (plugin_catalogs / "de-DE.json").write_text(
        json.dumps({"ui": {"plugin": {"title": "Überprüfen"}}}),
        encoding="utf-8",
    )
    (plugin_catalogs / "ru-RU.json").write_text("{", encoding="utf-8")
    (plugin_catalogs / "fr-FR.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(i18n, "_default_manager", custom_i18n)

    assert i18n.translate_config_text("i18n:ui.plugin.title") == "Inspect"
    set_locale("de-DE")
    assert translate("ui.common.ok") == "Bestätigen"
    assert i18n.translate_config_text("i18n:ui.plugin.title") == "Überprüfen"
    assert translate("ui.plugin.hint", path="example.txt") == "Inspect example.txt"
    literal = "Custom title with an i18n:ui.plugin.title example"
    assert i18n.translate_config_text(literal) == literal

    set_locale("ru-RU")
    assert translate("ui.plugin.title") == "Inspect"
    assert translate_plural("ui.common.item_count", 2) == "2 файла"
    assert "fr-FR" not in i18n.get_available_locales()


def test_parameter_interpolation(custom_i18n: I18nManager) -> None:
    """Verify keyword interpolation and defensive recovery on formatting errors."""
    # Happy path
    assert custom_i18n.translate("ui.common.welcome_user", username="Alice") == "Welcome, Alice!"

    # Missing parameter should return unformatted template without crashing
    assert custom_i18n.translate("ui.common.welcome_user") == "Welcome, {username}!"


def test_pluralization(custom_i18n: I18nManager) -> None:
    """Verify plural forms: zero, one, few, many, other with CLDR evaluation."""
    # Germanic / English
    assert custom_i18n.translate_plural("ui.common.item_count", count=0) == "No items found"
    assert custom_i18n.translate_plural("ui.common.item_count", count=1) == "1 item found"
    assert custom_i18n.translate_plural("ui.common.item_count", count=42) == "42 items found"
    assert custom_i18n.translate("ui.common.item_count", count=5) == "5 items found"

    # German
    custom_i18n.set_locale("de-DE")
    assert (
        custom_i18n.translate_plural("ui.common.item_count", count=0) == "Keine Elemente gefunden"
    )
    assert custom_i18n.translate_plural("ui.common.item_count", count=1) == "1 Element gefunden"
    assert custom_i18n.translate_plural("ui.common.item_count", count=10) == "10 Elemente gefunden"

    # Slavic / Russian (CLDR one, few, many)
    custom_i18n.set_locale("ru-RU")
    assert custom_i18n.translate_plural("ui.common.item_count", count=1) == "1 файл"
    assert custom_i18n.translate_plural("ui.common.item_count", count=2) == "2 файла"
    assert custom_i18n.translate_plural("ui.common.item_count", count=5) == "5 файлов"
    assert custom_i18n.translate_plural("ui.common.item_count", count=21) == "21 файл"
    assert custom_i18n.translate_plural("ui.common.item_count", count=22) == "22 файла"
    assert custom_i18n.translate_plural("ui.common.item_count", count=25) == "25 файлов"


def test_translate_markup(custom_i18n: I18nManager) -> None:
    """Verify Pango XML escaping, <code> to <tt> conversion, and crash guard."""
    # Raw message has <code>{path}</code> with {status}
    res = translate_markup(
        "ui.common.markup_msg",
        manager=custom_i18n,
        path="/home/user/Mods & Games/<test>",
        status="Ready & Enabled",
    )

    # <code> should be converted to <tt>
    assert "<tt>" in res
    assert "<code>" not in res
    assert "</tt>" in res
    assert "</code>" not in res

    # Variables should be XML/Pango escaped
    assert "&amp;" in res
    assert "&lt;test&gt;" in res
    assert "Ready &amp; Enabled" in res

    # Broken XML markup in translation should safely fall back without crashing
    broken_res = translate_markup(
        "ui.common.broken_markup",
        manager=custom_i18n,
        text="Sample & Test",
    )
    assert "Broken" in broken_res
    assert "&amp;" in broken_res


def test_safe_markup_escape() -> None:
    """Verify safe_markup_escape helper correctly encodes XML special chars."""
    assert safe_markup_escape(None) == ""
    assert safe_markup_escape("Tom & Jerry") == "Tom &amp; Jerry"
    assert (
        safe_markup_escape("<script>alert('x')</script>")
        == "&lt;script&gt;alert(&apos;x&apos;)&lt;/script&gt;"
    )
    assert safe_markup_escape(123) == "123"


def test_concurrency_thread_safety(custom_i18n: I18nManager) -> None:
    """Verify thread safety under concurrent reads and locale mutations."""
    errors: list[Exception] = []

    def worker(thread_id: int) -> None:
        try:
            for _ in range(50):
                target = "de-DE" if thread_id % 2 == 0 else "en-US"
                custom_i18n.set_locale(target)
                val = custom_i18n.translate("ui.common.ok")
                assert val in ("OK", "Bestätigen")
                # Test format
                msg = custom_i18n.translate("ui.common.welcome_user", username=f"User{thread_id}")
                assert f"User{thread_id}" in msg
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [pool.submit(worker, i) for i in range(10)]
        for f in futures:
            f.result()

    assert not errors


def test_global_convenience_aliases() -> None:
    """Verify module-level exported helpers bound to the default singleton."""
    assert translate == t
    prev = get_locale()
    try:
        set_locale("en-US")
        assert get_locale() == "en-US"
        # Test basic resolution from canonical en-US.json
        assert translate("ui.common.ok") == "OK"
        assert translate("ui.common.cancel") == "Cancel"
        # Test translate_plural with positional count, keyword count, and redundant count
        assert (
            translate_plural("ui.controllers.mod_actions.lifecycle.disabled_count", 5)
            == "Disabled 5 mods"
        )
        assert (
            translate_plural("ui.controllers.mod_actions.lifecycle.disabled_count", count=5)
            == "Disabled 5 mods"
        )
        assert (
            translate_plural("ui.controllers.mod_actions.lifecycle.disabled_count", 5, count=5)
            == "Disabled 5 mods"
        )
    finally:
        set_locale(prev)


def test_get_locale_display_name() -> None:
    """Verify get_locale_display_name returns human-readable native language names."""
    from dunamodmanager.core.i18n import get_locale_display_name

    assert get_locale_display_name("en-US") == "English (US)"
    assert get_locale_display_name("unknown-LOC") == "unknown-LOC"


def test_invalid_localized_entries_fall_back_individually(custom_i18n: I18nManager) -> None:
    path = custom_i18n.translations_dir / "de-DE.json"
    data = json.loads(path.read_text())
    data["ui"]["common"].update(
        welcome_user="{username.upper}", item_count={"one": "Eins"}, cancel="<b>Abbrechen</b>"
    )
    path.write_text(json.dumps(data))
    custom_i18n.set_locale("de-DE")
    assert custom_i18n.translate("ui.common.welcome_user", username="Test") == "Welcome, Test!"
    assert custom_i18n.translate_plural("ui.common.item_count", 2) == "2 items found"
    assert custom_i18n.translate("ui.common.cancel") == "Cancel"
    assert custom_i18n.translate("ui.common.ok") == "Bestätigen"


def test_core_translation_does_not_eagerly_load_plugin_owner_catalogs(tmp_path: Path) -> None:
    """Looking up a core UI key leaves legacy plugin owner catalogs unloaded until referenced."""
    translations_dir = tmp_path / "translations"
    translations_dir.mkdir()
    (translations_dir / "en-US.json").write_text(
        json.dumps({"ui": {"common": {"ok": "OK"}}}),
        encoding="utf-8",
    )
    metadata_dir = translations_dir / ".metadata"
    metadata_dir.mkdir()
    (metadata_dir / "aliases.json").write_text(
        json.dumps({"legacy.sample.key": {"owner": "plugin:sample_game", "key": "greeting"}}),
        encoding="utf-8",
    )
    owner_dir = tmp_path / "configs" / "plugins" / "sample_game" / "translations"
    owner_dir.mkdir(parents=True)
    (owner_dir / "en-US.json").write_text(
        json.dumps({"greeting": "Hello from plugin"}),
        encoding="utf-8",
    )

    mgr = I18nManager(translations_dir=translations_dir)
    assert mgr.translate("ui.common.ok") == "OK"
    assert mgr._owners == {}

    assert mgr.translate("legacy.sample.key") == "Hello from plugin"
    assert len(mgr._owners) == 1
