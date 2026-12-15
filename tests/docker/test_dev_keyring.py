"""Unit tests for container / dev plaintext keyring fallback in auth.py."""

import concurrent.futures
import errno
import json
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.api.auth import (
    clear_oauth_tokens,
    delete_api_key,
    delete_github_token,
    get_api_key,
    get_github_token,
    get_oauth_tokens,
    has_valid_credentials,
    set_api_key,
    set_github_token,
    set_oauth_tokens,
)


def test_dev_plaintext_keyring_inactive_by_default(monkeypatch) -> None:
    """When DMM_DEV_PLAINTEXT_KEYRING is unset, calls delegate to system keyring."""
    monkeypatch.delenv("DMM_DEV_PLAINTEXT_KEYRING", raising=False)
    monkeypatch.delenv("DMM_DEV_CONTAINER", raising=False)

    with patch("keyring.get_password", return_value="prod_key") as mock_get:
        assert get_api_key() == "prod_key"
        mock_get.assert_called_once()

    with patch("keyring.set_password") as mock_set:
        set_api_key("new_key")
        mock_set.assert_called_once()


def test_dev_plaintext_keyring_explicit_opt_out(monkeypatch) -> None:
    """Explicit DMM_DEV_PLAINTEXT_KEYRING=0 opts out of plaintext keyring even in container."""
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "0")

    with patch("keyring.get_password", return_value="sys_key") as mock_get:
        assert get_api_key() == "sys_key"
        mock_get.assert_called_once()

    # Also test 'false'
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "false")
    with patch("keyring.set_password") as mock_set:
        set_api_key("sys_key_2")
        mock_set.assert_called_once()


def test_dev_plaintext_keyring_explicit_opt_in_outside_container(
    tmp_path: Path, monkeypatch
) -> None:
    """Explicit DMM_DEV_PLAINTEXT_KEYRING=1 activates dev keyring without container flag."""
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "1")
    monkeypatch.delenv("DMM_DEV_CONTAINER", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    set_api_key("opt_in_key")
    assert get_api_key() == "opt_in_key"


def test_dev_plaintext_keyring_roundtrip(tmp_path: Path, monkeypatch) -> None:
    """When dev plaintext keyring is active, credentials persist to JSON and roundtrip cleanly."""
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    # Initial state is empty
    assert get_api_key() is None
    assert get_github_token() is None
    assert get_oauth_tokens() is None
    assert not has_valid_credentials()

    # Store API key
    set_api_key("dev_secret_api_key")
    assert get_api_key() == "dev_secret_api_key"
    assert has_valid_credentials()

    # Verify JSON file was created with strict 0600 permissions
    keyring_file = tmp_path / "dunamodmanager" / ".dev_keyring.json"
    assert keyring_file.is_file()
    mode = stat.S_IMODE(keyring_file.stat().st_mode)
    assert mode == 0o600, f"Expected 0600, got {oct(mode)}"

    # Store GitHub token
    set_github_token("ghp_dev_token_12345")
    assert get_github_token() == "ghp_dev_token_12345"

    # Store OAuth tokens
    set_oauth_tokens("dev_access_123", "dev_refresh_456")
    tokens = get_oauth_tokens()
    assert tokens is not None
    assert tokens["access_token"] == "dev_access_123"
    assert tokens["refresh_token"] == "dev_refresh_456"

    # Delete API key only
    delete_api_key()
    assert get_api_key() is None
    # Still valid because OAuth access token exists
    assert has_valid_credentials()

    # Delete GitHub token
    delete_github_token()
    assert get_github_token() is None

    # Clear OAuth tokens
    clear_oauth_tokens()
    assert get_oauth_tokens() is None
    assert not has_valid_credentials()

    # Keyring file still retains 0600 mode
    assert stat.S_IMODE(keyring_file.stat().st_mode) == 0o600


def test_dev_plaintext_keyring_corrupt_file_is_preserved(tmp_path: Path, monkeypatch) -> None:
    """Reads tolerate corrupt JSON, while writes preserve the existing credentials file."""
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    monkeypatch.delenv("DMM_DEV_PLAINTEXT_KEYRING", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    keyring_file = tmp_path / "dunamodmanager" / ".dev_keyring.json"
    keyring_file.parent.mkdir(parents=True, exist_ok=True)
    keyring_file.write_text("NOT_VALID_JSON{", encoding="utf-8")

    assert get_api_key() is None
    assert get_oauth_tokens() is None

    # Refuse to overwrite unreadable credentials, then permit an explicit repair.
    with pytest.raises(json.JSONDecodeError):
        set_api_key("recovered_key")
    assert keyring_file.read_text(encoding="utf-8") == "NOT_VALID_JSON{"
    keyring_file.unlink()
    set_api_key("recovered_key")
    assert get_api_key() == "recovered_key"
    assert stat.S_IMODE(keyring_file.stat().st_mode) == 0o600


def test_dev_plaintext_keyring_atomic_failure_preserves_valid_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Injected write failure preserves prior valid JSON and restrictive permissions."""
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    set_api_key("sentinel_key")
    keyring_file = tmp_path / "dunamodmanager" / ".dev_keyring.json"
    assert keyring_file.is_file()
    assert stat.S_IMODE(keyring_file.stat().st_mode) == 0o600

    def enospc_dump(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(json, "dump", enospc_dump)

    with pytest.raises(OSError, match="No space left on device"):
        set_api_key("corrupted_overwrite")

    # Prior valid file is byte-for-byte intact
    assert get_api_key() == "sentinel_key"
    assert stat.S_IMODE(keyring_file.stat().st_mode) == 0o600


def test_dev_plaintext_keyring_concurrent_writes_no_lost_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent updates to different credential fields do not lose unrelated updates."""
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    def write_api_key():
        for i in range(10):
            set_api_key(f"api_key_val_{i}")

    def write_gh_token():
        for i in range(10):
            set_github_token(f"gh_token_val_{i}")

    def write_oauth():
        for i in range(10):
            set_oauth_tokens(f"access_{i}", f"refresh_{i}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        f1 = executor.submit(write_api_key)
        f2 = executor.submit(write_gh_token)
        f3 = executor.submit(write_oauth)
        concurrent.futures.wait([f1, f2, f3])

    # All three fields must be preserved in the resulting keyring
    assert get_api_key() == "api_key_val_9"
    assert get_github_token() == "gh_token_val_9"
    tokens = get_oauth_tokens()
    assert tokens is not None
    assert tokens["access_token"] == "access_9"
    assert tokens["refresh_token"] == "refresh_9"
