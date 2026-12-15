import fcntl
import json
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import keyring

from dunamodmanager.core.api.constants import (
    KEYRING_GITHUB_TOKEN,
    KEYRING_OAUTH_ACCESS_TOKEN,
    KEYRING_OAUTH_REFRESH_TOKEN,
    KEYRING_SERVICE,
    KEYRING_USERNAME,
)
from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

_KEYRING_THREAD_LOCK = threading.RLock()
_credential_cache: dict[str, str] = {}
_KEYRING_OAUTH_METADATA = "nexus_oauth_metadata"


def clear_cached_credentials() -> None:
    """Forget resolved secrets when credentials or the keyring backend change."""
    with _KEYRING_THREAD_LOCK:
        _credential_cache.clear()


def _read_keyring_password(username: str) -> str | None:
    with _KEYRING_THREAD_LOCK:
        if username not in _credential_cache:
            password = keyring.get_password(KEYRING_SERVICE, username)
            if password is not None:
                _credential_cache[username] = password
        return _credential_cache.get(username)


def _store_keyring_password(username: str, password: str) -> None:
    with _KEYRING_THREAD_LOCK:
        _credential_cache.pop(username, None)
        keyring.set_password(KEYRING_SERVICE, username, password)


def _delete_keyring_password(username: str) -> None:
    with _KEYRING_THREAD_LOCK:
        _credential_cache.pop(username, None)
        keyring.delete_password(KEYRING_SERVICE, username)


def _is_truthy(val: str | None) -> bool:
    """Evaluate whether an environment variable string represents a truthy flag."""
    if not val:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on")


def _is_dev_plaintext_keyring() -> bool:
    """Check if dev plaintext keyring mode is enabled (Docker / headless dev only).

    Explicit DMM_DEV_PLAINTEXT_KEYRING opt-in or opt-out takes precedence over
    the container environment flag DMM_DEV_CONTAINER.
    """
    env_val = os.environ.get("DMM_DEV_PLAINTEXT_KEYRING")
    if env_val is not None:
        return _is_truthy(env_val)
    return _is_truthy(os.environ.get("DMM_DEV_CONTAINER"))


def _get_dev_keyring_file() -> Path:
    """Return the path to the dev plaintext credentials file."""
    config_dir_env = os.environ.get("XDG_CONFIG_HOME")
    if config_dir_env:
        base_dir = Path(config_dir_env)
    else:
        base_dir = Path.home() / ".config"
    dev_dir = base_dir / "dunamodmanager"
    dev_dir.mkdir(parents=True, exist_ok=True)
    return dev_dir / ".dev_keyring.json"


def _read_dev_keyring(target: Path) -> dict[str, str]:
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            target.lstat()
        except FileNotFoundError:
            return {}
        raise
    if not isinstance(data, dict) or not all(isinstance(value, str) for value in data.values()):
        raise ValueError("Development keyring must contain a JSON object with string values")
    return data


def _load_dev_keyring() -> dict[str, str]:
    target = _get_dev_keyring_file()
    with _KEYRING_THREAD_LOCK:
        try:
            return _read_dev_keyring(target)
        except (OSError, ValueError) as e:
            logger.debug("Error reading dev plaintext keyring at %s: %s", target, e)
            return {}


