"""Endpoints package for Nexus Mods API."""

from dunamodmanager.core.api.endpoints import mods, requirements, social
from dunamodmanager.core.api.endpoints.mods import ModsEndpoint
from dunamodmanager.core.api.endpoints.requirements import RequirementsEndpoint
from dunamodmanager.core.api.endpoints.social import SocialEndpoint

__all__ = [
    "ModsEndpoint",
    "RequirementsEndpoint",
    "SocialEndpoint",
    "mods",
    "requirements",
    "social",
]
