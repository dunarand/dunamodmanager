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
        ("fr", 1, CATEGORY_ONE),
        ("fr", 1.0, CATEGORY_ONE),
        ("fr", 2, CATEGORY_OTHER),
        ("fr", 5, CATEGORY_OTHER),
        ("fr", -1, CATEGORY_OTHER),
        ("fr", 1.5, CATEGORY_OTHER),
        ("fr_FR", 0, CATEGORY_ONE),
        ("fr-CA", 1, CATEGORY_ONE),
        ("fr_BE", 10, CATEGORY_OTHER),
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
        ("ru", 31, CATEGORY_ONE),
        ("ru", 101, CATEGORY_ONE),
        ("ru", -1, CATEGORY_ONE),
        ("uk", 1, CATEGORY_ONE),
        ("uk", 21, CATEGORY_ONE),
        ("be", 101, CATEGORY_ONE),
        # few (2 <= mod10 <= 4, not 12..14)
        ("ru", 2, CATEGORY_FEW),
        ("ru", 3, CATEGORY_FEW),
        ("ru", 4, CATEGORY_FEW),
        ("ru", 22, CATEGORY_FEW),
        ("ru", 24, CATEGORY_FEW),
        ("ru", 102, CATEGORY_FEW),
        ("uk", 2, CATEGORY_FEW),
        ("uk", 23, CATEGORY_FEW),
        # many (mod10=0 or 5..9 or 11..14)
        ("ru", 0, CATEGORY_MANY),
        ("ru", 5, CATEGORY_MANY),
        ("ru", 9, CATEGORY_MANY),
        ("ru", 10, CATEGORY_MANY),
        ("ru", 11, CATEGORY_MANY),
        ("ru", 12, CATEGORY_MANY),
        ("ru", 13, CATEGORY_MANY),
        ("ru", 14, CATEGORY_MANY),
        ("ru", 15, CATEGORY_MANY),
        ("ru", 20, CATEGORY_MANY),
        ("ru", 25, CATEGORY_MANY),
        ("ru", 111, CATEGORY_MANY),
        ("ru", 112, CATEGORY_MANY),
        ("ru", 114, CATEGORY_MANY),
        ("uk", 11, CATEGORY_MANY),
        ("uk", 14, CATEGORY_MANY),
        # Non-integer floats return 'other'
        ("ru", 1.5, CATEGORY_OTHER),
        ("ru", 0.1, CATEGORY_OTHER),
        ("uk", 2.2, CATEGORY_OTHER),
        # Integer floats evaluate by integer rules
        ("ru", 1.0, CATEGORY_ONE),
        ("ru", 2.0, CATEGORY_FEW),
        ("ru", 5.0, CATEGORY_MANY),
    ],
)
def test_plural_category_east_slavic(locale: str, count: int | float, expected: str) -> None:
    """East Slavic family (ru, uk, be) follows mod10/mod100 boundaries and float handling."""
    assert get_plural_category(locale, count) == expected


