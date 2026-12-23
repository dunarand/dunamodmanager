"""Download ownership and representation integrity at interruption boundaries."""

import errno
import io
import json
import os
import sqlite3
import threading
import zipfile
from unittest.mock import MagicMock

import pytest
import requests

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.downloader import DownloadManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.services.offsite_service import OffsiteModService
from dunamodmanager.core.staging import get_mod_staging_dir
from tests.integration.identity_helpers import local_mod_identity


class Response:
    def __init__(self, chunks, status=200, headers=None):
        self.chunks = chunks
        self.status_code = status
        self.headers = headers or {"Content-Length": "3"}
        self.url = None
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, **kwargs):
        yield from self.chunks()


class QueuePass:
    """Drive the real scheduler exactly once without a timer."""

    def __init__(self, original_event: threading.Event | None = None) -> None:
        self.calls = 0
        self._original = original_event

    def wait(self, timeout: float | None = None) -> bool:
        self.calls += 1
        return self.calls > 1

    def is_set(self) -> bool:
        return self._original.is_set() if self._original is not None else False

    def set(self) -> None:
        if self._original is not None:
            self._original.set()


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: tmp_path)
    # Stop the background scheduler loop; individual tests drive actual scheduler passes.
    dm = DownloadManager(max_concurrent=0, max_retries=0)
    dm.stop()
    dm._stop_event = threading.Event()
    yield dm
    dm.stop()


def queue(manager, filename="archive.bin", *, source=ModSourceType.OFFSITE, url=None):
    db = DatabaseManager(config.db_path)
    provider_ids = {
        ModSourceType.GITHUB: "TestTeam/TestRepo",
        ModSourceType.NEXUS: "100",
        ModSourceType.THUNDERSTORE: "TestTeam/TestRepo",
    }
    reference = (
        ProviderModReference("test_game", source, provider_ids[source])
        if source != ModSourceType.OFFSITE
        else None
    )
    try:
        identity = (
            db.identities.get_or_create(reference)
            if reference
            else local_mod_identity(db, "test_game")
        )
    finally:
        db.close()
    return manager.queue_download(
        "test_game",
        identity.mod_uid,
        "1",
        url if url is not None else "https://example.invalid/archive",
        expected_filename=filename,
        reference=reference,
    )


@pytest.mark.parametrize(
    ("source", "origin", "cdn"),
    [
        (ModSourceType.GITHUB, "github.com", "release-assets.githubusercontent.com"),
        (ModSourceType.GITHUB, "github.com", "codeload.github.com"),
        (ModSourceType.NEXUS, "files.nexus-cdn.com", "cf-files.nexusmods.com"),
        (ModSourceType.THUNDERSTORE, "thunderstore.io", "gcdn.thunderstore.io"),
    ],
)
def test_provider_redirects_preserve_signed_urls_and_publish_archive(
    manager, monkeypatch, source, origin, cdn
):
    start = f"https://{origin}/download/archive.bin"
    relative = f"https://{origin}/download/relative.bin"
    signed = f"https://{cdn}/archive.bin?signature=test%2Fsignature&expires=123"
    job = queue(manager, source=source, url=start)
    redirects = [
        Response(lambda: [], status=302, headers={"location": "relative.bin"}),
        Response(lambda: [], status=307, headers={"Location": signed}),
    ]
    final = Response(lambda: [b"new"])
    final.url = signed
    calls = []

    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append(url)
        return {start: redirects[0], relative: redirects[1], signed: final}[url]

    monkeypatch.setattr(requests, "get", get)
    manager._download_worker(job)

    assert calls == [start, relative, signed]
    assert all(response.closed for response in [*redirects, final])
    assert job.status == "Completed"
    assert job.file_path.read_bytes() == b"new"


def test_nexus_download_encodes_raw_path_spaces(manager, monkeypatch):
    query = "?md5=test%2Fsignature%2bvalue&expires=123"
    start = f"https://cf-files.nexusmods.com/cdn/Test Archive%20Update.zip{query}"
    encoded = f"https://cf-files.nexusmods.com/cdn/Test%20Archive%20Update.zip{query}"
    job = queue(manager, source=ModSourceType.NEXUS, url=start, filename=None)
    response = Response(lambda: [b"new"])
    get = MagicMock(return_value=response)
    monkeypatch.setattr(requests, "get", get)

    manager._download_worker(job)

    assert [call.args[0] for call in get.call_args_list] == [encoded]
    assert job.status == "Completed"
    assert job.file_path.name == "Test Archive Update.zip"
    assert job.file_path.read_bytes() == b"new"


@pytest.mark.parametrize(
    ("source", "url"),
    [
        (ModSourceType.NEXUS, "https://cf-files.nexusmods.com /Test Archive.zip"),
        (ModSourceType.NEXUS, "https://cf-files.nexusmods.com/Test Archive.zip?md5=test value"),
        (ModSourceType.NEXUS, "https://cf-files.nexusmods.com/Test\t Archive.zip"),
        (ModSourceType.NEXUS, "https://cf-files.nexusmods.com/Test\\ Archive.zip"),
        (ModSourceType.NEXUS, "https://example.invalid/Test Archive.zip"),
        (ModSourceType.OFFSITE, "https://example.invalid/Test Archive.zip"),
    ],
)
def test_invalid_download_urls_with_spaces_are_never_contacted(manager, monkeypatch, source, url):
    job = queue(manager, source=source, url=url)
    get = MagicMock()
    monkeypatch.setattr(requests, "get", get)

    manager._download_worker(job)

    get.assert_not_called()
    assert job.status == "Error"
    assert job.file_path is None