def _save_dev_keyring(data: dict[str, str], acquire_lock: bool = True) -> None:
    """Atomically save dev keyring data with private 0600 mode and error propagation."""
    target = _get_dev_keyring_file()
    if not acquire_lock:
        atomic_write_json(target, data, indent=2, mode=0o600)
        return

    lock_file = target.with_name(target.name + ".lock")
    with _KEYRING_THREAD_LOCK:
        lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.fchmod(lock_fd, 0o600)
            except OSError as err:
                logger.debug("Failed setting 0600 permissions on lock file %s: %s", lock_file, err)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                atomic_write_json(target, data, indent=2, mode=0o600)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _update_dev_keyring(updater: Callable[[dict[str, str]], None]) -> dict[str, str]:
    """Atomically execute a read-modify-write update across threads and processes."""
    target = _get_dev_keyring_file()
    lock_file = target.with_name(target.name + ".lock")
    with _KEYRING_THREAD_LOCK:
        lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.fchmod(lock_fd, 0o600)
            except OSError as err:
                logger.debug("Failed setting 0600 permissions on lock file %s: %s", lock_file, err)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                data = _read_dev_keyring(target)
                updater(data)
                _save_dev_keyring(data, acquire_lock=False)
                return data
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def get_api_key() -> str | None:
    """Retrieve the API key from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():
        return _load_dev_keyring().get("api_key")
    try:
        key = _read_keyring_password(KEYRING_USERNAME)
        return key.strip() if key else None
    except Exception as e:
        logger.debug("Failed reading API key from keyring: %s", e)
        return None


def set_api_key(api_key: str) -> None:
    """Securely store the API key in the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():
        logger.warning(
            "Storing API key in plaintext dev keyring (DMM_DEV_PLAINTEXT_KEYRING active)"
        )

        def _update(data: dict[str, str]) -> None:
            data["api_key"] = api_key.strip()

        _update_dev_keyring(_update)
        return
    _store_keyring_password(KEYRING_USERNAME, api_key.strip())


def delete_api_key() -> None:
    """Remove the API key from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():

        def _update(data: dict[str, str]) -> None:
            data.pop("api_key", None)

        _update_dev_keyring(_update)
        return
    try:
        _delete_keyring_password(KEYRING_USERNAME)
    except Exception as e:
        logger.debug("Failed deleting API key from keyring (may not exist): %s", e)


def get_github_token() -> str | None:
    """Retrieve the GitHub Personal Access Token from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():
        val = _load_dev_keyring().get("github_token")
        return val.strip() if val else None
    try:
        token = _read_keyring_password(KEYRING_GITHUB_TOKEN)
        return token.strip() if token else None
    except Exception as e:
        logger.debug("Failed reading GitHub token from keyring: %s", e)
        return None


def set_github_token(token: str) -> None:
    """Securely store the GitHub Personal Access Token in the OS keyring or dev fallback."""
    cleaned = token.strip()
    if not cleaned:
        delete_github_token()
        return
    if _is_dev_plaintext_keyring():
        logger.warning(
            "Storing GitHub token in plaintext dev keyring (DMM_DEV_PLAINTEXT_KEYRING active)"
        )

        def _update(data: dict[str, str]) -> None:
            data["github_token"] = cleaned

        _update_dev_keyring(_update)
        return
    _store_keyring_password(KEYRING_GITHUB_TOKEN, cleaned)


def delete_github_token() -> None:
    """Remove the GitHub Personal Access Token from the OS keyring or dev fallback."""
    if _is_dev_plaintext_keyring():

        def _update(data: dict[str, str]) -> None:
            data.pop("github_token", None)

        _update_dev_keyring(_update)
        return
    try:
        _delete_keyring_password(KEYRING_GITHUB_TOKEN)
    except Exception as e:
        logger.debug("Failed deleting GitHub token from keyring (may not exist): %s", e)


