"""Unit tests for CLDR pluralization rule evaluation across language families."""

from __future__ import annotations

import pytest

from dunamodmanager.core.i18n.plurals import (
    CATEGORY_FEW,
    CATEGORY_MANY,
    CATEGORY_ONE,
    CATEGORY_OTHER,
    CATEGORY_TWO,
    CATEGORY_ZERO,
    get_plural_category,
)


@pytest.mark.parametrize(
    ("locale", "count", "expected"),
    [
        # French rule: 0 and 1 are 'one', everything else 'other'
        ("fr", 0, CATEGORY_ONE),
        ("fr", 0.5, CATEGORY_ONE),
        ("fr", 2, CATEGORY_OTHER),
        ("fr", -1, CATEGORY_OTHER),
        ("fr_FR", 1, CATEGORY_ONE),
        ("pt-BR", 0, CATEGORY_ONE),
    ],
)
def test_plural_category_french(locale: str, count: int | float, expected: str) -> None:
    """French family maps [0, 1] to one and all other values to other."""
    assert get_plural_category(locale, count) == expected


@pytest.mark.parametrize(
    ("locale", "count", "expected"),
    [
        # Russian / Ukrainian / Belarusian: one (mod10=1, mod100!=11)
        ("ru", 1, CATEGORY_ONE),
        ("ru", 21, CATEGORY_ONE),
        ("be", 101, CATEGORY_ONE),
        # few (2 <= mod10 <= 4, not 12..14)
        ("ru", 2, CATEGORY_FEW),
        ("uk", 2, CATEGORY_FEW),
        # many (mod10=0 or 5..9 or 11..14)
        ("ru", 0, CATEGORY_MANY),
        ("ru", 11, CATEGORY_MANY),
        ("ru", 12, CATEGORY_MANY),
        # Non-integer floats return 'other'; integer floats follow integer rules
        ("ru", 1.5, CATEGORY_OTHER),
        ("ru", 2.0, CATEGORY_FEW),
    ],
)
def test_plural_category_east_slavic(locale: str, count: int | float, expected: str) -> None:
    """East Slavic family (ru, uk, be) follows mod10/mod100 boundaries and float handling."""
    assert get_plural_category(locale, count) == expected


@pytest.mark.parametrize(
    ("locale", "count", "expected"),
    [
        # Polish: only 1 is 'one' (21 is many)
        ("pl", 1, CATEGORY_ONE),
        ("pl", 21, CATEGORY_MANY),
        # few: 2..4 mod 10, except 12..14
        ("pl", 2, CATEGORY_FEW),
        ("pl", 12, CATEGORY_MANY),
        ("pl", 0, CATEGORY_MANY),
        ("pl", 1.5, CATEGORY_OTHER),
    ],
)
def test_plural_category_polish(locale: str, count: int | float, expected: str) -> None:
    """Polish family maps 1 to one, mod10 [2..4] (excluding 12..14) to few, else many."""
    assert get_plural_category(locale, count) == expected


@pytest.mark.parametrize(
    ("locale", "count", "expected"),
    [
        # Czech and Slovak: 1 is 'one', 2..4 is 'few', all else is 'other'
        ("cs", 1, CATEGORY_ONE),
        ("cs", 2, CATEGORY_FEW),
        ("sk", 4, CATEGORY_FEW),
        ("cs", 5, CATEGORY_OTHER),
        ("cs", 1.5, CATEGORY_OTHER),
    ],
)
def test_plural_category_czech_slovak(locale: str, count: int | float, expected: str) -> None:
    """Czech / Slovak family maps 1 to one, 2..4 to few, and all others to other."""
    assert get_plural_category(locale, count) == expected


@pytest.mark.parametrize(
    ("locale", "count", "expected"),
    [
        # Arabic: zero, one, two, few (mod100 3..10), many (mod100 11..99), other
        ("ar", 0, CATEGORY_ZERO),
        ("ar", 1, CATEGORY_ONE),
        ("ar", 2, CATEGORY_TWO),
        ("ar", 3, CATEGORY_FEW),
        ("ar", 11, CATEGORY_MANY),
        ("ar", 100, CATEGORY_OTHER),
        ("ar", 1.5, CATEGORY_OTHER),
    ],
)
def test_plural_category_arabic(locale: str, count: int | float, expected: str) -> None:
    """Arabic family correctly resolves 6 CLDR plural categories across boundary values."""
    assert get_plural_category(locale, count) == expected


@pytest.mark.parametrize(
    ("locale", "count", "expected"),
    [
        # East Asian: always 'other'
        ("zh-CN", 1, CATEGORY_OTHER),
        ("ja", 1, CATEGORY_OTHER),
        ("ko", 1, CATEGORY_OTHER),
        ("vi", 1, CATEGORY_OTHER),
        ("th", 1, CATEGORY_OTHER),
        # Germanic / standard single-plural: 1 is 'one', else 'other'
        ("en-US", 1, CATEGORY_ONE),
        ("pt", 0, CATEGORY_OTHER),
        # Unrecognized locale defaults to one_other
        ("unknown_locale", 1, CATEGORY_ONE),
        ("unknown_locale", 2, CATEGORY_OTHER),
    ],
)
def test_plural_category_other_and_fallback_locales(
    locale: str, count: int | float, expected: str
) -> None:
    """East Asian languages return other; Germanic and unknown locales use one/other fallback."""
    assert get_plural_category(locale, count) == expected
