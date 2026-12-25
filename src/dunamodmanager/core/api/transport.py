"""HTTP transport, rate limiting, anti-abuse guards, and connection handling."""

import json
import logging
import random
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import requests

from dunamodmanager.core.api.auth import derive_credential_scope, get_api_key, get_oauth_tokens
from dunamodmanager.core.api.constants import (
    APP_VERSION,
    USER_AGENT,
    V1_BASE_URL,
    V2_GRAPHQL_URL,
    V3_BASE_URL,
)
from dunamodmanager.core.api.oauth import refresh_oauth_tokens
from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.constants.network import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_READ_TIMEOUT_SEC,
)

logger = logging.getLogger("dunamodmanager.core.api")


def retry_after_seconds(value: str | None) -> float | None:
    """Parse the server's minimum delay without shortening its deadline."""
    if not value:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            delay = float(value)
        else:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = retry_at.timestamp() - time.time()
    except ValueError, OverflowError, OSError:
        return None
    return max(0.5, delay)


def _credential_scope() -> str:
    """Identify current credentials without retaining their secret values."""
    import dunamodmanager.core.api as api_pkg

    tokens = getattr(api_pkg, "get_oauth_tokens", get_oauth_tokens)()
    api_key = getattr(api_pkg, "get_api_key", get_api_key)()
    return _scope_for_credentials(tokens, api_key)


def _scope_for_credentials(tokens: dict[str, Any] | None, api_key: str | None) -> str:
    if tokens and tokens.get("access_token"):
        return derive_credential_scope(
            "nexus_oauth", str(tokens.get("refresh_token") or tokens["access_token"])
        )
    return derive_credential_scope("nexus_api_key", api_key)


def _quota_reset_timestamp(value: str) -> float:
    cleaned = value.strip()
    if cleaned.isascii() and cleaned.isdecimal():
        return float(cleaned)
    iso_candidate = cleaned[:-4].strip() + "+00:00" if cleaned.endswith(" UTC") else cleaned
    try:
        reset = datetime.fromisoformat(iso_candidate)
    except ValueError:
        reset = parsedate_to_datetime(cleaned)
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=timezone.utc)
    return reset.timestamp()


class RateLimitError(Exception):
    """Raised when API rate limits are hit and max retries are exceeded."""

    pass


class AntiAbuseCooldownTracker:
    """Thread-safe cooldown tracker to guard against rapid repetitive operations."""

    def __init__(self) -> None:
        self._timestamps: dict[str, float] = {}
        self._lock = threading.Lock()

    def is_action_allowed(self, key: str, cooldown_seconds: float = 30.0) -> bool:
        """Check if enough time has elapsed since the last operation."""
        with self._lock:
            last = self._timestamps.get(key)
            if last is None:
                return True
            return (time.monotonic() - last) >= cooldown_seconds

    def get_cooldown_remaining(self, key: str, cooldown_seconds: float = 30.0) -> float:
        """Return remaining cooldown in seconds for key, or 0.0 if allowed."""
        with self._lock:
            last = self._timestamps.get(key)
            if last is None:
                return 0.0
            elapsed = time.monotonic() - last
            return max(0.0, cooldown_seconds - elapsed)

    def record_action(self, key: str) -> None:
        """Record current timestamp for key."""
        with self._lock:
            self._timestamps[key] = time.monotonic()

    def clear(self) -> None:
        """Clear all recorded timestamps."""
        with self._lock:
            self._timestamps.clear()


class _InFlightRequest:
    """Synchronization barrier for deduplicating identical concurrent in-flight requests."""

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: requests.Response | None = None
        self.error: Exception | None = None


