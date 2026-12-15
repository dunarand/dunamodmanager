"""Requirements repository domain package.

Exports the composite RequirementsRepository facade and its modular domain repositories.
"""

from dunamodmanager.core.db.repositories.requirements.core_repo import CoreRequirementsRepo
from dunamodmanager.core.db.repositories.requirements.custom_repo import CustomRequirementsRepo
from dunamodmanager.core.db.repositories.requirements.facade import RequirementsRepository
from dunamodmanager.core.db.repositories.requirements.overrides_repo import OverridesRepo
from dunamodmanager.core.db.repositories.requirements.queries import (
    RequirementsQueryService,
    invalidate_requirements_cache,
)

__all__ = [
    "RequirementsRepository",
    "CoreRequirementsRepo",
    "OverridesRepo",
    "CustomRequirementsRepo",
    "RequirementsQueryService",
    "invalidate_requirements_cache",
]
