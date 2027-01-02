import errno
import fcntl
import hashlib
import hmac
import json
import logging
import os
import secrets
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from dunamodmanager.core.constants.network import (
    KEYRING_GITHUB_TOKEN,
    KEYRING_OAUTH_ACCESS_TOKEN,
    KEYRING_OAUTH_REFRESH_TOKEN,
    KEYRING_SERVICE,
    KEYRING_USERNAME,
)
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.xdg import xdg_config_home

logger = logging.getLogger(__name__)


def _get_keyring() -> Any:
    kr = globals().get("keyring")
    if kr is None:
        import keyring as kr
    return kr


def _get_password_delete_error() -> type[Exception]:
    err_cls = globals().get("PasswordDeleteError")
    if err_cls is None:
        from keyring.errors import PasswordDeleteError

        return PasswordDeleteError
    return err_cls


_KEYRING_THREAD_LOCK = threading.RLock()
_credential_cache: dict[str, str] = {}
_scope_cache: dict[tuple[str, bytes], tuple[bytes, str]] = {}
_scope_cache_generation: int = 0
_MAX_SCOPE_CACHE_ENTRIES: int = 8
_PROCESS_SCOPE_SALT: bytes = secrets.token_bytes(32)
_SCOPE_KDF_N: int = 16384
_SCOPE_KDF_R: int = 8
_SCOPE_KDF_P: int = 1
_SCOPE_DKLEN: int = 32
_KEYRING_OAUTH_METADATA = "nexus_oauth_metadata"
_OAUTH_KEYRING_SLOTS: dict[str, str] = {
    "access": KEYRING_OAUTH_ACCESS_TOKEN,
    "refresh": KEYRING_OAUTH_REFRESH_TOKEN,
    "metadata": _KEYRING_OAUTH_METADATA,
}


def _invalidate_scope_cache() -> None:
    """Clear memoized credential scopes under _KEYRING_THREAD_LOCK."""
    global _scope_cache_generation
    _scope_cache.clear()
    _scope_cache_generation += 1


def derive_credential_scope(
    namespace: str,
    secret: str | None,
    *,
    salt: bytes | None = None,
) -> str:
    """Derive an opaque scope key without retaining secrets in caller caches."""
    if not secret:
        return f"{namespace}:anonymous"
    secret_bytes = secret.encode("utf-8")
    effective_salt = _PROCESS_SCOPE_SALT if salt is None else salt
    cache_key = (namespace, effective_salt)
    with _KEYRING_THREAD_LOCK:
        cached = _scope_cache.get(cache_key)
        if cached is not None and hmac.compare_digest(cached[0], secret_bytes):
            return cached[1]
        generation = _scope_cache_generation
    kdf_salt = b"dmm-scope:" + namespace.encode("utf-8") + b":" + effective_salt
    digest = hashlib.scrypt(
        secret_bytes,
        salt=kdf_salt,
        n=_SCOPE_KDF_N,
        r=_SCOPE_KDF_R,
        p=_SCOPE_KDF_P,
        dklen=_SCOPE_DKLEN,
    ).hex()
    scope_id = f"{namespace}:{digest}"
    with _KEYRING_THREAD_LOCK:
        if _scope_cache_generation == generation:
            if len(_scope_cache) >= _MAX_SCOPE_CACHE_ENTRIES and cache_key not in _scope_cache:
                _scope_cache.pop(next(iter(_scope_cache)))
            _scope_cache[cache_key] = (secret_bytes, scope_id)
    return scope_id


def clear_cached_credentials() -> None:
    """Forget resolved secrets when credentials or the keyring backend change."""
    with _KEYRING_THREAD_LOCK:
        _credential_cache.clear()
        _invalidate_scope_cache()


def _read_keyring_password(username: str) -> str | None:
    with _KEYRING_THREAD_LOCK:
        if username not in _credential_cache:
            password = _get_keyring().get_password(KEYRING_SERVICE, username)
            if password is not None:
                _credential_cache[username] = password
        return _credential_cache.get(username)


def _read_keyring_password_live(username: str) -> str | None:
    with _KEYRING_THREAD_LOCK:
        password = _get_keyring().get_password(KEYRING_SERVICE, username)
        if password is None:
            _credential_cache.pop(username, None)
        else:
            _credential_cache[username] = password
        return password


def _store_keyring_password(username: str, password: str) -> None:
    with _KEYRING_THREAD_LOCK:
        _credential_cache.pop(username, None)
        _invalidate_scope_cache()
        _get_keyring().set_password(KEYRING_SERVICE, username, password)


