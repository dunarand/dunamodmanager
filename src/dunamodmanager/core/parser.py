"""Lightweight filename parsing and game-domain helpers."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from dunamodmanager.core.constants.archive import (
    MOD_PACKAGE_EXTENSIONS,
    TEMP_DOWNLOAD_SUFFIXES,
)
from dunamodmanager.core.game_domain import (
    _cached_get_game_domain as _cached_get_game_domain,
)
from dunamodmanager.core.game_domain import (
    clear_game_domain_cache as clear_game_domain_cache,
)
from dunamodmanager.core.game_domain import (
    get_game_domain as get_game_domain,
)
from dunamodmanager.core.game_domain import (
    get_game_name as get_game_name,
)
from dunamodmanager.core.game_domain import (
    is_version_strictly_newer as is_version_strictly_newer,
)
from dunamodmanager.core.game_domain import (
    parse_version as parse_version,
)


def is_unavailable_mod_description(description: str | None) -> bool:
    return bool(
        description
        and description.startswith(
            ("Unavailable on Nexus Mods", "Unavailable on GitHub", "Unavailable on Thunderstore")
        )
    )


__all__ = [
    "extract_mod_info",
    "get_game_domain",
    "get_game_name",
    "is_unavailable_mod_description",
    "is_version_strictly_newer",
    "parse_version",
]


logger = logging.getLogger(__name__)


def extract_mod_info(filename: str) -> dict | None:
    """Extract Nexus Mods Name, ID, Version, and Timestamp from filenames."""
    lower_name = filename.lower()
    if not lower_name.endswith(MOD_PACKAGE_EXTENSIONS) or lower_name.endswith(
        TEMP_DOWNLOAD_SUFFIXES
    ):
        return None

    # 1. Modern format: <Name> <ModID> <Version> <Date> <Hash>.ext
    modern_match = re.search(
        r"^(.+?)\s+(\d+)\s+([\w\.-]+)\s+(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}Z)\s+"
        r"[a-zA-Z0-9]+\.\w+$",
        filename,
    )
    if modern_match:
        try:
            dt = datetime.strptime(modern_match.group(4), "%Y-%m-%dT%H-%MZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError as err:
            logger.debug("Invalid timestamp in archive filename %r: %s", filename, err)
            return None
        return {
            "name": modern_match.group(1),
            "provider_mod_id": modern_match.group(2),
            "raw_version": modern_match.group(3),
            "timestamp": int(dt.timestamp()),
        }

    # 2. Legacy format: <Name>-<ModID>-<Version>-<10_digit_timestamp>.ext
    m_ext = re.search(r"\.([a-zA-Z0-9]+)$", filename)
    if not m_ext:
        return None
    stem = filename[: -len(m_ext.group(0))]

    m_ts = re.search(r"-+(\d{10})$", stem)
    if not m_ts:
        return None
    timestamp = int(m_ts.group(1))
    stem_without_ts = stem[: -len(m_ts.group(0))]

    tokens = stem_without_ts.split("-")
    if len(tokens) < 2:
        return None

    # Collect all valid digit tokens
    candidates: list[tuple[int, int, str]] = []
    for idx, tok in enumerate(tokens):
        if tok.isdigit() and (len(tok) == 1 or not tok.startswith("0")):
            candidates.append((idx, int(tok), tok))

    if not candidates:
        return None

    # Filter candidates with at least one preceding token for the name
    valid_cands = [c for c in candidates if c[0] >= 1 and c[0] < len(tokens)]
    if not valid_cands:
        return None

    # Mod IDs on Nexus Mods are integers >= 100
    high_cands = [c for c in valid_cands if c[1] >= 100]
    if high_cands:
        with_ver = [c for c in high_cands if c[0] < len(tokens) - 1]
        if not with_ver:
            best_candidate = high_cands[-1]
        elif len(with_ver) == 1:
            best_candidate = with_ver[0]
        else:
            # Disambiguate multiple high candidates (>= 100) that have following tokens.
            selected = None
            for idx_c, cand in enumerate(with_ver[:-1]):
                cand_is_year = 1990 <= cand[1] <= 2099
                next_tok = tokens[cand[0] + 1]
                later_cands = with_ver[idx_c + 1 :]

                for lc in later_cands:
                    lc_is_year = 1990 <= lc[1] <= 2099
                    all_digits_between = all(
                        tokens[k].isdigit() for k in range(cand[0] + 1, lc[0] + 1)
                    )
                    if all_digits_between:
                        if not cand_is_year and lc_is_year:
                            # e.g. Mod ID 14130 followed by version with year 2024
                            selected = cand
                            break
                        if next_tok.isdigit() and int(next_tok) < 100:
                            # cand is followed by standard semantic version digits
                            selected = cand
                            break
                if selected:
                    break

            if selected:
                best_candidate = selected
            else:
                non_years = [c for c in with_ver if not (1990 <= c[1] <= 2099)]
                best_candidate = non_years[-1] if non_years else with_ver[-1]
    else:
        with_ver = [c for c in valid_cands if c[0] < len(tokens) - 1]
        best_candidate = with_ver[0] if with_ver else valid_cands[-1]
    mod_idx, _, provider_mod_id = best_candidate
    name = "-".join(tokens[:mod_idx])
    ver_tokens = tokens[mod_idx + 1 :]
    raw_ver = ".".join(ver_tokens) if ver_tokens else "1.0"

    return {
        "name": name,
        "provider_mod_id": provider_mod_id,
        "raw_version": raw_ver,
        "timestamp": timestamp,
    }
