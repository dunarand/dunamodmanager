"""Nexus failures preserve snapshots and reusable identity avoids redundant reads."""

from contextlib import closing
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.api.transport import RateLimitError, TransportHandler
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.nxm_service import NxmService
from tests.nexus_payloads import http_json_response as response
from tests.nexus_payloads import nexus_file as mod_file
from tests.nexus_payloads import nexus_metadata as mod_metadata


@pytest.fixture
def credentials(monkeypatch):
    state = {"key": "test-key"}
    monkeypatch.setattr("dunamodmanager.core.api.get_api_key", lambda: state["key"])
    monkeypatch.setattr("dunamodmanager.core.api.get_oauth_tokens", lambda: None)
    return state


@pytest.mark.parametrize("server_delay", ["120", formatdate(1_700_000_120, usegmt=True)])
def test_long_server_cooldown_defers_other_requests_without_early_retry(
    monkeypatch, credentials, server_delay
):
    now = [1_700_000_000.0]
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.time", lambda: now[0])
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.monotonic", lambda: now[0])
    sleep = Mock()
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.sleep", sleep)
    with closing(TransportHandler()) as transport:
        send = Mock(
            side_effect=[response(429, headers={"Retry-After": server_delay}), response(200)]
        )
        monkeypatch.setattr(transport.session, "request", send)
        with pytest.raises(RateLimitError):
            transport._request_with_backoff("GET", "/first")
        now[0] += 119
        with pytest.raises(RateLimitError):
            transport._request_with_backoff("GET", "/different")
        assert send.call_count == 1
        sleep.assert_not_called()
        now[0] += 2
        assert transport._request_with_backoff("GET", "/different").status_code == 200
        assert send.call_count == 2


def test_account_display_reuses_fresh_identity_but_revalidates_changes(monkeypatch, credentials):
    now = [100.0]
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.monotonic", lambda: now[0])
    with closing(TransportHandler()) as transport:
        send = Mock(
            side_effect=[
                response(200, {"name": "First User"}),
                response(200, {"name": "Renamed User"}),
                response(200, {"name": "Other User"}),
                response(200, {"name": "Fresh User"}),
            ]
        )
        monkeypatch.setattr(transport.session, "request", send)
        assert transport.check_api_limits()["name"] == "First User"
        assert transport.get_account_name() == "First User"
        assert send.call_count == 1
        assert transport.validate_user()["name"] == "Renamed User"
        assert transport.get_account_name() == "Renamed User"
        credentials["key"] = "different-key"
        assert transport.get_account_name() == "Other User"
        now[0] += 301
        assert transport.get_account_name() == "Fresh User"
        assert send.call_count == 4


def test_bad_account_response_does_not_replace_validated_name(monkeypatch, credentials):
    with closing(TransportHandler()) as transport:
        send = Mock(side_effect=[response(200, {"name": "Saved User"}), response(200, {})])
        monkeypatch.setattr(transport.session, "request", send)
        transport.validate_user()
        with pytest.raises(ValueError):
            transport.validate_user()
        assert transport.get_account_name() == "Saved User"
        assert send.call_count == 2


@pytest.mark.parametrize(
    "broken", [{}, {"files": [{}]}, {"files": [mod_file(file_id=42, file_name="test-mod.zip")]}]
)
def test_nxm_invalid_files_keep_cached_records_and_chain(isolated_db, broken):
    db = isolated_db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    db.save_mod_files(
        "test_game",
        identity.mod_uid,
        [mod_file(file_id=42, file_name="test-mod.zip")],
        [{"old_file_id": "1", "new_file_id": "42"}],
    )
    before = [dict(row) for row in db.get_mod_files_all("test_game", identity.mod_uid)]
    edges = [dict(row) for row in db.get_mod_file_updates("test_game", identity.mod_uid)]
    api = SimpleNamespace(get_mod_files=Mock(return_value=broken))
    notify = Mock()
    with closing(NxmService(db, api=api)) as service:
        service.handle_nxm_url("nxm://test_game/mods/100/files/42", on_error=notify)
    notify.assert_called_once()
    assert [dict(row) for row in db.get_mod_files_all("test_game", identity.mod_uid)] == before
    assert [dict(row) for row in db.get_mod_file_updates("test_game", identity.mod_uid)] == edges