class TransportHandler:
    """Handles HTTP requests, session management, token bucket rate-limiting, and retries."""

    def __init__(self, session: requests.Session | None = None) -> None:
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Application-Name": APP_NAME,
                "Application-Version": APP_VERSION,
            }
        )
        self._quota_lock = threading.Lock()
        self._quotas: dict[str, tuple[int, float | None]] = {
            "Daily": (-1, None),
            "Hourly": (-1, None),
        }

        # Anti-abuse and anti-hammer protection
        self.cooldown_tracker = AntiAbuseCooldownTracker()
        self._rate_limit_lock = threading.Lock()
        self._last_request_time: float = 0.0
        self._tokens: float = 10.0
        self._last_token_time: float = time.monotonic()
        self._in_flight: dict[str, _InFlightRequest] = {}
        self._in_flight_lock = threading.Lock()
        self._server_cooldowns: dict[str, float] = {}
        self._short_retry_cooldowns: dict[str, float] = {}
        self._account_name: tuple[str, float, str] | None = None

    def _remaining(self, window: str) -> int:
        with self._quota_lock:
            remaining, reset = self._quotas[window]
            return -1 if reset is not None and time.time() >= reset else remaining

    @property
    def daily_remaining(self) -> int:
        return self._remaining("Daily")

    @daily_remaining.setter
    def daily_remaining(self, value: int) -> None:
        with self._quota_lock:
            self._quotas["Daily"] = (value, None)

    @property
    def hourly_remaining(self) -> int:
        return self._remaining("Hourly")

    @hourly_remaining.setter
    def hourly_remaining(self, value: int) -> None:
        with self._quota_lock:
            self._quotas["Hourly"] = (value, None)

    def _update_quotas(self, response: requests.Response) -> None:
        with self._quota_lock:
            now = time.time()
            for window, duration in (("Hourly", 3600), ("Daily", 86400)):
                remaining_header = response.headers.get(f"X-RL-{window}-Remaining")
                reset_header = response.headers.get(f"X-RL-{window}-Reset")
                if remaining_header is None and reset_header is None:
                    continue
                remaining, reset = self._quotas[window]
                updated = False
                if remaining_header is not None:
                    try:
                        remaining = int(remaining_header.strip())
                        updated = True
                    except ValueError:
                        logger.debug("Ignoring invalid %s API remaining header", window)
                if reset_header is not None:
                    try:
                        reset = _quota_reset_timestamp(reset_header)
                        updated = True
                    except ValueError, OverflowError, OSError:
                        logger.debug("Ignoring invalid %s API reset header", window)
                        if updated and (reset is None or reset <= now):
                            reset = now + duration
                elif updated and (reset is None or reset <= now):
                    reset = now + duration
                if updated:
                    self._quotas[window] = (remaining, reset)

    def is_action_allowed(self, key: str, cooldown_seconds: float = 30.0) -> bool:
        """Check if action is permitted under anti-abuse cooldown rules."""
        return self.cooldown_tracker.is_action_allowed(key, cooldown_seconds)

    def get_cooldown_remaining(self, key: str, cooldown_seconds: float = 30.0) -> float:
        """Return remaining cooldown seconds for key."""
        return self.cooldown_tracker.get_cooldown_remaining(key, cooldown_seconds)

    def record_action(self, key: str) -> None:
        """Record an action timestamp for key."""
        self.cooldown_tracker.record_action(key)

    def _apply_client_rate_limiting(self) -> None:
        """
        Anti-hammer protection and emergency low-quota safeguard.
        Nexus Mods enforces rate limits server-side. This client guard only prevents
        runaway loops from flooding the socket while running at full network speed otherwise.
        """
        with self._rate_limit_lock:
            now = time.monotonic()

            # 1. Emergency low quota pacing: only engages when account has nearly exhausted quota
            if 0 <= self.hourly_remaining < 20:
                min_interval = 1.0
                logger.warning(
                    "Hourly API quota low (%d remaining). Throttling requests to 1.0s interval.",
                    self.hourly_remaining,
                )
                if self._last_request_time > 0:
                    elapsed = now - self._last_request_time
                    if elapsed < min_interval:
                        time.sleep(min_interval - elapsed)
                self._last_request_time = time.monotonic()
                return
            elif 0 <= self.daily_remaining < 50:
                min_interval = 2.0
                logger.warning(
                    "Daily API quota low (%d remaining). Throttling requests to 2.0s interval.",
                    self.daily_remaining,
                )
                if self._last_request_time > 0:
                    elapsed = now - self._last_request_time
                    if elapsed < min_interval:
                        time.sleep(min_interval - elapsed)
                self._last_request_time = time.monotonic()
                return

            # 2. System-level Anti-Hammer Bucket (10 req/s sustained, 10 burst capacity)
            fill_rate = 10.0
            capacity = 10.0

            if not hasattr(self, "_tokens"):
                self._tokens = capacity
                self._last_token_time = now

            elapsed = now - self._last_token_time
            self._last_token_time = now
            self._tokens = min(capacity, self._tokens + elapsed * fill_rate)

            if self._tokens < 1.0:
                sleep_needed = (1.0 - self._tokens) / fill_rate
                time.sleep(sleep_needed)
                self._tokens = 0.0
                self._last_token_time = time.monotonic()
            else:
                self._tokens -= 1.0

            self._last_request_time = time.monotonic()

    def _wait_or_raise_server_cooldown(
        self, scope: str, *, allow_wait: bool, skip_until: float = 0.0
    ) -> None:
        """Fail fast on hard server cooldowns; pause reads for short retry backoffs."""
        with self._quota_lock:
            hard_deadline = self._server_cooldowns.get(scope, 0.0)
            short_deadline = self._short_retry_cooldowns.get(scope, 0.0)
        now = time.monotonic()
        if hard_deadline > now:
            raise RateLimitError("Nexus API server cooldown is still active.")
        if short_deadline <= skip_until:
            return
        remaining = short_deadline - now
        if remaining <= 0:
            return
        if not allow_wait or remaining > 60.0:
            raise RateLimitError("Nexus API server cooldown is still active.")
        time.sleep(remaining)

    def _request_with_backoff(
        self,
        method: str,
        endpoint: str,
        base_url: str = V3_BASE_URL,
        rate_limiter: Callable[[], None] | None = None,
        *,
        read_only_graphql: bool = False,
        **kwargs: Any,
    ) -> requests.Response:
        """
        Execute a request with quota pacing and bounded retries for read operations.
        """
        import dunamodmanager.core.api as api_pkg

        oauth_tokens_fn = getattr(api_pkg, "get_oauth_tokens", get_oauth_tokens)
        tokens = oauth_tokens_fn()
        access_token = tokens.get("access_token") if tokens else None
        if tokens and (not access_token or tokens.get("expires_at", float("inf")) <= time.time()):
            tokens = refresh_oauth_tokens(tokens)
            access_token = tokens.get("access_token") if tokens else None

        api_key_fn = getattr(api_pkg, "get_api_key", get_api_key)
        api_key = api_key_fn()

        if not access_token and not api_key:
            raise ValueError("API key or OAuth access token not set in keyring.")

        scope = _scope_for_credentials(tokens, api_key)
        method = method.upper()
        is_read_only = method in ("GET", "HEAD") or (
            method == "POST" and base_url.rstrip("/") == V2_GRAPHQL_URL and read_only_graphql
        )
        self._wait_or_raise_server_cooldown(scope, allow_wait=is_read_only)

        headers = dict(kwargs.pop("headers", {}))
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        elif api_key:
            headers["apikey"] = api_key

        url = f"{base_url}/{endpoint.lstrip('/')}"
        max_retries = 3
        kwargs.setdefault("timeout", (DEFAULT_CONNECT_TIMEOUT_SEC, DEFAULT_READ_TIMEOUT_SEC))
        kwargs["allow_redirects"] = False
        dedup_key: str | None = None
        leader = False
        inflight: _InFlightRequest | None = None

        if is_read_only:
            try:
                params_repr = json.dumps(kwargs.get("params", {}), sort_keys=True)
                json_repr = json.dumps(kwargs.get("json", {}), sort_keys=True)
                headers_repr = json.dumps(headers, sort_keys=True)
                dedup_key = f"{method}:{url}:{params_repr}:{json_repr}:{headers_repr}"
            except (TypeError, ValueError) as e:
                logger.debug("Failed to serialize request arguments for deduplication key: %s", e)
                dedup_key = None

        if dedup_key:
            with self._in_flight_lock:
                if dedup_key in self._in_flight:
                    inflight = self._in_flight[dedup_key]
                else:
                    inflight = _InFlightRequest()
                    self._in_flight[dedup_key] = inflight
                    leader = True

            if not leader and inflight is not None:
                # Wait for leader thread's request to complete
                inflight.event.wait()
                if inflight.error is not None:
                    raise inflight.error
                if inflight.response is not None:
                    return inflight.response

        try:
            attempt = 0
            refreshed_on_unauthorized = False
            cooldown_slept_until = 0.0
            while True:
                cooldown_deadline = 0.0
                self._wait_or_raise_server_cooldown(
                    scope, allow_wait=is_read_only, skip_until=cooldown_slept_until
                )
                if rate_limiter is not None:
                    rate_limiter()
                else:
                    self._apply_client_rate_limiting()
                self._wait_or_raise_server_cooldown(
                    scope, allow_wait=is_read_only, skip_until=cooldown_slept_until
                )
                can_retry = is_read_only and attempt < max_retries
                try:
                    logger.debug("API Request: %s %s", method, url)
                    response = self.session.request(method, url, headers=headers.copy(), **kwargs)
                except (
                    requests.ConnectionError,
                    requests.Timeout,
                    requests.exceptions.ChunkedEncodingError,
                ) as error:
                    if not can_retry:
                        raise
                    logger.warning("Transient network error: %s", error)
                    delay = None
                else:
                    self._update_quotas(response)
                    status = response.status_code
                    logger.debug("API Response: %s %s", status, url)
                    if 300 <= status < 400:
                        response.close()
                        raise requests.HTTPError(
                            f"Nexus API returned an unexpected redirect (HTTP {status})",
                            response=response,
                        )
                    if status == 401 and tokens and access_token and not refreshed_on_unauthorized:
                        refreshed_on_unauthorized = True
                        response.close()
                        tokens = refresh_oauth_tokens(tokens)
                        new_token = tokens.get("access_token") if tokens else None
                        if new_token and new_token != access_token:
                            access_token = new_token
                            headers["Authorization"] = f"Bearer {access_token}"
                            continue
                    if status in (429, 502, 503, 504):
                        delay = retry_after_seconds(response.headers.get("Retry-After"))
                        if delay is None and status == 429:
                            delay = 60.0 if not can_retry else (2**attempt + random.uniform(0, 1))
                        response.close()
                        if delay is not None:
                            cooldown_deadline = time.monotonic() + delay
                            is_hard_cooldown = (not can_retry) or delay > 60.0
                            with self._quota_lock:
                                target_map = (
                                    self._server_cooldowns
                                    if is_hard_cooldown
                                    else self._short_retry_cooldowns
                                )
                                target_map[scope] = max(
                                    target_map.get(scope, 0.0),
                                    cooldown_deadline,
                                )
                        if not can_retry:
                            if status == 429:
                                raise RateLimitError("API request was rate limited (HTTP 429).")
                            response.raise_for_status()
                        if delay is not None and delay > 60.0:
                            raise RateLimitError("Nexus API requires a later retry.")
                    else:
                        response.raise_for_status()
                        _ = response.content  # Buffer the body for coalesced callers.
                        if leader and inflight is not None:
                            inflight.response = response
                        return response

                if delay is None:
                    delay = 2**attempt + random.uniform(0, 1)
                logger.warning("Retrying API request in %.2fs", delay)
                time.sleep(delay)
                cooldown_slept_until = max(cooldown_slept_until, cooldown_deadline)
                attempt += 1
        except Exception as e:
            if leader and inflight is not None:
                inflight.error = e
            raise
        finally:
            if leader and dedup_key:
                with self._in_flight_lock:
                    self._in_flight.pop(dedup_key, None)
                if inflight is not None:
                    inflight.event.set()

    def check_api_limits(
        self, request_fn: Callable[..., requests.Response] | None = None
    ) -> dict[str, Any]:
        """Fetches and returns current API limits and user info."""
        req = request_fn or self._request_with_backoff
        scope = _credential_scope()
        response = req("GET", "/users/validate.json", base_url=V1_BASE_URL)
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            raise ValueError("Nexus account response did not contain a name")
        daily_limit = response.headers.get("X-RL-Daily-Limit")
        hourly_limit = response.headers.get("X-RL-Hourly-Limit")
        result = {
            "user_id": data.get("user_id"),
            "name": data.get("name", "Unknown"),
            "is_premium": data.get("is_premium", False),
            "is_supporter": data.get("is_supporter", False),
            "email": data.get("email"),
            "profile_url": data.get("profile_url"),
            "avatar_url": data.get("avatar_url") or data.get("profile_url"),
            "daily_remaining": self.daily_remaining,
            "daily_limit": int(daily_limit) if daily_limit else None,
            "hourly_remaining": self.hourly_remaining,
            "hourly_limit": int(hourly_limit) if hourly_limit else None,
        }
        if scope == _credential_scope() and data["name"].strip():
            with self._quota_lock:
                self._account_name = (scope, time.monotonic(), data["name"].strip())
        return result

    def get_account_name(self) -> str:
        """Reuse recently validated identity for display; explicit validation stays fresh."""
        scope = _credential_scope()
        with self._quota_lock:
            cached = self._account_name
        if cached and cached[0] == scope and time.monotonic() - cached[1] < 300.0:
            return cached[2]
        return str(self.check_api_limits().get("name") or "")

    def validate_user(
        self, request_fn: Callable[..., requests.Response] | None = None
    ) -> dict[str, Any]:
        """Validate authenticated user credentials and return profile metadata."""
        return self.check_api_limits(request_fn=request_fn)

    def update_api_limits(self, request_fn: Callable[..., requests.Response] | None = None) -> None:
        """Fetches the current API limits using the validate endpoint."""
        req = request_fn or self._request_with_backoff
        try:
            req("GET", "/users/validate.json", base_url=V1_BASE_URL)
        except Exception as e:
            logger.debug("Failed to update API limits: %s", e)

    def log_api_limits(self, update_limits_fn: Callable[[], None] | None = None) -> None:
        """Logs the current API rate limits. Useful for batch operations."""
        if self.daily_remaining < 0 or self.hourly_remaining < 0:
            if update_limits_fn is not None:
                update_limits_fn()
            else:
                self.update_api_limits()

        import dunamodmanager.core.api as api_pkg

        log = getattr(api_pkg, "logger", logger)

        if self.daily_remaining >= 0 and self.hourly_remaining >= 0:
            log.debug(
                f"API Limits Remaining - Daily: {self.daily_remaining}, "
                f"Hourly: {self.hourly_remaining}"
            )
            if self.daily_remaining < 50 or self.hourly_remaining < 10:
                log.warning(
                    f"Low API rate limits - Daily: {self.daily_remaining}, "
                    f"Hourly: {self.hourly_remaining}"
                )
        else:
            log.debug("API Limits Remaining: Unknown (No rate-limited endpoints hit yet)")

    def close(self) -> None:
        """Close the underlying requests Session and release connection pools."""
        if hasattr(self, "session") and self.session:
            try:
                self.session.close()
            except Exception as e:
                logger.debug("Error closing HTTP session: %s", e)
