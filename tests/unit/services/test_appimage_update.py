"""Portable update contracts using disposable executables and local release responses."""

import errno
import fcntl
import hashlib
import io
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from dunamodmanager.core.services import appimage_update as images
from dunamodmanager.core.services import dmm_update_service as updater

IMAGE = b"\x7fELF\x02\x01\x01\x00AI\x02" + bytes(7) + b">\x00payload"
DIGEST = hashlib.sha256(IMAGE).hexdigest()
NAME = "dunamodmanager-v2.0.0-x86_64.AppImage"
ASSET = images.ImageAsset("https://example.invalid/image", len(IMAGE), DIGEST)


@pytest.fixture
def portable(tmp_path, monkeypatch):
    path = tmp_path / "images" / "Portable copy"
    path.parent.mkdir(mode=0o700)
    path.write_bytes(b"original")
    path.chmod(0o755)
    info = path.stat()
    monkeypatch.setenv("APPIMAGE", str(path))
    monkeypatch.setenv("APPDIR", str(tmp_path))
    monkeypatch.setenv("DMM_APPIMAGE", "1")
    monkeypatch.setenv(
        "DMM_IMAGE_ID",
        f"{info.st_dev}:{info.st_ino}:{info.st_size}:{int(info.st_mtime)}:{int(info.st_ctime)}",
    )
    monkeypatch.delenv("DMM_EXTERNAL_UPDATES", raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "usr/bin/python"))
    monkeypatch.setattr(images.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(
        images.subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess([], 0, b"dunamodmanager 2.0.0 (alpha)")),
    )
    return path


@pytest.fixture
def discovery(portable, monkeypatch):
    monkeypatch.delenv("DMM_DEV_CONTAINER", raising=False)
    service = updater.DmmUpdateService(
        current_version="1.0.0", cache_file=portable.parent / "cache"
    )
    prefix = f"https://github.com/{service.repo}/releases/download/v2.0.0/"
    assets = [
        {"name": name, "browser_download_url": prefix + name, "size": len(IMAGE)}
        for name in (NAME, NAME + ".sha256")
    ]
    monkeypatch.setattr(
        service, "_select_release_metadata", lambda: {"tag_name": "v2.0.0", "assets": assets}
    )

    def download(url):
        if url == prefix + NAME + ".sha256":
            return io.BytesIO(f"{DIGEST}  {NAME}\n".encode())
        assert url == prefix + NAME
        response = io.BytesIO(IMAGE)
        response.headers = {"Content-Length": str(len(IMAGE))}
        return response

    monkeypatch.setattr(updater, "_open_release_asset", download)
    return service, assets


def test_update_preserves_alias_and_previous_executable(portable, discovery):
    service, _ = discovery
    alias = portable.with_name("alias")
    alias.symlink_to(portable)
    release = service.check_for_updates()
    assert release.image.sha256 == DIGEST
    assert service.check_for_updates() == release
    for wrong in (None, str(alias)):
        assert not service.apply_update(release, approved_image=wrong).success
    with portable.open("rb") as old:
        result = service.apply_update(release, approved_image=str(portable))
        assert result.success and result.needs_restart and result.restart_digest == DIGEST
        assert old.read() == b"original"
    assert alias.read_bytes() == IMAGE and os.access(alias, os.X_OK)
    (backup,) = portable.parent.glob("*.previous")
    assert backup.read_bytes() == b"original" and str(backup) in result.message
    assert images.eligible_image() is None


@pytest.mark.parametrize("error", ["duplicate", "missing", "url", "size", "architecture"])
def test_cached_asset_cannot_authorize_changed_release(discovery, portable, error):
    service, assets = discovery
    release = service.check_for_updates()
    assert release.image
    if error == "duplicate":
        assets.append(assets[0])
    elif error == "missing":
        assets.pop()
    elif error == "url":
        assets[0]["browser_download_url"] += "?other"
    elif error == "size":
        assets[0]["size"] = images.IMAGE_LIMIT + 1
    else:
        assets[0]["name"] = NAME.replace("x86_64", "other")
    assert not service.apply_update(release, approved_image=str(portable)).success
    assert service.check_for_updates(force=True).image is None
    assert portable.read_bytes() == b"original"