@pytest.mark.parametrize("redirect", [False, True])
@pytest.mark.parametrize(
    "destination",
    [
        "http://github.com/archive.bin",
        "https://github.com.example.invalid/archive.bin",
        "https://github.com@release-assets.githubusercontent.com/archive.bin",
        "https://github.com:444/archive.bin",
        "https://gcdn.thunderstore.io/archive.bin",
        "http://127.0.0.1:8765/archives/100/1/archive.bin",
    ],
)
def test_unauthorized_download_destination_is_never_contacted(
    manager, monkeypatch, tmp_path, destination, redirect
):
    start = "https://github.com/download/archive.bin"
    job = queue(manager, source=ModSourceType.GITHUB, url=start if redirect else destination)
    calls = []
    response = Response(lambda: [b"new"], status=302, headers={"Location": destination})

    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append(url)
        return response

    monkeypatch.setattr(requests, "get", get)
    manager._download_worker(job)

    assert calls == ([start] if redirect else [])
    assert response.closed is redirect
    assert job.status == "Error"
    assert "destination is invalid or unauthorized" in job.error_msg
    assert job.file_path is None
    assert not (tmp_path / "archive.bin").exists()


@pytest.mark.parametrize("location", ["", "https:missing-host", "/archive.bin"])
def test_invalid_or_repeated_redirect_fails_without_publication(
    manager, monkeypatch, tmp_path, location
):
    start = "https://github.com/archive.bin"
    job = queue(manager, source=ModSourceType.GITHUB, url=start)
    responses = []

    def get(url, **kwargs):
        assert url == start
        response = Response(lambda: [], status=308, headers={"Location": location})
        responses.append(response)
        return response

    monkeypatch.setattr(requests, "get", get)
    manager._download_worker(job)

    assert all(response.closed for response in responses)
    assert len(responses) == (11 if location == "/archive.bin" else 1)
    assert job.status == "Error"
    assert not (tmp_path / "archive.bin").exists()


@pytest.mark.parametrize("control", ["single", "all", "refresh", "shutdown", "reset"])
def test_blocked_worker_cannot_publish_after_interruption(manager, monkeypatch, tmp_path, control):
    entered = threading.Event()
    release = threading.Event()
    completed = []

    def blocked():
        entered.set()
        assert release.wait(5)
        yield b"old"

    responses = [Response(blocked), Response(lambda: [b"new"])]
    get = MagicMock(side_effect=responses)
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", get)
    job = queue(manager)
    job.status = "Downloading"
    job.on_complete = lambda result: completed.append(result.file_path.read_bytes())
    worker = threading.Thread(target=manager._download_worker, args=(job,))
    worker.start()
    try:
        assert entered.wait(5)
        if control == "single":
            manager.pause_job(job.mod_uid, job.file_id)
            manager.resume_job(job.mod_uid, job.file_id)
        elif control == "all":
            manager.pause_all()
            manager.resume_all()
        elif control == "refresh":
            manager.refresh_active_downloads()
        elif control == "shutdown":
            manager.stop(timeout=0)
        else:
            manager.reset()
        manager.max_concurrent = 1
        if control not in ("shutdown", "reset"):
            monkeypatch.setattr(manager, "_stop_event", QueuePass(manager._stop_event))
            manager._process_queue()
        assert get.call_count == 1
        assert not completed
        assert not (tmp_path / "archive.bin").exists()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert not completed
    assert not (tmp_path / "archive.bin").exists()
    if control not in ("shutdown", "reset"):
        # Acknowledgment releases ownership, so a fresh worker may now publish.
        manager.resume_all()
        manager._download_worker(job)
        assert job.status == "Completed"
        assert completed == [b"new"]
        manager.pause_job(job.mod_uid, job.file_id)
        manager.resume_job(job.mod_uid, job.file_id)
        assert job.status == "Completed"
        assert (tmp_path / "archive.bin").read_bytes() == b"new"


@pytest.mark.parametrize("independent_manager", [False, True])
def test_distinct_jobs_cannot_write_the_same_target_concurrently(
    manager, monkeypatch, tmp_path, independent_manager
):
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        assert release.wait(5)
        yield b"one"

    get = MagicMock(side_effect=[Response(blocked), Response(lambda: [b"two"])])
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", get)
    other = DownloadManager(max_concurrent=0) if independent_manager else manager
    first, second = queue(manager), queue(other)
    worker = threading.Thread(target=manager._download_worker, args=(first,))
    worker.start()
    try:
        try:
            assert entered.wait(5)
            other._download_worker(second)
            assert second.status == "Queued"
            assert get.call_count == 1
        finally:
            release.set()
            worker.join(5)
        assert not worker.is_alive()
        assert first.status == "Completed"
        other._download_worker(second)
        assert second.status == "Completed"
    finally:
        if independent_manager:
            other.stop()
    assert (tmp_path / "archive.bin").read_bytes() == b"one"
    assert second.file_path != first.file_path
    assert second.file_path.read_bytes() == b"two"