@pytest.mark.parametrize("bad", [{}, {"name": "Partial"}, requests.ConnectionError("offline")])
def test_nxm_metadata_repair_keeps_good_fields_on_failure(isolated_db, bad):
    db = isolated_db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    db.save_mod_metadata("test_game", identity.mod_uid, mod_metadata(category_id=None))
    before = dict(db.get_mod_metadata("test_game", identity.mod_uid))
    read = Mock(side_effect=bad) if isinstance(bad, Exception) else Mock(return_value=bad)
    with closing(NxmService(db)) as service, pytest.raises((ValueError, requests.ConnectionError)):
        service._ensure_mod_metadata(
            SimpleNamespace(get_mod=read), SimpleNamespace(), "test_game", identity.mod_uid
        )
    assert dict(db.get_mod_metadata("test_game", identity.mod_uid)) == before


def test_duplicate_nxm_uses_existing_archive_without_network(isolated_db, monkeypatch, tmp_path):
    db = isolated_db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    db.save_mod_files(
        "test_game", identity.mod_uid, [mod_file(file_id=42, file_name="test-mod.zip")]
    )
    db.save_downloaded_archive("test_game", identity.mod_uid, "42", "test-mod.zip", 1, "")
    (tmp_path / "test-mod.zip").write_bytes(b"archive")
    monkeypatch.setattr(
        "dunamodmanager.core.services.nxm_service.config.get_game_download_dir", lambda _: tmp_path
    )
    read = Mock(side_effect=ValueError("remote read"))
    api = SimpleNamespace(get_mod_files=read)
    notify = Mock()
    with closing(NxmService(db, api=api)) as service:
        service.handle_nxm_url("nxm://test_game/mods/100/files/42", on_error=notify)
        read.assert_not_called()
        assert "already downloaded" in notify.call_args.args[0]
        (tmp_path / "test-mod.zip").unlink()
        service.handle_nxm_url("nxm://test_game/mods/100/files/42", on_error=notify)
        read.assert_called_once()
        assert "remote read" in notify.call_args.args[0]


@pytest.mark.parametrize(
    ("daily", "hourly", "allowed"), [(0, 10, True), (10, 0, True), (0, 0, False), (-1, -1, True)]
)
def test_nxm_quota_uses_hourly_fallback(isolated_db, daily, hourly, allowed):
    read = Mock(return_value={"files": [], "file_updates": []})
    api = SimpleNamespace(get_mod_files=read, daily_remaining=daily, hourly_remaining=hourly)
    notify = Mock()
    with closing(NxmService(isolated_db, api=api)) as service:
        service.handle_nxm_url("nxm://test_game/mods/100/files/42", on_error=notify)
    assert read.call_count == int(allowed)
    assert ("rate limit exceeded" in notify.call_args.args[0]) is (not allowed)


@pytest.mark.parametrize("error_number", [13, 28])
def test_nxm_duplicate_cache_read_failure_notifies_without_remote_request(
    isolated_db, monkeypatch, error_number
):
    read = Mock()
    monkeypatch.setattr(
        isolated_db,
        "get_mod_files_all",
        Mock(side_effect=OSError(error_number, "cache unavailable")),
    )
    notify = Mock()
    with closing(NxmService(isolated_db, api=SimpleNamespace(get_mod_files=read))) as service:
        service.handle_nxm_url("nxm://test_game/mods/100/files/42", on_error=notify)
    notify.assert_called_once()
    assert "cache unavailable" in notify.call_args.args[0]
    read.assert_not_called()


def test_backing_off_request_observes_cooldown_from_other_operation(monkeypatch, credentials):
    with closing(TransportHandler()) as transport:
        send = Mock(
            side_effect=[
                requests.ConnectionError("offline"),
                response(429, headers={"Retry-After": "120"}),
            ]
        )
        monkeypatch.setattr(transport.session, "request", send)

        def interleave(_seconds):
            with pytest.raises(RateLimitError):
                transport._request_with_backoff("GET", "/other", rate_limiter=lambda: None)

        monkeypatch.setattr("dunamodmanager.core.api.transport.time.sleep", interleave)
        with pytest.raises(RateLimitError):
            transport._request_with_backoff("GET", "/first", rate_limiter=lambda: None)
        assert send.call_count == 2


def test_exhausted_server_error_keeps_retry_after_deadline(monkeypatch, credentials):
    clock = [100.0]
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "dunamodmanager.core.api.transport.time.sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )
    with closing(TransportHandler()) as transport:
        send = Mock(
            side_effect=[response(503)] * 3 + [response(503, headers={"Retry-After": "120"})]
        )
        monkeypatch.setattr(transport.session, "request", send)
        with pytest.raises(requests.HTTPError):
            transport._request_with_backoff("GET", "/first", rate_limiter=lambda: None)
        with pytest.raises(RateLimitError):
            transport._request_with_backoff("GET", "/second", rate_limiter=lambda: None)
        assert send.call_count == 4