@pytest.mark.parametrize(
    "fault",
    [
        "busy",
        "truncated",
        "oversize",
        "corrupt",
        "probe",
        "network",
        "replace",
        "full",
        "readonly",
        "external",
    ],
)
def test_failure_preserves_original(portable, monkeypatch, fault):
    stream = io.BytesIO(
        {"truncated": IMAGE[:-1], "oversize": IMAGE + b"x", "corrupt": bytes(len(IMAGE))}.get(
            fault, IMAGE
        )
    )
    with portable.open("rb") as lock:
        if fault == "busy":
            fcntl.flock(lock, fcntl.LOCK_EX)
        if fault == "probe":
            images.subprocess.run.return_value.stdout = b"unexpected"
        if fault == "network":
            stream.read = Mock(side_effect=ConnectionResetError())
        if fault == "replace":
            monkeypatch.setattr(
                images, "exchange_paths", Mock(side_effect=PermissionError(errno.EACCES, "denied"))
            )
        if fault == "full":
            monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError(errno.ENOSPC, "full")))
        if fault == "readonly":
            monkeypatch.setattr(
                images,
                "rename_without_replacing",
                Mock(side_effect=OSError(errno.EROFS, "read only")),
            )
        if fault == "external":
            monkeypatch.setenv("DMM_EXTERNAL_UPDATES", "1")
        with pytest.raises((OSError, ValueError)):
            images.replace_image(portable, ASSET, stream, "2.0.0", None)
    assert portable.read_bytes() == b"original"
    assert list(portable.parent.iterdir()) == [portable]
    if fault in ("corrupt", "truncated", "oversize", "busy", "external"):
        images.subprocess.run.assert_not_called()


def test_external_replacement_wins(portable):
    def change(*_, **_kwargs):
        other = portable.with_name("other")
        other.write_bytes(b"external")
        other.replace(portable)
        return subprocess.CompletedProcess([], 0, b"dunamodmanager 2.0.0 (alpha)")

    images.subprocess.run.side_effect = change
    with pytest.raises(ValueError):
        images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert portable.read_bytes() == b"external"
    assert list(portable.parent.iterdir()) == [portable]


def test_post_commit_sync_failure_reports_installed_bytes(portable, monkeypatch):
    monkeypatch.setattr(os, "fsync", Mock(side_effect=[None, None, OSError("sync failed")]))
    outcome = images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert not outcome.durable
    assert outcome.backup.read_bytes() == b"original"
    assert portable.read_bytes() == IMAGE


@pytest.mark.parametrize("no_xattr", [True, False])
@pytest.mark.parametrize("changed", [True, False])
def test_next_update_only_prunes_recorded_unchanged_backup(
    portable, monkeypatch, changed, no_xattr
):
    if no_xattr:
        monkeypatch.setattr(os, "setxattr", Mock(side_effect=OSError(errno.ENOTSUP, "unsupported")))
    first = images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    if changed:
        first.backup.unlink()
        first.backup.write_bytes(b"external")
    info = portable.stat()
    monkeypatch.setenv(
        "DMM_IMAGE_ID",
        f"{info.st_dev}:{info.st_ino}:{info.st_size}:{int(info.st_mtime)}:{int(info.st_ctime)}",
    )
    second = images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert second.backup.read_bytes() == IMAGE
    if changed:
        assert first.backup.read_bytes() == b"external"
    else:
        assert not first.backup.exists()
        if no_xattr:
            assert len(list(portable.parent.glob("*.receipt"))) == 1


def test_failed_exchange_without_xattrs_preserves_prior_backup(portable, monkeypatch):
    monkeypatch.setattr(os, "setxattr", Mock(side_effect=OSError(errno.ENOTSUP, "unsupported")))
    first = images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    monkeypatch.setenv("DMM_IMAGE_ID", images._identity(portable.stat()))
    before = set(portable.parent.iterdir())
    monkeypatch.setattr(images, "exchange_paths", Mock(side_effect=PermissionError("denied")))
    with pytest.raises(PermissionError):
        images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert set(portable.parent.iterdir()) == before
    assert first.backup.read_bytes() == b"original"
    assert portable.read_bytes() == IMAGE


