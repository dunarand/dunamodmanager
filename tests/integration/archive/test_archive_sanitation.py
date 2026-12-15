"""Archive sanitation preserves valid payloads and failed repair inputs."""

import errno
import io
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.archive import find_zip_valid_size, sanitize_archive


def _zip_bytes(*, nested: bool = False, comment: bytes = b"") -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("payload.bin", b"important payload")
        if nested:
            archive.writestr("inner.zip", _zip_bytes())
        archive.comment = comment
    return output.getvalue()


@pytest.mark.parametrize("prefix", [b"", b"MZ" + b"x" * 62])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("comment", [b"", b"legitimate comment", b"PK\x05\x06" + bytes(18)])
def test_sanitation_preserves_complete_zip(
    tmp_path: Path, prefix: bytes, nested: bool, comment: bytes
) -> None:
    source = tmp_path / "archive.zip"
    original = prefix + _zip_bytes(nested=nested, comment=comment)
    source.write_bytes(original)

    assert find_zip_valid_size(source) is None
    assert sanitize_archive(source) is False
    assert source.read_bytes() == original
    if not comment.startswith(b"PK"):
        with zipfile.ZipFile(source) as archive:
            assert archive.read("payload.bin") == b"important payload"
            assert archive.testzip() is None
            if nested:
                with zipfile.ZipFile(io.BytesIO(archive.read("inner.zip"))) as inner:
                    assert inner.read("payload.bin") == b"important payload"


@pytest.mark.parametrize("prefix", [b"", b"MZ" + b"x" * 62])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("junk", [b"trailing junk"])
def test_sanitation_removes_only_trailing_junk(
    tmp_path: Path, prefix: bytes, nested: bool, junk: bytes
) -> None:
    source = tmp_path / "archive.zip"
    original = prefix + _zip_bytes(nested=nested, comment=b"keep this comment")
    source.write_bytes(original + junk)

    assert find_zip_valid_size(source) == len(original)
    assert sanitize_archive(source) is True
    assert source.read_bytes() == original
    assert list(tmp_path.glob(".archive.zip.*")) == []
    with zipfile.ZipFile(source) as archive:
        assert archive.read("payload.bin") == b"important payload"
        assert archive.comment == b"keep this comment"
        assert archive.testzip() is None


def test_sanitation_validates_copy_before_replacing_source(tmp_path: Path) -> None:
    source = tmp_path / "archive.zip"
    valid = _zip_bytes(nested=True)
    original = valid + b"trailing junk"
    source.write_bytes(original)
    replace = os.replace
    published = []

    def publish(working_path: Path, destination: Path) -> None:
        assert destination == source
        assert source.read_bytes() == original
        assert working_path.parent == source.parent
        assert working_path != source
        with zipfile.ZipFile(working_path) as archive:
            assert archive.testzip() is None
            assert archive.read("payload.bin") == b"important payload"
        published.append(working_path.read_bytes())
        replace(working_path, destination)

    with patch("dunamodmanager.core.archive.os.replace", side_effect=publish):
        assert sanitize_archive(source) is True

    assert published == [valid]
    assert source.read_bytes() == valid


@pytest.mark.parametrize(
    ("operation", "error"),
    [("fsync", errno.ENOSPC), ("replace", errno.EACCES)],
)
def test_sanitation_io_failure_preserves_source(tmp_path: Path, operation: str, error: int) -> None:
    source = tmp_path / "archive.zip"
    original = _zip_bytes() + b"trailing junk"
    source.write_bytes(original)

    with patch(f"dunamodmanager.core.archive.os.{operation}", side_effect=OSError(error, "failed")):
        assert sanitize_archive(source) is False

    assert source.read_bytes() == original
    assert list(tmp_path.glob(".archive.zip.*")) == []


def test_sanitation_crc_failure_preserves_source(tmp_path: Path) -> None:
    source = tmp_path / "archive.zip"
    original = _zip_bytes().replace(b"important payload", b"corrupted payload") + b"junk"
    source.write_bytes(original)

    assert find_zip_valid_size(source) is not None
    assert sanitize_archive(source) is False
    assert source.read_bytes() == original
    assert list(tmp_path.glob(".archive.zip.*")) == []


def test_sanitation_invalid_compressed_data_preserves_source(tmp_path: Path) -> None:
    source = tmp_path / "archive.zip"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("payload.bin", b"important payload")
    data = bytearray(source.read_bytes())
    name_size = int.from_bytes(data[26:28], "little")
    extra_size = int.from_bytes(data[28:30], "little")
    data[30 + name_size + extra_size] = 0xFF  # Invalid DEFLATE block type.
    original = bytes(data) + b"junk"
    source.write_bytes(original)

    assert find_zip_valid_size(source) is not None
    assert sanitize_archive(source) is False
    assert source.read_bytes() == original
    assert list(tmp_path.glob(".archive.zip.*")) == []


@pytest.mark.parametrize("nested", [False, True])
def test_sanitation_rejects_unvalidated_directory(tmp_path: Path, nested: bool) -> None:
    source = tmp_path / "archive.zip"
    data = _zip_bytes(nested=nested)
    eocd = data.rfind(b"PK\x05\x06")
    directory = int.from_bytes(data[eocd + 16 : eocd + 20], "little")
    original = data[:directory] + b"bad!" + data[directory + 4 :] + b"junk"
    source.write_bytes(original)

    assert find_zip_valid_size(source) is None
    assert sanitize_archive(source) is False
    assert source.read_bytes() == original


def test_sanitation_preserves_nested_zip_in_zip64_container(tmp_path: Path) -> None:
    source = tmp_path / "archive.zip"
    inner = _zip_bytes()
    with patch("zipfile.ZIP64_LIMIT", 0), zipfile.ZipFile(source, "w") as archive:
        archive.writestr("inner.zip", inner)
    original = source.read_bytes() + b"junk"
    source.write_bytes(original)

    assert find_zip_valid_size(source) is None
    assert sanitize_archive(source) is False
    assert source.read_bytes() == original
    with zipfile.ZipFile(source) as archive:
        assert archive.read("inner.zip") == inner


@pytest.mark.parametrize("junk", [b"", b"trailing junk"])
def test_sanitation_preserves_zip_with_another_zip_in_its_prefix(tmp_path, junk):
    source = tmp_path / "archive.zip"
    prefix = _zip_bytes()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("outer.bin", b"outer payload")
    original = prefix + output.getvalue()
    source.write_bytes(original + junk)
    with zipfile.ZipFile(source) as archive:
        assert archive.read("outer.bin") == b"outer payload"

    assert sanitize_archive(source) is bool(junk)

    assert source.read_bytes() == original
    with zipfile.ZipFile(source) as archive:
        assert archive.read("outer.bin") == b"outer payload"


@pytest.mark.parametrize("trailing", [b"", bytes(12)])
def test_sanitation_preserves_ambiguous_appended_empty_zip(tmp_path, trailing):
    source = tmp_path / "archive.zip"
    original = _zip_bytes() + b"junk PK\x05\x06" + bytes(18) + trailing
    source.write_bytes(original)

    assert find_zip_valid_size(source) is None
    assert sanitize_archive(source) is False
    assert source.read_bytes() == original
