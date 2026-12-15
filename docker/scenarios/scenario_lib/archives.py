"""Archive building helpers for scenario seeding."""

from __future__ import annotations

from docker.scenarios.scenario_lib.threat_generator import (
    FidelityResult,
    build_threat_archive,
    build_threat_catalog_archives,
    verify_threat_catalog_fidelity,
    verify_threat_fixture_fidelity,
)
from dunamodmanager.core.dev.archive_builder import (
    build_catalog_archives,
    build_scenario_archive,
    build_scenario_fomod_archive,
    compute_archive_fingerprint,
    get_fingerprint_path,
    invalidate_catalog_archives,
    is_archive_cache_valid,
)

__all__ = [
    "FidelityResult",
    "build_catalog_archives",
    "build_scenario_archive",
    "build_scenario_fomod_archive",
    "build_threat_archive",
    "build_threat_catalog_archives",
    "compute_archive_fingerprint",
    "get_fingerprint_path",
    "invalidate_catalog_archives",
    "is_archive_cache_valid",
    "verify_threat_catalog_fidelity",
    "verify_threat_fixture_fidelity",
]
