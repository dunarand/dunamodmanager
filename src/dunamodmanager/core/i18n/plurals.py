"""CLDR-compatible pluralization rules for internationalization (i18n)."""

from collections.abc import Callable
from typing import Final

# Plural categories defined by the Unicode Common Locale Data Repository (CLDR)
CATEGORY_ZERO: Final[str] = "zero"
CATEGORY_ONE: Final[str] = "one"
CATEGORY_TWO: Final[str] = "two"
CATEGORY_FEW: Final[str] = "few"
CATEGORY_MANY: Final[str] = "many"
CATEGORY_OTHER: Final[str] = "other"

PluralRuleFunc = Callable[[int | float], str]


def _rule_other(_n: int | float) -> str:
    """East Asian and other languages with no grammatical plurals (zh, ja, ko, vi, etc.)."""
    return CATEGORY_OTHER


def _rule_one_other(n: int | float) -> str:
    """Germanic and standard languages: 1 is 'one', everything else is 'other'."""
    return CATEGORY_ONE if n == 1 else CATEGORY_OTHER


def _rule_french(n: int | float) -> str:
    """French and Brazilian Portuguese: 0 and 1 are 'one', everything else is 'other'."""
    return CATEGORY_ONE if 0 <= n <= 1 else CATEGORY_OTHER


def _rule_slavic_east(n: int | float) -> str:
    """East Slavic (Russian, Ukrainian, Belarusian)."""
    if isinstance(n, float) and not n.is_integer():
        return CATEGORY_OTHER

    int_n = abs(int(n))
    mod10 = int_n % 10
    mod100 = int_n % 100

    if mod10 == 1 and mod100 != 11:
        return CATEGORY_ONE
    if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
        return CATEGORY_FEW
    if mod10 == 0 or 5 <= mod10 <= 9 or 11 <= mod100 <= 14:
        return CATEGORY_MANY
    return CATEGORY_OTHER


def _rule_polish(n: int | float) -> str:
    """West Slavic (Polish)."""
    if isinstance(n, float) and not n.is_integer():
        return CATEGORY_OTHER

    int_n = abs(int(n))
    if int_n == 1:
        return CATEGORY_ONE

    mod10 = int_n % 10
    mod100 = int_n % 100

    if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
        return CATEGORY_FEW
    return CATEGORY_MANY


def _rule_czech(n: int | float) -> str:
    """West Slavic (Czech, Slovak)."""
    if isinstance(n, float) and not n.is_integer():
        return CATEGORY_OTHER

    int_n = abs(int(n))
    if int_n == 1:
        return CATEGORY_ONE
    if 2 <= int_n <= 4:
        return CATEGORY_FEW
    return CATEGORY_OTHER


def _rule_arabic(n: int | float) -> str:
    """Arabic: 6 distinct plural forms (zero, one, two, few, many, other)."""
    if isinstance(n, float) and not n.is_integer():
        return CATEGORY_OTHER

    int_n = abs(int(n))
    if int_n == 0:
        return CATEGORY_ZERO
    if int_n == 1:
        return CATEGORY_ONE
    if int_n == 2:
        return CATEGORY_TWO

    mod100 = int_n % 100
    if 3 <= mod100 <= 10:
        return CATEGORY_FEW
    if 11 <= mod100 <= 99:
        return CATEGORY_MANY
    return CATEGORY_OTHER


_LANGUAGE_RULES: dict[str, PluralRuleFunc] = {
    # Germanic & standard single/plural
    "en": _rule_one_other,
    "de": _rule_one_other,
    "nl": _rule_one_other,
    "sv": _rule_one_other,
    "da": _rule_one_other,
    "no": _rule_one_other,
    "nb": _rule_one_other,
    "nn": _rule_one_other,
    "fi": _rule_one_other,
    "es": _rule_one_other,
    "it": _rule_one_other,
    "pt": _rule_one_other,
    # French & variants
    "fr": _rule_french,
    "pt-br": _rule_french,
    # Slavic
    "ru": _rule_slavic_east,
    "uk": _rule_slavic_east,
    "be": _rule_slavic_east,
    "pl": _rule_polish,
    "cs": _rule_czech,
    "sk": _rule_czech,
    # Semitic
    "ar": _rule_arabic,
    # East Asian / No plurals
    "zh": _rule_other,
    "ja": _rule_other,
    "ko": _rule_other,
    "vi": _rule_other,
    "th": _rule_other,
    "tr": _rule_one_other,
}


def get_plural_category(locale_code: str, count: int | float) -> str:
    """Evaluates the CLDR plural category for the given locale and numerical count.

    Args:
        locale_code: Locale identifier (e.g. 'en-US', 'fr_FR', 'ru', 'de-DE').
        count: The numeric count being localized.

    Returns:
        One of 'zero', 'one', 'two', 'few', 'many', or 'other'.
    """
    normalized = locale_code.replace("_", "-").lower()
    language = normalized.split("-", 1)[0]
    rule_func = _LANGUAGE_RULES.get(normalized) or _LANGUAGE_RULES.get(language, _rule_one_other)
    return rule_func(count)