def test_local_import_and_download_keep_their_archives_for_restaging(
    manager, monkeypatch, tmp_path, test_plugin
):
    domain = test_plugin.domain_name
    db = DatabaseManager(config.db_path)
    filename = "shared.zip"
    remote = queue(manager, filename)
    entered, release = threading.Event(), threading.Event()
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        archive.writestr("payload.txt", "downloaded payload")
    payload = body.getvalue()

    def blocked():
        entered.set()
        assert release.wait(5)
        yield payload

    def completed(job):
        completions.append(
            (
                job.file_path.name,
                db.get_downloaded_archive_filename(domain, job.mod_uid, job.file_id),
            )
        )

    completions = []
    remote.on_complete = completed
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(blocked, headers={"Content-Length": str(len(payload))}),
    )
    source = tmp_path / "external" / filename
    source.parent.mkdir()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("payload.txt", "imported payload")

    worker = threading.Thread(target=manager._download_worker, args=(remote,))
    worker.start()
    try:
        try:
            assert entered.wait(5)
            local = OffsiteModService(db).ingest_from_path(domain, source)
        finally:
            release.set()
            worker.join(5)

        assert not worker.is_alive()
        assert remote.status == "Completed"
        assert remote.file_path.name != filename
        assert completions == [(remote.file_path.name, remote.file_path.name)]
        assert (tmp_path / filename).read_bytes() == source.read_bytes()
        assert remote.file_path.read_bytes() == payload
        local_id = db.get_file_id_by_filename(domain, local, filename)
        assert local_id

        service = ModService(db)
        for uid, file_id, title, expected in (
            (local, local_id, "Imported", "imported payload"),
            (remote.mod_uid, remote.file_id, "Downloaded", "downloaded payload"),
        ):
            saved_name = db.get_downloaded_archive_filename(domain, uid, file_id)
            assert saved_name
            service.stage_mod(domain, uid, title, saved_name)
            service.unstage_mod(domain, uid, title, saved_name)
            service.stage_mod(domain, uid, title, saved_name)
            staged = get_mod_staging_dir(domain, uid, title, file_name=saved_name)
            assert (staged / "payload.txt").read_text() == expected
    finally:
        db.close()


def test_archive_appearing_at_publication_keeps_its_bytes(manager, monkeypatch, tmp_path):
    target = tmp_path / "archive.bin"
    original_link = os.link

    def publish_with_collision(source, destination):
        if destination == target:
            target.write_bytes(b"unregistered")
        original_link(source, destination)

    monkeypatch.setattr("dunamodmanager.core.archive_publication.os.link", publish_with_collision)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", lambda *a, **kw: Response(lambda: [b"new"])
    )
    job = queue(manager)
    manager._download_worker(job)
    assert job.status == "Completed"
    assert job.file_path != target
    assert job.file_path.read_bytes() == b"new"
    assert target.read_bytes() == b"unregistered"

    retry = manager.queue_download(
        job.game_domain, job.mod_uid, job.file_id, job.url, expected_filename=target.name
    )
    manager._download_worker(retry)
    assert retry.status == "Completed"
    assert retry.file_path == job.file_path
    assert target.read_bytes() == b"unregistered"


@pytest.mark.parametrize("in_history", [False, True])
def test_missing_archive_name_remains_reserved(manager, monkeypatch, tmp_path, in_history):
    original, new_download = queue(manager), queue(manager)
    db = DatabaseManager(config.db_path)
    try:
        if in_history:
            db.save_downloaded_archive(
                original.game_domain, original.mod_uid, original.file_id, "archive.bin", 0, ""
            )
        else:
            db.save_local_file(original.game_domain, original.mod_uid, "archive.bin")
        monkeypatch.setattr(
            "dunamodmanager.core.downloader.requests.get",
            lambda *a, **kw: Response(lambda: [b"new"]),
        )
        manager._download_worker(new_download)
        assert new_download.status == "Completed"
        assert new_download.file_path.read_bytes() == b"new"
        assert not (tmp_path / "archive.bin").exists()
    finally:
        db.close()


def test_cancel_and_retry_preserve_previously_completed_archive(manager, monkeypatch, tmp_path):
    job = queue(manager)
    job.status = "Downloading"
    previous = tmp_path / "archive.bin"
    previous.write_bytes(b"old")
    db = DatabaseManager(config.db_path)
    try:
        db.save_downloaded_archive(job.game_domain, job.mod_uid, job.file_id, previous.name, 3, "")
        db.save_local_file(job.game_domain, job.mod_uid, previous.name)

        def cancel_during_stream():
            yield b"partial"
            manager.cancel_job(job.mod_uid, job.file_id, job.game_domain)
            yield b"discard me"

        send = MagicMock(side_effect=[Response(cancel_during_stream), Response(lambda: [b"new"])])
        monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", send)
        manager._download_worker(job)
        assert job.status == "Cancelled"
        assert db.get_downloaded_archive_filename(job.game_domain, job.mod_uid, job.file_id) == (
            previous.name
        )
        assert previous.read_bytes() == b"old"
        assert not list(tmp_path.glob("*.part*"))

        manager.retry_job(job)
        manager._download_worker(job)
        assert job.status == "Completed"
        assert job.file_path != previous
        assert db.get_downloaded_archive_filename(job.game_domain, job.mod_uid, job.file_id) == (
            job.file_path.name
        )
        assert job.file_path.read_bytes() == b"new"
        assert previous.read_bytes() == b"old"
        assert "Range" not in send.call_args.kwargs["headers"]
    finally:
        db.close()


@pytest.mark.parametrize("suffix", [".part", ".part.json"])
def test_download_sidecars_are_exclusively_owned(manager, monkeypatch, tmp_path, suffix):
    entered, release = threading.Event(), threading.Event()

    def blocked():
        entered.set()
        assert release.wait(5)
        yield b"one"

    get = MagicMock(side_effect=[Response(blocked), Response(lambda: [b"two"])])
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", get)
    first, second = queue(manager), queue(manager, "archive.bin" + suffix)
    worker = threading.Thread(target=manager._download_worker, args=(first,))
    worker.start()
    try:
        assert entered.wait(5)
        manager._download_worker(second)
        assert second.status == "Error"
        assert get.call_count == 1
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert first.status == "Completed"
    assert (tmp_path / "archive.bin").read_bytes() == b"one"


