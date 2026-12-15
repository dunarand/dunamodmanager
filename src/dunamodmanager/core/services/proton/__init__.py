"""Proton prefix, DLL override detection, and Wine registry services."""

from dunamodmanager.core.services.proton.detector import ProxyDllDetector
from dunamodmanager.core.services.proton.environment import (
    OverrideEvaluationResult,
    ProtonEnvironmentService,
)
from dunamodmanager.core.services.proton.execution import ProtonExecutionService
from dunamodmanager.core.services.proton.registry import ProtonPrefixRegService

__all__ = [
    "OverrideEvaluationResult",
    "ProtonEnvironmentService",
    "ProtonExecutionService",
    "ProtonPrefixRegService",
    "ProxyDllDetector",
]
