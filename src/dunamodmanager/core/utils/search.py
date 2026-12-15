from __future__ import annotations

import re
from typing import Any

from dunamodmanager.core.models.enums import ModTier


def score_search_match(item: dict[str, Any] | Any, query: str) -> float:
    """
    Compute a relevancy score for a search result item against a query.
    Higher score indicates higher relevancy. Returns 0.0 if not a match.

    Optimized for mod managers where framework/dependency mods (e.g. 'ArchiveXL',
    'RED4ext', 'CET') are frequently tagged as suffixes in dependent mod titles.
    Respects ModTier classification (Core/Engine, Shared Utility, Standard).
    """
    if not query:
        return 0.0

    q = query.strip().lower()
    if not q:
        return 0.0

    # Polymorphic extraction supporting both dict and object attributes (e.g. ModItem)
    if isinstance(item, dict):
        title_raw = str(item.get("title") or item.get("name") or "")
        mid = str(item.get("mod_uid") or item.get("id") or "").strip().lower()
        provider_id = str(item.get("provider_mod_id") or "").strip().lower()
        author = str(item.get("author") or "").strip().lower()
        status = str(item.get("status") or item.get("active_status") or "").lower()
        tier_val = item.get("tier")
        is_extender = bool(item.get("is_extender", False))
        is_framework = bool(item.get("is_framework", False))
    else:
        title_raw = str(getattr(item, "title", None) or getattr(item, "name", None) or "")
        mid = str(getattr(item, "mod_uid", None) or getattr(item, "id", None) or "").strip().lower()
        provider_id = str(getattr(item, "provider_mod_id", None) or "").strip().lower()
        author = str(getattr(item, "author", "") or "").strip().lower()
        status = str(
            getattr(item, "active_status", None) or getattr(item, "status", None) or ""
        ).lower()
        tier_val = getattr(item, "tier", None)
        is_extender = bool(getattr(item, "is_extender", False))
        is_framework = bool(getattr(item, "is_framework", False))

    title = title_raw.strip().lower()
    q_words = [w for w in re.split(r"[\s\-_]+", q) if w]
    clean_q = q.lstrip("#")
    is_numeric_query = bool(clean_q and clean_q.isdigit())

    # 1. Exact ID match (highest priority, supporting optional '#' prefixes)
    if any(
        identifier and (identifier == q or identifier == f"#{q}" or f"#{identifier}" == q)
        for identifier in (mid, provider_id)
    ):
        return 2000.0

    # For library UUIDs (mid), numeric queries are reserved for provider mod IDs and must
    # not trigger substring matches inside hexadecimal UUID identities.
    uuid_match = (q in mid) if (mid and not is_numeric_query) else False
    provider_match = bool(provider_id) and (
        q in provider_id or (bool(clean_q) and clean_q in provider_id)
    )

    # Base match check: query must match title, ID, author, or all query words in title
    if not (
        q in title
        or uuid_match
        or provider_match
        or q in author
        or (q_words and all(w in title for w in q_words))
    ):
        return 0.0

    # 2. Exact Title match (e.g. searching "ArchiveXL" and mod title is "ArchiveXL")
    if title == q:
        return 1500.0

    score = 100.0

    # 3. Mod Tier bonus (Engine > Utility > Standard)
    if tier_val in (ModTier.ENGINE, "engine", "core", 2, "2") or is_extender:
        score += 500.0
    elif tier_val in (ModTier.UTILITY, "utility", "framework", 1, "1") or is_framework:
        score += 300.0

    # 4. Title Prefix Matching:
    # A mod starting with the query (e.g. "ArchiveXL - Body Mods" or "ArchiveXL")
    # is much more likely to be the actual framework mod than "Zenitex ... - ArchiveXL"
    if title.startswith(q):
        score += 600.0
    elif any(word.startswith(q) for word in re.split(r"[\s\-_.:]+", title) if word):
        score += 250.0

    # 5. Word Boundary Matching (standalone word)
    if re.search(r"\b" + re.escape(q) + r"\b", title):
        score += 200.0

    # 6. Compactness Ratio (len(query) / len(title)):
    # Framework mods have short, direct names. Mods depending on frameworks have long titles.
    if title:
        ratio = min(len(q) / max(len(title), 1), 1.0)
        score += ratio * 400.0

    # 7. Suffix / Tag Penalty:
    # Mods ending with "- ArchiveXL", "[ArchiveXL]", "(ArchiveXL Edition)" are consumer mods.
    if not title.startswith(q):
        tag_match = re.search(r"[-–—:\(\[]\s*" + re.escape(q), title)
        if tag_match:
            score -= 200.0

    # 8. Author match
    if author == q:
        score += 100.0
    elif author.startswith(q):
        score += 50.0

    # 9. Status bonus (Active/Installed mods get tie-breaker bonus)
    if "enabled" in status or "staged" in status:
        score += 15.0
    elif "installed" in status:
        score += 5.0

    return max(score, 1.0)