@pytest.mark.parametrize("status", [204, 304])
def test_bodyless_response_cannot_replace_existing_download(manager, monkeypatch, tmp_path, status):
    target = tmp_path / "archive.bin"
    target.write_bytes(b"previous")
    part = tmp_path / "archive.bin.part"
    part.write_bytes(b"partial")
    job = queue(manager)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(lambda: [], status, {"Content-Length": "0"}),
    )

    manager._download_worker(job)

    assert job.status == "Error"
    assert target.read_bytes() == b"previous"
    assert part.read_bytes() == b"partial"


@pytest.mark.parametrize("component", ["archive.bin", "archive.bin.part", "archive.bin.part.json"])
def test_download_rejects_paths_resolving_outside_library(
    manager, monkeypatch, tmp_path, component
):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.write_bytes(b"unrelated")
    (tmp_path / component).symlink_to(outside)
    get = MagicMock()
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", get)
    job = queue(manager)

    manager._download_worker(job)

    assert job.status == "Error"
    get.assert_not_called()
    assert outside.read_bytes() == b"unrelated"


@pytest.mark.parametrize(
    "range_header,etag,length",
    [
        (None, '"v1"', "3"),
        ("broken", '"v1"', "3"),
        ("bytes 1-4/5", '"v1"', "4"),
        ("bytes 2-4/5", '"v2"', "3"),
        ("bytes 2-9/5", '"v1"', "8"),
        ("bytes 2-3/5", '"v1"', "2"),
        ("bytes 2-4/5", '"v1"', "2"),
        ("bytes 2-4/*", '"v1"', "3"),
    ],
)
def test_unverifiable_range_never_appends_or_publishes(
    manager, monkeypatch, tmp_path, range_header, etag, length
):
    job = queue(manager)
    part = tmp_path / "archive.bin.part"
    part.write_bytes(b"ab")
    part.with_suffix(".part.json").write_text(
        json.dumps({"url": job.url, "etag": '"v1"', "total": 5})
    )
    headers = {"ETag": etag, "Content-Length": length}
    if range_header is not None:
        headers["Content-Range"] = range_header
    get = MagicMock(return_value=Response(lambda: [b"XYZ"], 206, headers))
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", get)
    manager._download_worker(job)
    assert get.call_args.kwargs["headers"]["If-Range"] == '"v1"'
    assert job.status == "Error"
    assert not part.exists()
    assert not part.with_suffix(".part.json").exists()
    assert not (tmp_path / "archive.bin").exists()


@pytest.mark.parametrize("metadata", [None, {}, {"etag": 'W/"weak"'}])
def test_unidentified_partial_restarts_without_range(manager, monkeypatch, tmp_path, metadata):
    job = queue(manager)
    (tmp_path / "archive.bin.part").write_bytes(b"old")
    if metadata is not None:
        metadata["url"] = job.url
        (tmp_path / "archive.bin.part.json").write_text(json.dumps(metadata))
    get = MagicMock(return_value=Response(lambda: [b"new"]))
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", get)
    manager._download_worker(job)
    assert "Range" not in get.call_args.kwargs["headers"]
    assert job.status == "Completed"
    assert (tmp_path / "archive.bin").read_bytes() == b"new"


@pytest.mark.parametrize("legacy_identity", ["matches", "changed_url", "weak_etag", "malformed"])
def test_legacy_sidecar_is_scrubbed_even_if_retry_cannot_connect(
    manager, monkeypatch, tmp_path, legacy_identity
):
    job = queue(manager)
    job.url += "?signature=current-secret"
    part = tmp_path / "archive.bin.part"
    part.write_bytes(b"old")
    sidecar = tmp_path / "archive.bin.part.json"
    legacy_url = job.url if legacy_identity != "changed_url" else job.url + "-expired"
    legacy_etag = 'W/"stable"' if legacy_identity == "weak_etag" else '"stable"'
    raw = json.dumps({"url": legacy_url, "etag": legacy_etag, "total": 6})
    sidecar.write_text(raw[:-1] if legacy_identity == "malformed" else raw)
    requests_seen = []

    def offline(_url, *, headers, **kwargs):
        requests_seen.append(headers)
        if legacy_identity == "matches":
            assert "current-secret" not in sidecar.read_text()
            assert headers["If-Range"] == '"stable"'
        else:
            assert not sidecar.exists()
        raise requests.ConnectionError("offline")

    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", offline)
    manager._download_worker(job)
    assert requests_seen[0].get("Range") == ("bytes=3-" if legacy_identity == "matches" else None)
    assert job.status == "Error"
    assert part.read_bytes() == b"old"

    if legacy_identity == "matches":
        reply = Response(
            lambda: [b"new"], 206, {"ETag": '"stable"', "Content-Range": "bytes 3-5/6"}
        )
        expected = b"oldnew"
    else:
        reply = Response(lambda: [b"new"])
        expected = b"new"
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", lambda *a, **kw: reply)
    manager.retry_job(job)
    manager._download_worker(job)
    assert job.status == "Completed"
    assert job.file_path.read_bytes() == expected
    assert not sidecar.exists()


def test_retry_requires_the_same_response_url_as_well_as_the_etag(manager, monkeypatch, tmp_path):
    job = queue(manager)
    job.url += "?signature=selector-secret"
    sidecar = tmp_path / "archive.bin.part.json"
    etag = '"stable"'
    interrupted = Response(lambda: [b"old"], headers={"Content-Length": "6", "ETag": etag})
    interrupted.url = "https://assets.example.invalid/first?signature=asset-secret"
    changed = Response(lambda: [b"new"], 206, {"ETag": etag, "Content-Range": "bytes 3-5/6"})
    changed.url = "https://assets.example.invalid/second"
    fresh = Response(lambda: [b"fresh"], headers={"Content-Length": "5", "ETag": etag})
    fresh.url = changed.url
    send = MagicMock(side_effect=[interrupted, changed, fresh])
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", send)

    manager._download_worker(job)
    assert job.status == "Error"
    stored = sidecar.read_text()
    assert "selector-secret" not in stored and "asset-secret" not in stored
    assert json.loads(stored)["etag"] == etag

    manager.max_retries = 1
    manager.retry_job(job)
    manager._download_worker(job)
    assert send.call_args_list[1].kwargs["headers"]["Range"] == "bytes=3-"
    assert "Range" not in send.call_args_list[2].kwargs["headers"]
    assert job.status == "Completed"
    assert job.file_path.read_bytes() == b"fresh"