def _delete_keyring_password(username: str) -> None:
    with _KEYRING_THREAD_LOCK:
        _credential_cache.pop(username, None)
        _invalidate_scope_cache()
        _get_keyring().delete_password(KEYRING_SERVICE, username)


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
    dev_dir = xdg_config_home() / "dunamodmanager"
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


@contextmanager
def _dev_keyring_lock(lock_file: Path) -> Iterator[None]:
    """Open and lock a regular dev keyring lock file without following symlinks."""
    lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise OSError(
                errno.EINVAL,
                f"Dev keyring lock path is not a regular file: {lock_file}",
            )
        try:
            os.fchmod(lock_fd, 0o600)
        except OSError as err:
            logger.debug("Failed setting 0600 permissions on lock file %s: %s", lock_file, err)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _save_dev_keyring(data: dict[str, str], acquire_lock: bool = True) -> None:
    """Atomically save dev keyring data with private 0600 mode and error propagation."""
    target = _get_dev_keyring_file()
    if not acquire_lock:
        atomic_write_json(target, data, indent=2, mode=0o600)
        return

    lock_file = target.with_name(target.name + ".lock")
    with _KEYRING_THREAD_LOCK, _dev_keyring_lock(lock_file):
        atomic_write_json(target, data, indent=2, mode=0o600)


def _update_dev_keyring(updater: Callable[[dict[str, str]], bool | None]) -> dict[str, str]:
    """Atomically execute a read-modify-write update across threads and processes."""
    target = _get_dev_keyring_file()
    lock_file = target.with_name(target.name + ".lock")
    with _KEYRING_THREAD_LOCK, _dev_keyring_lock(lock_file):
        data = _read_dev_keyring(target)
        if updater(data) is not False:
            _save_dev_keyring(data, acquire_lock=False)
            _invalidate_scope_cache()
        return data


def get_api_key() -> str | None:
    """Retrieve the API key from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():
        return _load_dev_keyring().get("api_key")
    try:
        key = _read_keyring_password(KEYRING_USERNAME)
        return key.strip() if key else None
    except Exception as e:
        logger.debug("Failed reading API key from keyring: %s", type(e).__name__)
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
    except _get_password_delete_error() as e:
        logger.debug("API key not present in keyring during delete: %s", type(e).__name__)


def get_github_token() -> str | None:
    """Retrieve the GitHub Personal Access Token from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():
        val = _load_dev_keyring().get("github_token")
        return val.strip() if val else None
    try:
        token = _read_keyring_password(KEYRING_GITHUB_TOKEN)
        return token.strip() if token else None
    except Exception as e:
        logger.debug("Failed reading GitHub token from keyring: %s", type(e).__name__)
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
    except _get_password_delete_error() as e:
        logger.debug("GitHub token not present in keyring during delete: %s", type(e).__name__)


def _get_oauth_tokens_from_keyring(*, use_cache: bool) -> dict[str, Any] | None:
    reader = _read_keyring_password if use_cache else _read_keyring_password_live
    try:
        with _KEYRING_THREAD_LOCK:
            access_token = reader(KEYRING_OAUTH_ACCESS_TOKEN)
            refresh_token = reader(KEYRING_OAUTH_REFRESH_TOKEN)
            if access_token or refresh_token:
                metadata = reader(_KEYRING_OAUTH_METADATA)
            else:
                metadata = None
                if not use_cache:
                    _credential_cache.pop(_KEYRING_OAUTH_METADATA, None)
        return _oauth_credentials(access_token, refresh_token, metadata)
    except Exception as e:
        logger.debug("Failed reading OAuth tokens from keyring: %s", type(e).__name__)
        return None


