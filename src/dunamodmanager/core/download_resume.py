"""Partial-download locking and representation identity."""

import fcntl
import hashlib
import json
import logging
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)


def url_identity(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def owner_partial_key(game_domain: str, mod_uid: str, file_id: str) -> str:
    """Return a short, stable key identifying one transfer owner."""
    identity = json.dumps([game_domain, mod_uid, file_id], separators=(",", ":"))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def strong_etag(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', value):
        return value
    return None


def read_resume_metadata(path: Path) -> dict:
    try:
        with open(path, "rb", opener=open_partial) as stream:
            payload = stream.read(64 * 1024 + 1)
        if len(payload) > 64 * 1024:
            return {}
        value = json.loads(payload)
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
    except ValueError, RecursionError:
        logger.debug("Invalid partial download metadata at %s", path)
        return {}


@contextmanager
def lock_partial(path: Path) -> Iterator[bool]:
    """Lock a partial across downloaders without leaving stale reservations."""
    key = hashlib.sha256(os.fsencode(path.name)).hexdigest()
    lock_path = path.with_name(f".dmm-download-{key}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    acquired = False
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("Partial download lock is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            acquired = os.path.samestat(opened, lock_path.lstat())
        except FileNotFoundError:
            # A previous owner released and removed this lock before we acquired it.
            acquired = False
        yield acquired
    finally:
        try:
            if acquired and os.path.samestat(os.fstat(fd), lock_path.lstat()):
                lock_path.unlink()
        except OSError as error:
            logger.debug("Could not remove partial download lock at %s: %s", lock_path, error)
        finally:
            os.close(fd)


def open_partial(path: str, flags: int) -> int:
    """Check the opened entry before writing to a resumed or restarted partial."""
    fd = os.open(path, (flags & ~os.O_TRUNC) | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    opened_safely = False
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise ValueError("Partial download must be a regular file with one link")
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
        opened_safely = True
        return fd
    finally:
        if not opened_safely:
            os.close(fd)
