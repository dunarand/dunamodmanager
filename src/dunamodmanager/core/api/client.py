"""NexusAPIClient facade and nexus_client singleton."""

import logging
import threading
from collections.abc import Sequence
from typing import Any, Callable

import requests

from dunamodmanager.core.api.constants import (
    V3_BASE_URL,
)
from dunamodmanager.core.api.endpoints.download_info import DownloadInfoEndpoint
from dunamodmanager.core.api.endpoints.mods import ModsEndpoint
from dunamodmanager.core.api.endpoints.requirements import RequirementsEndpoint
from dunamodmanager.core.api.endpoints.social import SocialEndpoint
from dunamodmanager.core.api.transport import (
    AntiAbuseCooldownTracker,
    TransportHandler,
)

logger = logging.getLogger("dunamodmanager.core.api")


def _nexus_provider_mod_id(value: str | int) -> str:
    """Validate raw Nexus transport IDs without interpreting library identities."""
    raw = str(value).strip()
    if not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
        raise ValueError("A positive raw Nexus mod ID is required")
    return str(int(raw))


class NexusAPIClient:
    """
    Composite facade client for Nexus Mods API.
    Delegates network transport, rate limiting, and domain-specific endpoints.
    """

    def __init__(self, session: requests.Session | None = None) -> None:
        self.transport = TransportHandler(session=session)
        self._numeric_game_id_cache: dict[str, str] = {}
        self._numeric_game_id_cache_lock = threading.Lock()
        self._mods = ModsEndpoint(self)
        self._social = SocialEndpoint(self)
        self._requirements = RequirementsEndpoint(self)

    @property
    def session(self) -> requests.Session:
        return self.transport.session

    def close(self) -> None:
        """Close the client and underlying HTTP transport session."""
        if hasattr(self, "transport") and self.transport:
            self.transport.close()

    def __enter__(self) -> "NexusAPIClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    @session.setter
    def session(self, val: requests.Session) -> None:
        self.transport.session = val

    def _get_dev_delegate(self) -> Any:
        from dunamodmanager.core.dev import dev_harness

        if (
            threading.current_thread() is not threading.main_thread()
            and dev_harness.is_scenario_initializing
        ):
            dev_harness.wait_for_scenario_runtime()
        if dev_harness.fake_api:
            return dev_harness.get_fake_api_client()
        return None

    @property
    def daily_remaining(self) -> int:
        if fake := self._get_dev_delegate():
            return fake.daily_remaining
        return self.transport.daily_remaining

    @daily_remaining.setter
    def daily_remaining(self, val: int) -> None:
        self.transport.daily_remaining = val

    @property
    def hourly_remaining(self) -> int:
        if fake := self._get_dev_delegate():
            return fake.hourly_remaining
        return self.transport.hourly_remaining

    @hourly_remaining.setter
    def hourly_remaining(self, val: int) -> None:
        self.transport.hourly_remaining = val

    @property
    def cooldown_tracker(self) -> AntiAbuseCooldownTracker:
        return self.transport.cooldown_tracker

    @cooldown_tracker.setter
    def cooldown_tracker(self, val: AntiAbuseCooldownTracker) -> None:
        self.transport.cooldown_tracker = val

    # --- Transport & Anti-abuse methods ---

    def is_action_allowed(self, key: str, cooldown_seconds: float = 30.0) -> bool:
        """Check if action is permitted under anti-abuse cooldown rules."""
        return self.transport.is_action_allowed(key, cooldown_seconds)

    def get_cooldown_remaining(self, key: str, cooldown_seconds: float = 30.0) -> float:
        """Return remaining cooldown seconds for key."""
        return self.transport.get_cooldown_remaining(key, cooldown_seconds)

    def record_action(self, key: str) -> None:
        """Record an action timestamp for key."""
        self.transport.record_action(key)

    def _apply_client_rate_limiting(self) -> None:
        """Apply rate limiting via transport."""
        self.transport._apply_client_rate_limiting()

    def _request_with_backoff(
        self,
        method: str,
        endpoint: str,
        base_url: str = V3_BASE_URL,
        **kwargs: Any,
    ) -> requests.Response:
        """
        Execute a request with quota pacing and bounded retries for read operations.
        """
        return self.transport._request_with_backoff(
            method,
            endpoint,
            base_url=base_url,
            rate_limiter=self._apply_client_rate_limiting,
            **kwargs,
        )

    def check_api_limits(self) -> dict[str, Any]:
        """Fetches and returns current API limits and user info."""
        return self.transport.check_api_limits(request_fn=self._request_with_backoff)

    def validate_user(self) -> dict[str, Any]:
        """Validate authenticated user credentials and return profile metadata."""
        if fake := self._get_dev_delegate():
            return fake.validate_user()
        return self.transport.validate_user(request_fn=self._request_with_backoff)

    def get_account_info(self) -> dict[str, Any]:
        """Alias for validate_user returning user profile and quota info."""
        return self.validate_user()

    def login_oauth(
        self,
        open_browser_fn: Callable[[str], None],
        client_id: str = "",
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        """Execute OAuth PKCE login flow and store resulting tokens in keyring."""
        from dunamodmanager.core.api.auth import set_oauth_tokens
        from dunamodmanager.core.api.oauth import NexusOAuthService
        from dunamodmanager.core.constants.network import NEXUS_OAUTH_CLIENT_ID

        cid = client_id or NEXUS_OAUTH_CLIENT_ID
        service = NexusOAuthService(client_id=cid)
        tokens = service.login(open_browser_fn=open_browser_fn, timeout=timeout)
        set_oauth_tokens(
            tokens["access_token"],
            tokens.get("refresh_token", ""),
            expires_at=tokens.get("expires_at"),
            client_id=service.client_id,
        )
        return tokens

    def logout_oauth(self) -> None:
        """Clear OAuth credentials from keyring."""
        from dunamodmanager.core.api.auth import clear_oauth_tokens

        clear_oauth_tokens()

    def update_api_limits(self) -> None:
        """Fetches the current API limits using the validate endpoint."""
        self.transport.update_api_limits(request_fn=self._request_with_backoff)

    def log_api_limits(self) -> None:
        """Logs the current API rate limits. Useful for batch operations."""
        self.transport.log_api_limits(update_limits_fn=self.update_api_limits)

    # --- Mod Endpoints ---

    def get_mod(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Fetches metadata for a specific mod using v1 API."""
        game_scoped_id = _nexus_provider_mod_id(game_scoped_id)
        if fake := self._get_dev_delegate():
            return fake.get_mod(game_domain, game_scoped_id)
        return self._mods.get_mod(game_domain, game_scoped_id)

    def get_mod_files(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Fetches files for a specific mod using v1 API."""
        game_scoped_id = _nexus_provider_mod_id(game_scoped_id)
        if fake := self._get_dev_delegate():
            return fake.get_mod_files(game_domain, game_scoped_id)
        return self._mods.get_mod_files(game_domain, game_scoped_id)

    def get_mod_v3(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Fetches metadata for a specific mod using v3 API."""
        game_scoped_id = _nexus_provider_mod_id(game_scoped_id)
        if fake := self._get_dev_delegate():
            return fake.get_mod_v3(game_domain, game_scoped_id)
        return self._mods.get_mod_v3(game_domain, game_scoped_id)

    def get_mod_metadata_batch(
        self,
        game_domain: str,
        mod_ids: Sequence[str | int],
        cancel_token: threading.Event | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch complete persisted metadata together; omitted IDs need individual REST lookup."""
        ids = list(dict.fromkeys(_nexus_provider_mod_id(value) for value in mod_ids))
        if fake := self._get_dev_delegate():
            results = {}
            for mid in ids:
                if cancel_token and cancel_token.is_set():
                    break
                results[mid] = fake.get_mod(game_domain, mid)
            return results
        return self._mods.get_mod_metadata_batch(game_domain, ids, cancel_token)

    def get_mods_batch(
        self, game_id_or_domain: str | int, mod_ids: Sequence[str | int]
    ) -> list[dict[str, Any]]:
        """
        Batch resolve mod display details (name, adult_content, status, thumbnail_url)
        via Nexus Mods v3 API (/mods/batch).
        Resolves composite mod UIDs: (numeric_game_id << 32) | mod_id.
        """
        mod_ids = [_nexus_provider_mod_id(value) for value in mod_ids]
        if fake := self._get_dev_delegate():
            return fake.get_mods_batch(game_id_or_domain, mod_ids)
        return self._mods.get_mods_batch(game_id_or_domain, mod_ids)

    def get_download_link(
        self,
        game_domain: str,
        game_scoped_id: str,
        file_id: str,
        key: str | None = None,
        expires: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch the temporary CDN download links for a specific file."""
        game_scoped_id = _nexus_provider_mod_id(game_scoped_id)
        if fake := self._get_dev_delegate():
            return fake.get_download_link(game_domain, game_scoped_id, file_id, key, expires)
        return self._mods.get_download_link(game_domain, game_scoped_id, file_id, key, expires)

    def get_mod_file_versions_batch(self, version_ids: list[str]) -> dict[str, Any]:
        """Batch fetch mod file versions using v3 API."""
        if fake := self._get_dev_delegate():
            return fake.get_mod_file_versions_batch(version_ids)
        return self._mods.get_mod_file_versions_batch(version_ids)

    def get_game_info(self, game_id: str) -> dict[str, Any]:
        """Fetches game info, including categories using v1 API."""
        if fake := self._get_dev_delegate():
            return fake.get_game_info(game_id)
        return self._mods.get_game_info(game_id)

    def resolve_numeric_game_id(self, game_id_or_domain: str | int) -> str:
        """Resolve a game domain name or ID to numeric game ID string."""
        if fake := self._get_dev_delegate():
            return fake.resolve_numeric_game_id(game_id_or_domain)
        return self._mods.resolve_numeric_game_id(game_id_or_domain)

    # --- Social Endpoints ---

    def endorse_mod(
        self,
        game_domain: str,
        mod_id: str | int,
        version: str | None = None,
    ) -> dict[str, Any]:
        """Endorse a mod on Nexus Mods."""
        mod_id = _nexus_provider_mod_id(mod_id)
        if fake := self._get_dev_delegate():
            return fake.endorse_mod(game_domain, mod_id, version=version)
        return self._social.endorse_mod(game_domain, mod_id, version=version)

    def abstain_mod(
        self,
        game_domain: str,
        mod_id: str | int,
        version: str | None = None,
    ) -> dict[str, Any]:
        """Abstain from endorsing a mod on Nexus Mods."""
        mod_id = _nexus_provider_mod_id(mod_id)
        if fake := self._get_dev_delegate():
            return fake.abstain_mod(game_domain, mod_id, version=version)
        return self._social.abstain_mod(game_domain, mod_id, version=version)

    def get_user_endorsements(self) -> list[dict[str, Any]]:
        """Fetch list of mod endorsements for the authenticated user."""
        if fake := self._get_dev_delegate():
            return fake.get_user_endorsements()
        return self._social.get_user_endorsements()

    def track_mod(self, game_domain: str, mod_id: str | int) -> dict[str, Any]:
        """Track a mod on Nexus Mods to receive update notifications."""
        mod_id = _nexus_provider_mod_id(mod_id)
        if fake := self._get_dev_delegate():
            return fake.track_mod(game_domain, mod_id)
        return self._social.track_mod(game_domain, mod_id)

    def untrack_mod(self, game_domain: str, mod_id: str | int) -> dict[str, Any]:
        """Untrack a mod on Nexus Mods."""
        mod_id = _nexus_provider_mod_id(mod_id)
        if fake := self._get_dev_delegate():
            return fake.untrack_mod(game_domain, mod_id)
        return self._social.untrack_mod(game_domain, mod_id)

    def get_tracked_mods(self) -> list[dict[str, Any]]:
        """Fetch list of mods currently tracked by the user."""
        if fake := self._get_dev_delegate():
            return fake.get_tracked_mods()
        return self._social.get_tracked_mods()

    # --- Requirements Endpoints ---

    def get_mod_download_info_batch(
        self,
        game_domain: str,
        mod_ids: Sequence[str | int],
        *,
        metadata_ids: set[str] | None = None,
        requirement_ids: set[str] | None = None,
        allow_v3_fallback: bool = True,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch independently validated metadata and requirements for queued downloads."""
        ids = list(dict.fromkeys(_nexus_provider_mod_id(mid) for mid in mod_ids))
        metadata = (
            None if metadata_ids is None else {_nexus_provider_mod_id(mid) for mid in metadata_ids}
        )
        requirements = (
            None
            if requirement_ids is None
            else {_nexus_provider_mod_id(mid) for mid in requirement_ids}
        )
        if fake := self._get_dev_delegate():
            results = {}
            for mid in ids:
                if cancel_token and cancel_token.is_set():
                    break
                portions = {}
                if metadata is None or mid in metadata:
                    portions["metadata"] = fake.get_mod(game_domain, mid)
                if requirements is None or mid in requirements:
                    portions["requirements"] = fake.get_mod_requirements(
                        game_domain, mid, allow_v3_fallback=allow_v3_fallback
                    )
                if portions:
                    results[mid] = portions
            return results
        return DownloadInfoEndpoint(self).get_mod_download_info_batch(
            game_domain,
            ids,
            metadata_ids=metadata,
            requirement_ids=requirements,
            allow_v3_fallback=allow_v3_fallback,
            cancel_token=cancel_token,
        )

    def _fetch_v3_mod_requirements(
        self, game_id_or_domain: str | int, mod_id: str | int
    ) -> dict[str, Any]:
        """Fetch mod dependencies from Nexus Mods REST API v3 definitions."""
        return self._requirements._fetch_v3_mod_requirements(game_id_or_domain, mod_id)

    def get_mod_requirements(
        self,
        game_id_or_domain: str | int,
        mod_id: str | int,
        allow_v3_fallback: bool = True,
    ) -> dict[str, Any]:
        """Fetch author requirements and dependencies for a mod via GraphQL v2 and v3 REST."""
        mod_id = _nexus_provider_mod_id(mod_id)
        if fake := self._get_dev_delegate():
            if hasattr(fake, "get_mod_requirements"):
                return fake.get_mod_requirements(
                    game_id_or_domain, mod_id, allow_v3_fallback=allow_v3_fallback
                )
        return self._requirements.get_mod_requirements(
            game_id_or_domain, mod_id, allow_v3_fallback=allow_v3_fallback
        )

    def get_mod_requirements_batch(
        self,
        game_id_or_domain: str | int,
        mod_ids: Sequence[str | int],
        allow_v3_fallback: bool = True,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch complete requirements together; omitted IDs require individual lookup."""
        ids = list(dict.fromkeys(_nexus_provider_mod_id(mid) for mid in mod_ids))
        if fake := self._get_dev_delegate():
            results = {}
            for mid in ids:
                if cancel_token and cancel_token.is_set():
                    break
                results[mid] = fake.get_mod_requirements(
                    game_id_or_domain, mid, allow_v3_fallback=allow_v3_fallback
                )
            return results
        return self._requirements.get_mod_requirements_batch(
            game_id_or_domain, ids, allow_v3_fallback, cancel_token
        )


# Global client instance
nexus_client = NexusAPIClient()
