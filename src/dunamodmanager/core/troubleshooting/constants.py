"""Standardized constants and internal tag descriptors for troubleshooting & bisection."""

from typing import Any

# Internal 3rd-tier troubleshooter tags (is_internal=1, is_system=1)
TAG_ALWAYS_INCLUDE = "__dmm_ts_always_include"
TAG_NEVER_INCLUDE = "__dmm_ts_never_include"
TAG_SAVE_PREREQ = "__dmm_ts_save_prereq"

# Troubleshooting scoping filter labels
TS_FILTER_PINNED = "Pinned (Always Include)"
TS_FILTER_EXCLUDED = "Excluded (Never Include)"
TS_FILTER_SAVE_PREREQ = "Save Prerequisites"

TS_FILTER_MAPPING: dict[str, str] = {
    TS_FILTER_PINNED: TAG_ALWAYS_INCLUDE,
    TS_FILTER_EXCLUDED: TAG_NEVER_INCLUDE,
    TS_FILTER_SAVE_PREREQ: TAG_SAVE_PREREQ,
}

TROUBLESHOOTING_INTERNAL_TAGS: list[dict[str, Any]] = [
    {
        "tag_id": TAG_ALWAYS_INCLUDE,
        "name": "Always Include",
        "color": "#3584e4",
        "description": "Kept enabled in every bisection round (frameworks, essential worldspaces)",
    },
    {
        "tag_id": TAG_NEVER_INCLUDE,
        "name": "Exclude from Bisection",
        "color": "#e01b24",
        "description": "Kept disabled in every bisection round (pure textures, cosmetic audio)",
    },
    {
        "tag_id": TAG_SAVE_PREREQ,
        "name": "Save Game Prerequisite",
        "color": "#9141ac",
        "description": "Automatically tagged by Stage 0 Option (c) for save-load stability",
    },
]