def test_stage_swap_never_runs_or_removes_another_file(portable):
    foreign = portable.with_name("foreign")
    foreign.write_bytes(b"foreign")

    def switch(_msg, pct):
        if pct == 0.9:
            (stage,) = portable.parent.glob("*.part")
            foreign.replace(stage)

    with pytest.raises(ValueError):
        images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", switch)
    images.subprocess.run.assert_not_called()
    (stage,) = portable.parent.glob("*.part")
    assert stage.read_bytes() == b"foreign"
    assert portable.read_bytes() == b"original"


def test_cli_approval_and_check_only(discovery, portable, monkeypatch, capsys):
    import json

    from dunamodmanager.cli import run

    service, _ = discovery
    monkeypatch.setattr(updater, "DmmUpdateService", lambda: service)
    args = ["update", "--json", "--replace-appimage", str(portable)]
    assert run([*args, "--check"]) == 0
    assert not json.loads(capsys.readouterr().out)["data"]["applied"]
    assert portable.read_bytes() == b"original"
    assert run(args) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["applied"] and data["needs_restart"]
    assert portable.read_bytes() == IMAGE


def test_sidecar_must_bind_exact_image_name(discovery, monkeypatch):
    service, _ = discovery
    monkeypatch.setattr(
        updater,
        "_open_release_asset",
        lambda _url: io.BytesIO(f"{DIGEST}  other.AppImage\n".encode()),
    )
    release = service.check_for_updates()
    assert release.is_newer and release.image is None
    assert not service.cache_file.exists()


def test_backup_collision_never_overwrites_an_existing_file(portable, monkeypatch):
    token = "f" * 32
    monkeypatch.setattr(images.secrets, "token_hex", lambda _n: token)
    backup = portable.with_name(f".dmm-{token}.previous")
    backup.write_bytes(b"prior")
    with pytest.raises(FileExistsError):
        images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert portable.read_bytes() == b"original"
    assert backup.read_bytes() == b"prior"
    assert not list(portable.parent.glob("*.part"))


def test_interrupted_commit_keeps_original_eligible_for_retry(portable, monkeypatch):
    def interrupt(*_):
        assert portable.stat().st_nlink == 1
        raise KeyboardInterrupt()

    with monkeypatch.context() as context:
        context.setattr(images, "exchange_paths", interrupt)
        with pytest.raises(KeyboardInterrupt):
            images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert portable.read_bytes() == b"original"
    assert list(portable.parent.iterdir()) == [portable]
    result = images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert result.backup.read_bytes() == b"original"


def test_interruption_after_swap_cannot_unlink_backup(portable, monkeypatch):
    exchange = images.exchange_paths

    def interrupt(a, b):
        exchange(a, b)
        raise KeyboardInterrupt()

    monkeypatch.setattr(images, "exchange_paths", interrupt)
    with pytest.raises(KeyboardInterrupt):
        images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert portable.read_bytes() == IMAGE
    (backup,) = portable.parent.glob("*.previous")
    assert backup.read_bytes() == b"original"


def test_changed_staged_bytes_never_execute(portable):
    def change(_msg, pct):
        if pct == 0.9:
            (stage,) = portable.parent.glob("*.part")
            assert not os.access(stage, os.X_OK)
            stage.write_bytes(IMAGE[:-1] + b"x")

    with pytest.raises(ValueError):
        images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", change)
    images.subprocess.run.assert_not_called()
    assert portable.read_bytes() == b"original"
    assert list(portable.parent.iterdir()) == [portable]


def test_unrelated_writer_at_final_swap_is_restored(portable, monkeypatch):
    exchange = images.exchange_paths

    def race(a, b):
        other = portable.with_name("external")
        other.write_bytes(b"unexpected")
        other.replace(portable)
        monkeypatch.setattr(images, "exchange_paths", exchange)
        exchange(a, b)

    monkeypatch.setattr(images, "exchange_paths", race)
    with pytest.raises(ValueError):
        images.replace_image(portable, ASSET, io.BytesIO(IMAGE), "2.0.0", None)
    assert portable.read_bytes() == b"unexpected"
    assert list(portable.parent.iterdir()) == [portable]