def get_oauth_tokens() -> dict[str, Any] | None:
    """Retrieve stored OAuth tokens from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():
        data = _load_dev_keyring()
        return _oauth_credentials(
            data.get("oauth_access_token"),
            data.get("oauth_refresh_token"),
            data.get("oauth_metadata"),
        )
    return _get_oauth_tokens_from_keyring(use_cache=True)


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
            logger.debug("Failed reading OAuth metadata: %s", type(error).__name__)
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
        entry_labels: list[str] = []
        updates: dict[str, str | None] = {}
        if access_token:
            entry_labels.extend(("access", "metadata"))
            updates["access"] = access_token.strip()
            updates["metadata"] = metadata
        if refresh_token:
            entry_labels.append("refresh")
            updates["refresh"] = refresh_token.strip()
        elif access_token:
            entry_labels.append("refresh")
            updates["refresh"] = None
        previous = {
            entry_label: _get_keyring().get_password(
                KEYRING_SERVICE, _OAUTH_KEYRING_SLOTS[entry_label]
            )
            for entry_label in entry_labels
        }
        attempted: list[str] = []
        try:
            for entry_label in entry_labels:
                slot = _OAUTH_KEYRING_SLOTS[entry_label]
                value = updates[entry_label]
                attempted.append(entry_label)
                _credential_cache.pop(slot, None)
                if value is not None:
                    _store_keyring_password(slot, value)
                elif previous[entry_label] is not None:
                    _delete_keyring_password(slot)
        except Exception:
            for entry_label in reversed(attempted):
                slot = _OAUTH_KEYRING_SLOTS[entry_label]
                try:
                    old_value = previous[entry_label]
                    if _get_keyring().get_password(KEYRING_SERVICE, slot) == old_value:
                        continue
                    if old_value is None:
                        _delete_keyring_password(slot)
                    else:
                        _store_keyring_password(slot, old_value)
                except Exception as rollback_err:
                    logger.error(
                        "Could not restore OAuth keyring %s entry: %s",
                        entry_label,
                        type(rollback_err).__name__,
                    )
            raise


def _apply_oauth_tokens_to_dict(
    data: dict[str, str],
    access_token: str,
    refresh_token: str,
    metadata: str,
) -> None:
    if access_token:
        data["oauth_access_token"] = access_token.strip()
        data["oauth_metadata"] = metadata
    if refresh_token:
        data["oauth_refresh_token"] = refresh_token.strip()
    elif access_token:
        data.pop("oauth_refresh_token", None)


def store_refreshed_oauth_tokens(
    previous: dict[str, Any], refreshed: dict[str, Any], client_id: str
) -> dict[str, Any] | None:
    """Store refresh results only while the credentials used for refresh are current."""
    access_token = refreshed["access_token"]
    refresh_token = refreshed.get("refresh_token") or previous["refresh_token"]
    expires_at = refreshed["expires_at"]

    if _is_dev_plaintext_keyring():
        result: dict[str, Any] | None = None

        def _update(data: dict[str, str]) -> bool:
            nonlocal result
            current = _oauth_credentials(
                data.get("oauth_access_token"),
                data.get("oauth_refresh_token"),
                data.get("oauth_metadata"),
            )
            if current != previous:
                result = current
                return False
            logger.warning(
                "Storing OAuth tokens in plaintext dev keyring (DMM_DEV_PLAINTEXT_KEYRING active)"
            )
            metadata = json.dumps({"expires_at": expires_at, "client_id": client_id})
            _apply_oauth_tokens_to_dict(data, access_token, refresh_token, metadata)
            result = _oauth_credentials(
                data.get("oauth_access_token"),
                data.get("oauth_refresh_token"),
                data.get("oauth_metadata"),
            )
            return True

        _update_dev_keyring(_update)
        return result

    with _KEYRING_THREAD_LOCK:
        current = _get_oauth_tokens_from_keyring(use_cache=False)
        if current != previous:
            return current
        set_oauth_tokens(
            access_token,
            refresh_token,
            expires_at=expires_at,
            client_id=client_id,
        )
        return _get_oauth_tokens_from_keyring(use_cache=False)


def clear_oauth_tokens() -> None:
    """Remove OAuth tokens from the OS keyring or dev plaintext fallback."""
    if _is_dev_plaintext_keyring():

        def _update(data: dict[str, str]) -> None:
            data.pop("oauth_access_token", None)
            data.pop("oauth_refresh_token", None)
            data.pop("oauth_metadata", None)

        _update_dev_keyring(_update)
        return
    first_error: Exception | None = None
    with _KEYRING_THREAD_LOCK:
        for entry_label in ("access", "refresh", "metadata"):
            try:
                _delete_keyring_password(_OAUTH_KEYRING_SLOTS[entry_label])
            except _get_password_delete_error() as e:
                logger.debug(
                    "OAuth %s entry not present in keyring during delete: %s",
                    entry_label,
                    type(e).__name__,
                )
            except Exception as e:
                logger.debug(
                    "Failed deleting OAuth %s entry from keyring: %s",
                    entry_label,
                    type(e).__name__,
                )
                if first_error is None:
                    first_error = e
    if first_error is not None:
        raise first_error


def has_valid_credentials() -> bool:
    """Return True if an API key or OAuth access token is stored."""
    if get_api_key():
        return True
    tokens = get_oauth_tokens()
    return bool(tokens and tokens.get("access_token"))


def __getattr__(name: str) -> Any:
    if name == "keyring":
        import keyring

        return keyring
    if name == "PasswordDeleteError":
        from keyring.errors import PasswordDeleteError

        return PasswordDeleteError
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