def test_legacy_migration_write_failure_removes_raw_url_and_keeps_partial(
    manager, monkeypatch, tmp_path
):
    job = queue(manager)
    job.url += "?signature=legacy-secret"
    part = tmp_path / "archive.bin.part"
    part.write_bytes(b"old")
    sidecar = tmp_path / "archive.bin.part.json"
    sidecar.write_text(json.dumps({"url": job.url, "etag": '"stable"', "total": 6}))
    get = MagicMock()
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", get)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.atomic_write_json",
        MagicMock(side_effect=OSError(errno.ENOSPC, "full")),
    )

    manager._download_worker(job)

    assert job.status == "Error"
    assert not sidecar.exists()
    assert part.read_bytes() == b"old"
    get.assert_not_called()


@pytest.mark.parametrize("hard_links_supported", [True, False])
def test_registration_failure_rolls_back_new_final_name(
    manager, monkeypatch, tmp_path, hard_links_supported
):
    job = queue(manager)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", lambda *a, **kw: Response(lambda: [b"new"])
    )

    def fail_registration(*args, **kwargs):
        raise sqlite3.OperationalError("cannot register local archive")

    def no_hard_links(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "hard links are unavailable")

    if not hard_links_supported:
        monkeypatch.setattr("dunamodmanager.core.archive_publication.os.link", no_hard_links)
    with monkeypatch.context() as patch:
        patch.setattr(DatabaseManager, "save_local_file", fail_registration)
        manager._download_worker(job)
    assert job.status == "Error"
    assert not (tmp_path / "archive.bin").exists()
    assert (tmp_path / "archive.bin.part").read_bytes() == b"new"

    manager.retry_job(job)
    manager._download_worker(job)
    assert job.status == "Completed"
    assert job.file_path.read_bytes() == b"new"


@pytest.mark.parametrize("body", [b"ab", b"abcd"])
def test_length_mismatch_preserves_existing_final_file(manager, monkeypatch, tmp_path, body):
    target = tmp_path / "archive.bin"
    target.write_bytes(b"previous")
    job = queue(manager)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", lambda *a, **kw: Response(lambda: [body])
    )
    manager._download_worker(job)
    assert job.status == "Error"
    assert target.read_bytes() == b"previous"


def test_failed_restart_open_keeps_old_bytes_bound_to_old_identity(manager, monkeypatch, tmp_path):
    import builtins

    job = queue(manager)
    part = tmp_path / "archive.bin.part"
    part.write_bytes(b"old")
    metadata = part.with_suffix(".part.json")
    metadata.write_text(json.dumps({"url": job.url, "etag": '"v1"', "total": 6}))
    real_open = builtins.open

    def deny_restart(path, mode="r", *args, **kwargs):
        if path == part and mode == "wb":
            raise PermissionError("EACCES")
        return real_open(path, mode, *args, **kwargs)

    get = MagicMock(
        return_value=Response(
            lambda: [b"newNEW"],
            headers={
                "ETag": '"v2"',
                "Content-Length": "6",
            },
        )
    )
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", get)
    with monkeypatch.context() as context:
        context.setattr(builtins, "open", deny_restart)
        manager._download_worker(job)
    assert job.status == "Error"
    assert part.read_bytes() == b"old"
    assert json.loads(metadata.read_text())["etag"] == '"v1"'
    # The old If-Range causes a compliant server to return the full new representation.
    manager._download_worker(job)
    assert get.call_args.kwargs["headers"]["If-Range"] == '"v1"'
    assert job.status == "Completed"
    assert job.file_path.read_bytes() == b"newNEW"


@pytest.mark.parametrize("control", ["pause", "shutdown"])
def test_interruption_before_publication_preserves_previous_target(
    manager, monkeypatch, tmp_path, control
):
    entered, release = threading.Event(), threading.Event()
    target = tmp_path / "archive.bin"
    target.write_bytes(b"previous")
    completed = []
    job = queue(manager)
    job.status = "Downloading"
    job.on_complete = lambda result: completed.append(result.file_path.read_bytes())
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", lambda *a, **kw: Response(lambda: [b"new"])
    )

    def sanitation(path):
        entered.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr("dunamodmanager.core.downloader.sanitize_archive", sanitation)
    worker = threading.Thread(target=manager._download_worker, args=(job,))
    worker.start()
    try:
        assert entered.wait(5)
        if control == "pause":
            manager.pause_job(job.mod_uid, job.file_id)
            manager.resume_job(job.mod_uid, job.file_id)
        else:
            manager.stop(timeout=0)
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert completed == []
    assert target.read_bytes() == b"previous"
    if control == "pause":
        manager._download_worker(job)
        assert completed == [b"new"]
        assert job.file_path != target
        assert target.read_bytes() == b"previous"


def test_metadata_cleanup_failure_does_not_reverse_publication(manager, monkeypatch, tmp_path):
    from pathlib import Path

    real_unlink = Path.unlink

    def deny_metadata(path, *args, **kwargs):
        if path.name == "archive.bin.part.json":
            raise PermissionError("EACCES")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_metadata)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", lambda *a, **kw: Response(lambda: [b"new"])
    )
    job = queue(manager)
    completed, errors = [], []
    job.on_complete = lambda result: completed.append(result.status)
    job.on_error = lambda result: errors.append(result.status)
    manager._download_worker(job)
    assert job.status == "Completed"
    assert completed == ["Completed"]
    assert not errors
    assert (tmp_path / "archive.bin").read_bytes() == b"new"