@pytest.mark.parametrize(
    ("locale", "count", "expected"),
    [
        # Polish: only 1 is 'one' (21 is many!)
        ("pl", 1, CATEGORY_ONE),
        ("pl", -1, CATEGORY_ONE),
        ("pl", 1.0, CATEGORY_ONE),
        # few: 2..4 mod 10, except 12..14
        ("pl", 2, CATEGORY_FEW),
        ("pl", 3, CATEGORY_FEW),
        ("pl", 4, CATEGORY_FEW),
        ("pl", 22, CATEGORY_FEW),
        ("pl", 24, CATEGORY_FEW),
        ("pl", 102, CATEGORY_FEW),
        # many: 0, 5..9, 10..21, 25..31, 112..114
        ("pl", 0, CATEGORY_MANY),
        ("pl", 5, CATEGORY_MANY),
        ("pl", 11, CATEGORY_MANY),
        ("pl", 12, CATEGORY_MANY),
        ("pl", 14, CATEGORY_MANY),
        ("pl", 21, CATEGORY_MANY),
        ("pl", 25, CATEGORY_MANY),
        ("pl", 100, CATEGORY_MANY),
        ("pl", 112, CATEGORY_MANY),
        # Non-integer floats
        ("pl", 1.5, CATEGORY_OTHER),
        ("pl", 2.2, CATEGORY_OTHER),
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
        ("cs", -1, CATEGORY_ONE),
        ("cs", 1.0, CATEGORY_ONE),
        ("cs", 2, CATEGORY_FEW),
        ("cs", 3, CATEGORY_FEW),
        ("cs", 4, CATEGORY_FEW),
        ("cs", -3, CATEGORY_FEW),
        ("sk", 1, CATEGORY_ONE),
        ("sk", 2, CATEGORY_FEW),
        ("sk", 4, CATEGORY_FEW),
        # all others are 'other'
        ("cs", 0, CATEGORY_OTHER),
        ("cs", 5, CATEGORY_OTHER),
        ("cs", 11, CATEGORY_OTHER),
        ("cs", 21, CATEGORY_OTHER),
        ("cs", 22, CATEGORY_OTHER),
        ("cs", 100, CATEGORY_OTHER),
        ("sk", 0, CATEGORY_OTHER),
        ("sk", 5, CATEGORY_OTHER),
        ("sk", 22, CATEGORY_OTHER),
        # Floats
        ("cs", 1.5, CATEGORY_OTHER),
        ("sk", 2.5, CATEGORY_OTHER),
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
        ("ar", -0, CATEGORY_ZERO),
        ("ar", 1, CATEGORY_ONE),
        ("ar", -1, CATEGORY_ONE),
        ("ar", 1.0, CATEGORY_ONE),
        ("ar", 2, CATEGORY_TWO),
        ("ar", -2, CATEGORY_TWO),
        ("ar", 2.0, CATEGORY_TWO),
        # few: mod100 in 3..10
        ("ar", 3, CATEGORY_FEW),
        ("ar", 10, CATEGORY_FEW),
        ("ar", 103, CATEGORY_FEW),
        ("ar", 110, CATEGORY_FEW),
        # many: mod100 in 11..99
        ("ar", 11, CATEGORY_MANY),
        ("ar", 25, CATEGORY_MANY),
        ("ar", 99, CATEGORY_MANY),
        ("ar", 111, CATEGORY_MANY),
        ("ar", 199, CATEGORY_MANY),
        # other: 100, 101, 102, 200, 1000
        ("ar", 100, CATEGORY_OTHER),
        ("ar", 101, CATEGORY_OTHER),
        ("ar", 102, CATEGORY_OTHER),
        ("ar", 200, CATEGORY_OTHER),
        ("ar", 1000, CATEGORY_OTHER),
        # Non-integer float
        ("ar", 1.5, CATEGORY_OTHER),
        ("ar", 2.5, CATEGORY_OTHER),
    ],
)
def test_plural_category_arabic(locale: str, count: int | float, expected: str) -> None:
    """Arabic family correctly resolves 6 CLDR plural categories across boundary values."""
    assert get_plural_category(locale, count) == expected


@pytest.mark.parametrize(
    ("locale", "count", "expected"),
    [
        # East Asian: always 'other'
        ("zh", 0, CATEGORY_OTHER),
        ("zh", 1, CATEGORY_OTHER),
        ("zh-CN", 2, CATEGORY_OTHER),
        ("ja", 1, CATEGORY_OTHER),
        ("ja_JP", 10, CATEGORY_OTHER),
        ("ko", 1, CATEGORY_OTHER),
        ("vi", 1, CATEGORY_OTHER),
        ("th", 1, CATEGORY_OTHER),
        # Germanic / English: 1 is 'one', else 'other'
        ("en", 1, CATEGORY_ONE),
        ("en-US", 1, CATEGORY_ONE),
        ("en", 0, CATEGORY_OTHER),
        ("en", 2, CATEGORY_OTHER),
        ("en", 5, CATEGORY_OTHER),
        ("de", 1, CATEGORY_ONE),
        ("de", 0, CATEGORY_OTHER),
        ("es", 1, CATEGORY_ONE),
        ("es", 3, CATEGORY_OTHER),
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
