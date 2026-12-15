"""Nexus Mods API service for handling batch and mod-related Nexus operations."""

import logging
from collections.abc import Callable, Sequence
from typing import Any

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.models import ModSourceType
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

logger = logging.getLogger(__name__)


class NexusService:
    """Service handling interactions with the Nexus Mods API."""

    def __init__(
        self, db: DatabaseManager, client_or_factory: Any | Callable[[], Any] | None = None
    ) -> None:
        self.db = db
        self._client_or_factory = client_or_factory

    @property
    def client(self) -> Any:
        if self._client_or_factory is not None:
            if callable(self._client_or_factory):
                return self._client_or_factory()
            return self._client_or_factory
        from dunamodmanager.core.api import nexus_client

        return nexus_client

    def ensure_game_categories(
        self, game_domain: str, category_id: int | None = None, *, force: bool = False
    ) -> None:
        """Cache category names without making catalogue failures block downloads.

        A mod's category ID can be cached before its game's catalogue. Check the
        actual ID when available; category 1 need not exist in every game.
        """
        try:
            if not force:
                if category_id:
                    if self.db.get_category_name(game_domain, category_id):
                        return
                elif self.db.get_game_categories(game_domain):
                    return

            info = self.client.get_game_info(game_domain)
            categories = info.get("categories") if isinstance(info, dict) else None
            if not isinstance(categories, list) or not categories:
                raise ValueError("Nexus game response did not contain a category list")
            for category in categories:
                if (
                    not isinstance(category, dict)
                    or type(category.get("category_id")) is not int
                    or category["category_id"] <= 0
                    or not isinstance(category.get("name"), str)
                    or not category["name"].strip()
                ):
                    raise ValueError("Nexus game response contained an invalid category")
            self.db.save_categories(game_domain, categories)
        except Exception as error:
            logger.warning("Failed to cache Nexus categories for %s: %s", game_domain, error)

    def batch_mod_action(
        self,
        game_name: str,
        mod_uids: Sequence[str],
        action_type: str,
    ) -> tuple[int, int, str | None]:
        """Perform a batch action on Nexus Mods for the given mod IDs.

        Supported actions: 'endorse', 'abstain', 'track', 'untrack'.

        Returns:
            (success_count, fail_count, last_error)
        """
        action = action_type.lower().strip()
        domain = get_game_domain(game_name)
        client = self.client

        action_map = {
            "endorse": lambda mid: client.endorse_mod(domain, int(mid)),
            "abstain": lambda mid: client.abstain_mod(domain, int(mid)),
            "track": lambda mid: client.track_mod(domain, int(mid)),
            "untrack": lambda mid: client.untrack_mod(domain, int(mid)),
        }

        if action not in action_map:
            raise ValueError(
                f"Unsupported action_type: {action_type}. "
                f"Supported actions: {', '.join(action_map.keys())}"
            )

        api_fn = action_map[action]
        success_count = 0
        fail_count = 0
        last_err: str | None = None

        for mod_uid in mod_uids:
            try:
                identity = ProviderIdentityService(self.db).require(domain, mod_uid)
                if identity.source != ModSourceType.NEXUS:
                    continue
                mid = str(identity.provider_mod_id)
                res = api_fn(mid)
                if res is not None and isinstance(res, dict) and res.get("message"):
                    logger.info(
                        "Nexus action '%s' for mod %s: %s",
                        action,
                        mid,
                        res.get("message"),
                    )
                success_count += 1
            except Exception as e:
                logger.error("Failed to %s mod %s: %s", action, mod_uid, e)
                fail_count += 1
                last_err = str(e)

        return success_count, fail_count, last_err
