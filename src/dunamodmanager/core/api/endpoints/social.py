"""Endpoints for user endorsements, tracking, and social interactions."""

from typing import Any

from dunamodmanager.core.api.constants import V1_BASE_URL


class SocialEndpoint:
    """Endpoints for endorsing, abstaining, and tracking mods."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def endorse_mod(
        self,
        game_domain: str,
        mod_id: str | int,
        version: str | None = None,
    ) -> dict[str, Any]:
        """Endorse a mod on Nexus Mods."""
        params = {}
        if version:
            params["version"] = version
        response = self.client._request_with_backoff(
            "POST",
            f"/games/{game_domain}/mods/{mod_id}/endorse.json",
            base_url=V1_BASE_URL,
            params=params,
        )
        return response.json()

    def abstain_mod(
        self,
        game_domain: str,
        mod_id: str | int,
        version: str | None = None,
    ) -> dict[str, Any]:
        """Abstain from endorsing a mod on Nexus Mods."""
        params = {}
        if version:
            params["version"] = version
        response = self.client._request_with_backoff(
            "POST",
            f"/games/{game_domain}/mods/{mod_id}/abstain.json",
            base_url=V1_BASE_URL,
            params=params,
        )
        return response.json()

    def get_user_endorsements(self) -> list[dict[str, Any]]:
        """Fetch list of mod endorsements for the authenticated user."""
        response = self.client._request_with_backoff(
            "GET",
            "/user/endorsements.json",
            base_url=V1_BASE_URL,
        )
        data = response.json()
        return data if isinstance(data, list) else []

    def track_mod(self, game_domain: str, mod_id: str | int) -> dict[str, Any]:
        """Track a mod on Nexus Mods to receive update notifications."""
        response = self.client._request_with_backoff(
            "POST",
            f"/user/tracked_mods.json?domain_name={game_domain}",
            base_url=V1_BASE_URL,
            data={"mod_id": str(mod_id)},
        )
        return response.json()

    def untrack_mod(self, game_domain: str, mod_id: str | int) -> dict[str, Any]:
        """Untrack a mod on Nexus Mods."""
        response = self.client._request_with_backoff(
            "DELETE",
            f"/user/tracked_mods.json?domain_name={game_domain}",
            base_url=V1_BASE_URL,
            data={"mod_id": str(mod_id)},
        )
        return response.json()

    def get_tracked_mods(self) -> list[dict[str, Any]]:
        """Fetch list of mods currently tracked by the user."""
        response = self.client._request_with_backoff(
            "GET",
            "/user/tracked_mods.json",
            base_url=V1_BASE_URL,
        )
        data = response.json()
        return data if isinstance(data, list) else []


def endorse_mod(
    client: Any, game_domain: str, mod_id: str | int, version: str | None = None
) -> dict[str, Any]:
    return SocialEndpoint(client).endorse_mod(game_domain, mod_id, version=version)


def abstain_mod(
    client: Any, game_domain: str, mod_id: str | int, version: str | None = None
) -> dict[str, Any]:
    return SocialEndpoint(client).abstain_mod(game_domain, mod_id, version=version)


def get_user_endorsements(client: Any) -> list[dict[str, Any]]:
    return SocialEndpoint(client).get_user_endorsements()


def track_mod(client: Any, game_domain: str, mod_id: str | int) -> dict[str, Any]:
    return SocialEndpoint(client).track_mod(game_domain, mod_id)


def untrack_mod(client: Any, game_domain: str, mod_id: str | int) -> dict[str, Any]:
    return SocialEndpoint(client).untrack_mod(game_domain, mod_id)


def get_tracked_mods(client: Any) -> list[dict[str, Any]]:
    return SocialEndpoint(client).get_tracked_mods()