def get_oauth_tokens() -> dict[str, Any] | None:
    """Retrieve stored OAuth tokens from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():
        data = _load_dev_keyring()
        return _oauth_credentials(
            data.get("oauth_access_token"),
            data.get("oauth_refresh_token"),
            data.get("oauth_metadata"),
        )
    try:
        with _KEYRING_THREAD_LOCK:
            access_token = _read_keyring_password(KEYRING_OAUTH_ACCESS_TOKEN)
            refresh_token = _read_keyring_password(KEYRING_OAUTH_REFRESH_TOKEN)
            metadata = (
                _read_keyring_password(_KEYRING_OAUTH_METADATA)
                if access_token or refresh_token
                else None
            )
        return _oauth_credentials(access_token, refresh_token, metadata)
    except Exception as e:
        logger.debug("Failed reading OAuth tokens from keyring: %s", e)
        return None


def _oauth_credentials(
    access_token: str | None, refresh_token: str | None, metadata: str | None
) -> dict[str, Any] | None:
    if not access_token and not refresh_token:
        return None
    tokens: dict[str, Any] = {
        "access_token": (access_token or "").strip(),
        "refresh_token": (refresh_token or "").strip(),
    }
    if metadata:
        try:
            details = json.loads(metadata)
            if isinstance(details, dict):
                expires_at = details.get("expires_at")
                if isinstance(expires_at, (int, float)):
                    tokens["expires_at"] = expires_at
                client_id = details.get("client_id")
                if isinstance(client_id, str) and client_id:
                    tokens["client_id"] = client_id
        except ValueError as error:
            logger.debug("Failed reading OAuth metadata: %s", error)
    return tokens


def set_oauth_tokens(
    access_token: str,
    refresh_token: str = "",
    *,
    expires_at: float | None = None,
    client_id: str | None = None,
) -> None:
    """Store OAuth access and refresh tokens in OS keyring or dev plaintext fallback."""
    metadata = json.dumps({"expires_at": expires_at, "client_id": client_id})
    if _is_dev_plaintext_keyring():
        logger.warning(
            "Storing OAuth tokens in plaintext dev keyring (DMM_DEV_PLAINTEXT_KEYRING active)"
        )

        def _update(data: dict[str, str]) -> None:
            if access_token:
                data["oauth_access_token"] = access_token.strip()
                data["oauth_metadata"] = metadata
            if refresh_token:
                data["oauth_refresh_token"] = refresh_token.strip()
            elif access_token:
                data.pop("oauth_refresh_token", None)

        _update_dev_keyring(_update)
        return
    with _KEYRING_THREAD_LOCK:
        updates: dict[str, str | None] = {}
        if access_token:
            updates[KEYRING_OAUTH_ACCESS_TOKEN] = access_token.strip()
            updates[_KEYRING_OAUTH_METADATA] = metadata
        if refresh_token:
            updates[KEYRING_OAUTH_REFRESH_TOKEN] = refresh_token.strip()
        elif access_token:
            updates[KEYRING_OAUTH_REFRESH_TOKEN] = None
        previous = {name: keyring.get_password(KEYRING_SERVICE, name) for name in updates}
        attempted = []
        try:
            for name, value in updates.items():
                attempted.append(name)
                _credential_cache.pop(name, None)
                if value is not None:
                    _store_keyring_password(name, value)
                elif previous[name] is not None:
                    _delete_keyring_password(name)
        except Exception:
            for name in reversed(attempted):
                try:
                    old_value = previous[name]
                    if keyring.get_password(KEYRING_SERVICE, name) == old_value:
                        continue
                    if old_value is None:
                        _delete_keyring_password(name)
                    else:
                        _store_keyring_password(name, old_value)
                except Exception:
                    logger.error("Could not restore OAuth keyring entry %s", name)
            raise


def store_refreshed_oauth_tokens(
    previous: dict[str, Any], refreshed: dict[str, Any], client_id: str
) -> dict[str, Any] | None:
    """Store refresh results only while the credentials used for refresh are current."""
    with _KEYRING_THREAD_LOCK:
        current = get_oauth_tokens()
        if current != previous:
            return current
        set_oauth_tokens(
            refreshed["access_token"],
            refreshed.get("refresh_token") or previous["refresh_token"],
            expires_at=refreshed["expires_at"],
            client_id=client_id,
        )
        return get_oauth_tokens()


def clear_oauth_tokens() -> None:
    """Remove OAuth tokens from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():

        def _update(data: dict[str, str]) -> None:
            data.pop("oauth_access_token", None)
            data.pop("oauth_refresh_token", None)
            data.pop("oauth_metadata", None)

        _update_dev_keyring(_update)
        return
    with _KEYRING_THREAD_LOCK:
        for key_name in (
            KEYRING_OAUTH_ACCESS_TOKEN,
            KEYRING_OAUTH_REFRESH_TOKEN,
            _KEYRING_OAUTH_METADATA,
        ):
            try:
                _delete_keyring_password(key_name)
            except Exception as e:
                logger.debug("Failed deleting OAuth token %s from keyring: %s", key_name, e)


def has_valid_credentials() -> bool:
    """Return True if an API key or OAuth access token is stored."""
    if get_api_key():
        return True
    tokens = get_oauth_tokens()
    return bool(tokens and tokens.get("access_token"))