@pytest.mark.parametrize("alias", [False, True])
def test_cancel_paused_job_preserves_another_workers_partial(manager, monkeypatch, tmp_path, alias):
    entered, release = threading.Event(), threading.Event()
    first = queue(manager)
    first.paused = True
    first.status = "Paused"
    first.file_path = tmp_path / "archive.bin"
    first.part_file_path = tmp_path / "archive.bin.part"
    first.part_file_path.write_bytes(b"previous")
    if alias:
        link = tmp_path / "alias"
        link.symlink_to(tmp_path, target_is_directory=True)
        monkeypatch.setattr(config, "get_game_download_dir", lambda _: link)

    def blocked():
        entered.set()
        assert release.wait(5)
        yield b"new"

    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", lambda *a, **kw: Response(blocked)
    )
    second = queue(manager)
    worker = threading.Thread(target=manager._download_worker, args=(second,))
    worker.start()
    try:
        assert entered.wait(5)
        manager.cancel_job(first.mod_uid, first.file_id)
        assert first.part_file_path.exists()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert second.status == "Completed"
    assert second.file_path.read_bytes() == b"new"


def test_changed_archive_representation_cannot_complete_as_hybrid(manager, monkeypatch, tmp_path):
    import io
    import zipfile

    def archive(payload):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as output:
            output.writestr("payload.bin", payload * 128)
        return stream.getvalue()

    old, new = archive(b"A"), archive(b"B")
    offset = 90
    job = queue(manager, "archive.zip")
    part = tmp_path / "archive.zip.part"
    part.write_bytes(old[:offset])
    part.with_suffix(".part.json").write_text(
        json.dumps(
            {
                "url": job.url,
                "etag": '"old"',
                "total": len(old),
            }
        )
    )
    response = Response(
        lambda: [new[offset:]],
        206,
        {
            "Content-Length": str(len(new) - offset),
            "Content-Range": f"bytes {offset}-{len(new) - 1}/{len(new)}",
            "ETag": '"new"',
        },
    )
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", lambda *a, **kw: response)
    manager._download_worker(job)
    assert job.status == "Error"
    assert not part.exists()
    assert not part.with_suffix(".part.json").exists()
    assert not (tmp_path / "archive.zip").exists()


def test_disk_full_before_stream_does_not_publish(manager, monkeypatch, tmp_path):
    import errno

    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", lambda *a, **kw: Response(lambda: [b"new"])
    )
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.atomic_write_json",
        MagicMock(side_effect=OSError(errno.ENOSPC, "full")),
    )
    target = tmp_path / "archive.bin"
    target.write_bytes(b"previous")
    job = queue(manager)
    manager._download_worker(job)
    assert job.status == "Error"
    assert target.read_bytes() == b"previous"


@pytest.mark.parametrize("control", ["pause", "resume", "cancel", "reset", "shutdown"])
def test_interrupted_request_failure_preserves_control_state_and_resumable_callbacks(
    manager, monkeypatch, tmp_path, control
):
    entered, release = threading.Event(), threading.Event()
    completed, errors = [], []

    def blocked_request(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        raise requests.exceptions.ReadTimeout("interrupted read")

    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", blocked_request)
    job = queue(manager)
    job.status = "Downloading"
    job.on_complete = lambda result: completed.append(result.file_path.read_bytes())
    job.on_error = lambda result: errors.append(result.error_msg)
    worker = threading.Thread(target=manager._download_worker, args=(job,))
    worker.start()
    try:
        assert entered.wait(5)
        if control in ("pause", "resume"):
            manager.pause_job(job.mod_uid, job.file_id)
            if control == "resume":
                manager.resume_job(job.mod_uid, job.file_id)
        elif control == "cancel":
            manager.cancel_job(job.mod_uid, job.file_id)
        elif control == "reset":
            manager.reset()
        else:
            manager.stop(timeout=0)
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert not completed and not errors
    assert (
        job.status
        == {
            "pause": "Paused",
            "resume": "Queued",
            "cancel": "Cancelled",
            "reset": "Cancelled",
            "shutdown": "Queued",
        }[control]
    )
    if control in ("pause", "resume"):
        manager.resume_all()
        monkeypatch.setattr(
            "dunamodmanager.core.downloader.requests.get",
            lambda *a, **kw: Response(lambda: [b"new"]),
        )
        manager._download_worker(job)
        assert job.status == "Completed"
        assert completed == [b"new"]


def _stored_zip_bytes(member_name: str = "sample.dat", payload: bytes = b"Z" * 128) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(member_name, payload)
    return stream.getvalue()


@pytest.mark.parametrize("headers", [{"Content-Length": "0"}, {"X-Lengthless": "1"}])
def test_empty_download_is_rejected_and_does_not_block_retry(
    manager, monkeypatch, tmp_path, headers
):
    from dunamodmanager.core.archive_publication import find_existing_archive

    job = queue(manager, "sample.zip")
    valid = _stored_zip_bytes()
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(lambda: [], 200, headers),
    )
    manager._download_worker(job)
    assert job.status == "Error"
    assert not (tmp_path / "sample.zip").exists()
    db = DatabaseManager(config.db_path)
    try:
        assert find_existing_archive(db, tmp_path, "test_game", job.mod_uid, job.file_id) is None
        monkeypatch.setattr(
            "dunamodmanager.core.downloader.requests.get",
            lambda *a, **kw: Response(lambda: [valid], 200, {"Content-Length": str(len(valid))}),
        )
        manager.retry_job(job)
        manager._download_worker(job)
        assert job.status == "Completed"
        assert (tmp_path / "sample.zip").read_bytes() == valid
        assert (
            find_existing_archive(db, tmp_path, "test_game", job.mod_uid, job.file_id)
            == "sample.zip"
        )
    finally:
        db.close()


