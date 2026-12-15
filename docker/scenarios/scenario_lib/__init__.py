"""Scenario testing library for containerized developer environments."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from docker.scenarios.scenario_lib.provisioning import (
        ensure_scenario_deployment_root,
        provision_scenario_deployment_root,
    )
    from docker.scenarios.scenario_lib.stress_generator import (
        generate_stress_catalog,
        get_stress_summary,
    )
    from docker.scenarios.scenario_lib.threat_generator import (
        PANGO_HOSTILE_PAYLOADS,
        SQLI_PAYLOADS,
        THREAT_EXPECTATIONS,
        FidelityResult,
        ThreatCaseVerdict,
        ThreatExpectation,
        build_threat_archive,
        build_threat_catalog_archives,
        evaluate_threat_case,
        format_threat_verdicts_table,
        generate_threat_catalog,
        run_threat_scenario,
        verify_threat_catalog_fidelity,
        verify_threat_fixture_fidelity,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "ensure_scenario_deployment_root": "docker.scenarios.scenario_lib.provisioning",
    "provision_scenario_deployment_root": "docker.scenarios.scenario_lib.provisioning",
    "generate_stress_catalog": "docker.scenarios.scenario_lib.stress_generator",
    "get_stress_summary": "docker.scenarios.scenario_lib.stress_generator",
    "PANGO_HOSTILE_PAYLOADS": "docker.scenarios.scenario_lib.threat_generator",
    "SQLI_PAYLOADS": "docker.scenarios.scenario_lib.threat_generator",
    "THREAT_EXPECTATIONS": "docker.scenarios.scenario_lib.threat_generator",
    "FidelityResult": "docker.scenarios.scenario_lib.threat_generator",
    "ThreatCaseVerdict": "docker.scenarios.scenario_lib.threat_generator",
    "ThreatExpectation": "docker.scenarios.scenario_lib.threat_generator",
    "build_threat_archive": "docker.scenarios.scenario_lib.threat_generator",
    "build_threat_catalog_archives": "docker.scenarios.scenario_lib.threat_generator",
    "evaluate_threat_case": "docker.scenarios.scenario_lib.threat_generator",
    "format_threat_verdicts_table": "docker.scenarios.scenario_lib.threat_generator",
    "generate_threat_catalog": "docker.scenarios.scenario_lib.threat_generator",
    "run_threat_scenario": "docker.scenarios.scenario_lib.threat_generator",
    "verify_threat_catalog_fidelity": "docker.scenarios.scenario_lib.threat_generator",
    "verify_threat_fixture_fidelity": "docker.scenarios.scenario_lib.threat_generator",
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        module = importlib.import_module(_LAZY_EXPORTS[name])
        val = getattr(module, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))


__all__ = [
    "PANGO_HOSTILE_PAYLOADS",
    "SQLI_PAYLOADS",
    "THREAT_EXPECTATIONS",
    "FidelityResult",
    "ThreatCaseVerdict",
    "ThreatExpectation",
    "build_threat_archive",
    "build_threat_catalog_archives",
    "ensure_scenario_deployment_root",
    "evaluate_threat_case",
    "format_threat_verdicts_table",
    "generate_stress_catalog",
    "generate_threat_catalog",
    "get_stress_summary",
    "provision_scenario_deployment_root",
    "run_threat_scenario",
    "verify_threat_catalog_fidelity",
    "verify_threat_fixture_fidelity",
]