def test_lengthless_truncated_zip_fails_and_valid_lengthless_transfers_succeed(
    manager, monkeypatch, tmp_path
):
    from dunamodmanager.core.archive_publication import find_existing_archive

    valid = _stored_zip_bytes()
    truncated = valid[:85]
    job = queue(manager, "sample.zip")

    # Truncated lengthless ZIP must fail and leave nothing blocking retry.
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(lambda: [truncated], 200, {"X-Lengthless": "1"}),
    )
    manager._download_worker(job)
    assert job.status == "Error"
    assert not (tmp_path / "sample.zip").exists()
    assert not list(tmp_path.glob("*.part*"))
    db = DatabaseManager(config.db_path)
    try:
        assert find_existing_archive(db, tmp_path, "test_game", job.mod_uid, job.file_id) is None
    finally:
        db.close()

    # Valid lengthless ZIP must succeed.
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(lambda: [valid], 200, {"X-Lengthless": "1"}),
    )
    manager.retry_job(job)
    manager._download_worker(job)
    assert job.status == "Completed"
    assert (tmp_path / "sample.zip").read_bytes() == valid

    # Valid lengthless non-archive format must still succeed.
    other = queue(manager, "payload.bin")
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(lambda: [b"binary-data"], 200, {"X-Lengthless": "1"}),
    )
    manager._download_worker(other)
    assert other.status == "Completed"
    assert (tmp_path / "payload.bin").read_bytes() == b"binary-data"


def test_content_md5_header_is_verified_before_publication(manager, monkeypatch, tmp_path):
    import base64
    import hashlib

    valid = _stored_zip_bytes()
    good_md5 = base64.b64encode(hashlib.md5(valid).digest()).decode("ascii")
    bad_md5 = base64.b64encode(hashlib.md5(b"wrong").digest()).decode("ascii")
    job = queue(manager, "digest.zip")

    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(
            lambda: [valid],
            200,
            {"Content-Length": str(len(valid)), "Content-MD5": bad_md5},
        ),
    )
    manager._download_worker(job)
    assert job.status == "Error"
    assert not (tmp_path / "digest.zip").exists()

    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(
            lambda: [valid],
            200,
            {"Content-Length": str(len(valid)), "Content-MD5": good_md5},
        ),
    )
    manager.retry_job(job)
    manager._download_worker(job)
    assert job.status == "Completed"
    assert (tmp_path / "digest.zip").read_bytes() == valid


def test_resume_detects_corrupted_local_prefix_and_restarts_cleanly(manager, monkeypatch, tmp_path):
    valid = _stored_zip_bytes()
    offset = 85
    job = queue(manager, "sample.zip")
    headers_seen = []

    def interrupted_chunks():
        yield valid[:offset]
        raise requests.ConnectionError("dropped")

    def send(url, *, headers, **_kwargs):
        headers_seen.append(dict(headers))
        if len(headers_seen) == 1:
            return Response(
                interrupted_chunks,
                200,
                {"Content-Length": str(len(valid)), "ETag": '"v1"'},
            )
        if "Range" in headers:
            assert headers["Range"] == f"bytes={offset}-"
            return Response(
                lambda: [valid[offset:]],
                206,
                {
                    "Content-Length": str(len(valid) - offset),
                    "Content-Range": f"bytes {offset}-{len(valid) - 1}/{len(valid)}",
                    "ETag": '"v1"',
                },
            )
        return Response(
            lambda: [valid],
            200,
            {"Content-Length": str(len(valid)), "ETag": '"v1"'},
        )

    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", send)
    manager._download_worker(job)
    assert job.status == "Error"
    part = job.part_file_path
    assert part is not None and part.stat().st_size == offset

    # Flip one payload byte without changing length.
    corrupted = bytearray(part.read_bytes())
    corrupted[offset - 5] ^= 0xFF
    part.write_bytes(bytes(corrupted))

    manager.retry_job(job)
    manager._download_worker(job)
    assert job.status == "Completed"
    assert "Range" not in headers_seen[-1]
    assert (tmp_path / "sample.zip").read_bytes() == valid
    with zipfile.ZipFile(tmp_path / "sample.zip") as zf:
        assert zf.testzip() is None

    # Control: unchanged prefix resumes cleanly with Range.
    headers_seen.clear()
    control = queue(manager, "control.zip")
    manager._download_worker(control)
    assert control.status == "Error"
    manager.retry_job(control)
    manager._download_worker(control)
    assert control.status == "Completed"
    assert headers_seen[-1]["Range"] == f"bytes={offset}-"
    assert (tmp_path / "control.zip").read_bytes() == valid


def test_resume_legacy_sidecar_corrupted_prefix_fails_validation(manager, monkeypatch, tmp_path):
    valid = _stored_zip_bytes()
    offset = 85
    job = queue(manager, "legacy.zip")
    corrupted = bytearray(valid[:offset])
    corrupted[offset - 5] ^= 0xFF
    part = tmp_path / "legacy.zip.part"
    part.write_bytes(bytes(corrupted))
    part.with_name("legacy.zip.part.json").write_text(
        json.dumps({"url": job.url, "etag": '"v1"', "total": len(valid)})
    )

    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(
            lambda: [valid[offset:]],
            206,
            {
                "Content-Length": str(len(valid) - offset),
                "Content-Range": f"bytes {offset}-{len(valid) - 1}/{len(valid)}",
                "ETag": '"v1"',
            },
        ),
    )
    manager._download_worker(job)
    assert job.status == "Error"
    assert not (tmp_path / "legacy.zip").exists()


def test_failed_partial_cleanup_retains_metadata_and_reconciles_hardlink(
    manager, monkeypatch, tmp_path
):
    from pathlib import Path

    first_bytes = _stored_zip_bytes("first.dat", b"A" * 64)
    second_bytes = _stored_zip_bytes("second.dat", b"B" * 64)
    real_unlink = Path.unlink
    deny_once = True

    def deny_part_unlink(path, *args, **kwargs):
        nonlocal deny_once
        if deny_once and path.name == "sample.zip.part":
            deny_once = False
            raise PermissionError("denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_part_unlink)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(
            lambda: [first_bytes], 200, {"Content-Length": str(len(first_bytes))}
        ),
    )
    first = queue(manager, "sample.zip")
    manager._download_worker(first)
    assert first.status == "Completed"
    first_archive = tmp_path / "sample.zip"
    leftover_part = tmp_path / "sample.zip.part"
    leftover_meta = tmp_path / "sample.zip.part.json"
    assert first_archive.exists()
    assert leftover_part.exists()
    assert leftover_meta.exists()
    assert os.path.samefile(first_archive, leftover_part)
    saved_meta = json.loads(leftover_meta.read_text())
    assert saved_meta["cleanup_pending"] is True

    # A second job for the same filename succeeds after access is restored.
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        lambda *a, **kw: Response(
            lambda: [second_bytes], 200, {"Content-Length": str(len(second_bytes))}
        ),
    )
    second = queue(manager, "sample.zip")
    manager._download_worker(second)
    assert second.status == "Completed"
    assert first_archive.read_bytes() == first_bytes
    assert second.file_path != first_archive
    assert second.file_path.read_bytes() == second_bytes
    assert not leftover_part.exists()
    assert not leftover_meta.exists()

    # Negative boundary: an unproven hardlinked partial is still refused before writing.
    from dunamodmanager.core.download_resume import open_partial

    unrelated = tmp_path / "unrelated.bin"
    unrelated.write_bytes(b"keep")
    suspicious_part = tmp_path / "suspicious.bin.part"
    os.link(unrelated, suspicious_part)
    with pytest.raises(ValueError, match="one link"):
        with open(suspicious_part, "wb", opener=open_partial):
            pass
    assert unrelated.read_bytes() == b"keep"


def test_two_interrupted_same_name_jobs_resume_and_cancel_independently(
    manager, monkeypatch, tmp_path
):
    payload_a = _stored_zip_bytes("a.dat", b"A" * 128)
    payload_b = _stored_zip_bytes("b.dat", b"B" * 128)
    offset_a = 85
    offset_b = 40
    job_a = queue(manager, "shared_name.zip")
    job_b = queue(manager, "shared_name.zip")
    assert job_a.mod_uid != job_b.mod_uid
    recorded_ranges: list[tuple[str, str | None]] = []

    def make_sender(label: str, payload: bytes, offset: int):
        def interrupted():
            yield payload[:offset]
            raise requests.ConnectionError("interrupted")

        def send(_url, *, headers, **_kwargs):
            recorded_ranges.append((label, headers.get("Range")))
            if headers.get("Range") == f"bytes={offset}-":
                return Response(
                    lambda: [payload[offset:]],
                    206,
                    {
                        "Content-Length": str(len(payload) - offset),
                        "Content-Range": f"bytes {offset}-{len(payload) - 1}/{len(payload)}",
                        "ETag": f'"{label}"',
                    },
                )
            return Response(
                interrupted,
                200,
                {"Content-Length": str(len(payload)), "ETag": f'"{label}"'},
            )

        return send

    # Interrupt A, then interrupt B (same filename, different mod_uid).
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        make_sender("A", payload_a, offset_a),
    )
    manager._download_worker(job_a)
    assert job_a.status == "Error"

    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        make_sender("B", payload_b, offset_b),
    )
    manager._download_worker(job_b)
    assert job_b.status == "Error"
    assert job_a.part_file_path != job_b.part_file_path
    assert job_a.part_file_path.exists() and job_a.part_file_path.stat().st_size == offset_a
    assert job_b.part_file_path.exists() and job_b.part_file_path.stat().st_size == offset_b

    # Complete B first; A's partial must survive and still resume from offset_a.
    manager.retry_job(job_b)
    manager._download_worker(job_b)
    assert job_b.status == "Completed"
    assert recorded_ranges[-1] == ("B", f"bytes={offset_b}-")
    assert job_a.part_file_path.exists()

    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        make_sender("A", payload_a, offset_a),
    )
    manager.retry_job(job_a)
    manager._download_worker(job_a)
    assert job_a.status == "Completed"
    assert recorded_ranges[-1] == ("A", f"bytes={offset_a}-")
    assert job_a.file_path != job_b.file_path
    assert job_a.file_path.read_bytes() == payload_a
    assert job_b.file_path.read_bytes() == payload_b

    # Interrupt two fresh same-name jobs and cancel one; the other keeps its partial.
    job_c = queue(manager, "cancel_test.zip")
    job_d = queue(manager, "cancel_test.zip")
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        make_sender("C", payload_a, offset_a),
    )
    manager._download_worker(job_c)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        make_sender("D", payload_b, offset_b),
    )
    manager._download_worker(job_d)
    assert job_c.part_file_path != job_d.part_file_path
    manager.cancel_job(job_d.mod_uid, job_d.file_id, job_d.game_domain)
    assert not job_d.part_file_path.exists()
    assert job_c.part_file_path.exists()
    assert job_c.part_file_path.stat().st_size == offset_a
