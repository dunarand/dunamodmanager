"""Proton prefix Wine registry (user.reg) reader and atomic modifier."""

from __future__ import annotations

import fcntl
import logging
import os
import re
import stat
import tempfile
import threading
from pathlib import Path

from dunamodmanager.core.models.enums import ProtonPrefixState
from dunamodmanager.core.utils.atomic_io import (
    abort_backup_rotation,
    commit_backup_rotation,
    fsync_directory,
    prepare_backup_rotation,
    reconcile_file_backups,
)

logger = logging.getLogger(__name__)

_WINE_REG_HEADER = b"WINE REGISTRY Version 2"
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")

# Matches Wine registry section headers with optional trailing epoch timestamp:
# e.g. [Software\\Wine\\DllOverrides] 1728394012
_SECTION_HEADER_RE = re.compile(r"^\[([^\]]+)\]")

# Validates safe DLL names and Wine override mode strings (rejects quotes, newlines, backslashes).
_SAFE_DLL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_OVERRIDE_MODE_RE = re.compile(r"^(?:[A-Za-z]+(?:\s*,\s*[A-Za-z]+)*)?$")
_DISALLOWED_INPUT_CHARS = ("\r", "\n", "\x00", '"', "\\", ";", "=")

_DLL_OVERRIDES_SECTION_NORM = r"software\wine\dlloverrides"


def _normalize_section_path(section_raw: str) -> str:
    """Normalize Wine registry section path for case-insensitive comparison."""
    return re.sub(r"\\+", r"\\", section_raw.strip()).lower()


def _normalize_dll_key(key_raw: str) -> str:
    """Normalize a DLL key name by stripping quotes, leading '*', and '.dll' suffix."""
    return key_raw.strip().strip('"').lstrip("*").strip().lower().removesuffix(".dll")


def _validate_override_inputs(dll_name: str, override_type: str) -> tuple[str, str] | None:
    """Validate and normalize DLL override name and mode, rejecting injection characters."""
    if any(ch in dll_name for ch in ("\r", "\n", "\x00", "\\", ";", "=")):
        return None
    if any(ch in override_type for ch in _DISALLOWED_INPUT_CHARS):
        return None

    clean_dll = _normalize_dll_key(dll_name)
    clean_type = override_type.strip()
    if not clean_dll or not _SAFE_DLL_NAME_RE.match(clean_dll):
        return None
    if not _SAFE_OVERRIDE_MODE_RE.match(clean_type):
        return None
    return clean_dll, clean_type


def _has_valid_wine_header(raw: bytes) -> bool:
    """Return True if raw bytes begin with a Wine Registry Version 2 header (not UTF-16)."""
    if not raw or raw.startswith(_UTF16_BOMS):
        return False
    first_line = raw.split(b"\n", 1)[0].rstrip(b"\r").strip()
    if b"\x00" in first_line:
        return False
    return first_line == _WINE_REG_HEADER


def _unescape_reg_quoted(raw: str) -> str:
    """Unescape \\" and \\\\ sequences inside a Wine registry quoted string."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n and raw[i + 1] in ('"', "\\"):
            out.append(raw[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _parse_reg_key_value(line: str) -> tuple[str, str, str, str, str] | None:
    """Parse a Wine registry key=value line.

    Returns (raw_key, type_prefix, value, trailing_ws_and_comment, leading_ws) or None.
    Handles escaped quotes, optional Wine typed prefixes (e.g. ``str(2):``), and
    trailing ``;`` or ``#`` comments outside quotes.
    """
    n = len(line)
    idx = 0
    while idx < n and line[idx] in (" ", "\t"):
        idx += 1
    leading_ws = line[:idx]
    if idx >= n or line[idx] in (";", "#"):
        return None

    # Parse key (quoted or unquoted up to '=')
    if line[idx] == '"':
        idx += 1
        key_chars: list[str] = []
        while idx < n:
            ch = line[idx]
            if ch == "\\" and idx + 1 < n:
                key_chars.append(ch)
                key_chars.append(line[idx + 1])
                idx += 2
                continue
            if ch == '"':
                idx += 1
                break
            key_chars.append(ch)
            idx += 1
        else:
            return None
        raw_key = _unescape_reg_quoted("".join(key_chars))
    else:
        eq_pos = line.find("=", idx)
        if eq_pos < 0:
            return None
        raw_key = line[idx:eq_pos].rstrip()
        idx = eq_pos

    while idx < n and line[idx] in (" ", "\t"):
        idx += 1
    if idx >= n or line[idx] != "=":
        return None
    idx += 1
    while idx < n and line[idx] in (" ", "\t"):
        idx += 1

    # Optional Wine value type prefix (e.g. str(2):, str(7):)
    type_prefix = ""
    type_match = re.match(r"str\(\d+\):", line[idx:], re.IGNORECASE)
    if type_match:
        type_prefix = type_match.group(0)
        idx += len(type_prefix)

    # Parse value (quoted or unquoted up to trailing comment or EOL)
    if idx < n and line[idx] == '"':
        idx += 1
        val_chars: list[str] = []
        while idx < n:
            ch = line[idx]
            if ch == "\\" and idx + 1 < n:
                val_chars.append(ch)
                val_chars.append(line[idx + 1])
                idx += 2
                continue
            if ch == '"':
                idx += 1
                break
            val_chars.append(ch)
            idx += 1
        else:
            return None
        value = _unescape_reg_quoted("".join(val_chars))
        trailing = line[idx:]
        stripped_trailing = trailing.lstrip(" \t")
        if stripped_trailing and not stripped_trailing.startswith((";", "#")):
            return None
    else:
        rest = line[idx:]
        comment_idx = -1
        for pos, ch in enumerate(rest):
            if ch in (";", "#"):
                comment_idx = pos
                break
        if comment_idx >= 0:
            raw_val_part = rest[:comment_idx]
            ws_stripped = raw_val_part.rstrip(" \t")
            trailing = raw_val_part[len(ws_stripped) :] + rest[comment_idx:]
            value = ws_stripped.strip()
        else:
            value = rest.strip()
            trailing = ""

    return raw_key, type_prefix, value, trailing, leading_ws


def _split_raw_lines(raw: bytes) -> list[tuple[bytes, bytes]]:
    """Split raw bytes into (body, newline) pairs preserving exact line terminators."""
    lines: list[tuple[bytes, bytes]] = []
    start = 0
    length = len(raw)
    while start < length:
        nl = raw.find(b"\n", start)
        if nl < 0:
            lines.append((raw[start:], b""))
            break
        if nl > start and raw[nl - 1 : nl] == b"\r":
            lines.append((raw[start : nl - 1], b"\r\n"))
        else:
            lines.append((raw[start:nl], b"\n"))
        start = nl + 1
    return lines


def _format_override_line(
    raw_key: str,
    type_prefix: str,
    override_type: str,
    trailing: str = "",
    leading_ws: str = "",
) -> bytes:
    """Format a validated DLL override entry line preserving key prefix, type, and comment."""
    return f'{leading_ws}"{raw_key}"={type_prefix}"{override_type}"{trailing}'.encode("utf-8")


def _try_decode_line(body: bytes) -> str | None:
    """Decode a single registry line as UTF-8, returning None for non-UTF-8 lines."""
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _resolve_reg_target(user_reg: Path) -> tuple[Path, os.stat_result] | None:
    """Inspect user.reg without clobbering symlinks, returning (real_target, target_stat)."""
    try:
        lst = os.lstat(user_reg)
    except OSError:
        return None
    if stat.S_ISLNK(lst.st_mode):
        try:
            target = user_reg.resolve(strict=True)
            tst = os.lstat(target)
        except OSError:
            return None
        if not stat.S_ISREG(tst.st_mode):
            return None
        return target, tst
    if not stat.S_ISREG(lst.st_mode):
        return None
    return user_reg, lst


class ProtonPrefixRegService:
    """Safe, atomic parser and modifier for Wine prefix registry files (user.reg)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def is_prefix_initialized(self, prefix_dir: Path | None) -> bool:
        """Returns True if prefix_dir exists and contains a valid initialized user.reg."""
        if prefix_dir is None:
            return False
        try:
            p = Path(prefix_dir)
            if not p.is_dir():
                return False
            user_reg = p / "user.reg"
            resolved = _resolve_reg_target(user_reg)
            if resolved is None:
                return False
            target_path, _ = resolved
            with target_path.open("rb") as fh:
                head = fh.read(128)
            return _has_valid_wine_header(head)
        except OSError as e:
            logger.debug("Failed checking prefix path %s: %s", prefix_dir, e)
            return False

    def is_prefix_busy(self, prefix_dir: Path | None) -> bool:
        """
        Checks if an active wineserver or Wine process is currently using prefix_dir.
        Checks Wine's /tmp/.wine-<uid>/server-<dev>-<ino>/socket first,
        then falls back to inspecting /proc environ entries on NUL boundaries with
        resolved path comparisons.
        """
        if prefix_dir is None:
            return False
        try:
            resolved_pfx = Path(prefix_dir).resolve()
            if not resolved_pfx.is_dir():
                return False

            # 1. Check Wine server socket directory (/tmp/.wine-<uid>/server-<dev>-<ino>/socket)
            st = resolved_pfx.stat()
            uid = os.getuid()
            wine_tmp = Path(f"/tmp/.wine-{uid}")
            if wine_tmp.is_dir():
                server_dir = wine_tmp / f"server-{st.st_dev:x}-{st.st_ino:x}"
                if (server_dir / "socket").exists():
                    return True

            # 2. Check /proc for processes whose WINEPREFIX or STEAM_COMPAT_DATA_PATH
            # resolves to this prefix (handles symlinked Steam roots and avoids sibling collisions).
            compat_parent = resolved_pfx.parent
            proc_root = Path("/proc")
            if proc_root.is_dir():
                my_pid = str(os.getpid())
                for entry in proc_root.iterdir():
                    if not entry.name.isdigit() or entry.name == my_pid:
                        continue
                    try:
                        env_data = (entry / "environ").read_bytes()
                    except OSError as e:
                        logger.debug("Could not read /proc/%s/environ: %s", entry.name, e)
                        continue
                    for item in env_data.split(b"\x00"):
                        if item.startswith(b"WINEPREFIX="):
                            raw_val = os.fsdecode(item[len(b"WINEPREFIX=") :])
                            if not raw_val:
                                continue
                            try:
                                if Path(raw_val).resolve(strict=False) == resolved_pfx:
                                    return True
                            except OSError, RuntimeError, ValueError:
                                continue
                        elif item.startswith(b"STEAM_COMPAT_DATA_PATH="):
                            raw_val = os.fsdecode(item[len(b"STEAM_COMPAT_DATA_PATH=") :])
                            if not raw_val:
                                continue
                            try:
                                resolved_compat = Path(raw_val).resolve(strict=False)
                                if (
                                    resolved_compat == compat_parent
                                    or (resolved_compat / "pfx").resolve(strict=False)
                                    == resolved_pfx
                                ):
                                    return True
                            except OSError, RuntimeError, ValueError:
                                continue
        except OSError as e:
            logger.debug("Error checking if Proton prefix is busy at %s: %s", prefix_dir, e)

        return False

    def get_prefix_state(self, prefix_dir: Path | None) -> ProtonPrefixState:
        """Return the initialization and lock state of a Proton prefix."""
        if not self.is_prefix_initialized(prefix_dir):
            return ProtonPrefixState.UNINITIALIZED
        if self.is_prefix_busy(prefix_dir):
            return ProtonPrefixState.BUSY
        return ProtonPrefixState.READY

    def get_dll_overrides(self, prefix_dir: Path | None) -> dict[str, str]:
        """
        Parses [Software\\Wine\\DllOverrides] from user.reg in prefix_dir.
        Handles Wine section header epoch timestamps, leading '*' key prefixes,
        typed string prefixes (e.g. str(2):), and trailing comments.
        Returns lowercased dictionary: {'winhttp': 'native,builtin', ...}
        """
        if not self.is_prefix_initialized(prefix_dir) or prefix_dir is None:
            return {}

        user_reg = Path(prefix_dir) / "user.reg"
        resolved = _resolve_reg_target(user_reg)
        if resolved is None:
            return {}
        target_path, _ = resolved
        overrides: dict[str, str] = {}

        try:
            raw_bytes = target_path.read_bytes()
            if not _has_valid_wine_header(raw_bytes):
                return {}
            in_dll_section = False

            for body, _ in _split_raw_lines(raw_bytes):
                line = _try_decode_line(body)
                if line is None:
                    continue
                stripped = line.strip()
                if not stripped or stripped.startswith((";", "#")):
                    continue

                header_match = _SECTION_HEADER_RE.match(stripped)
                if header_match:
                    norm_sec = _normalize_section_path(header_match.group(1))
                    in_dll_section = norm_sec == _DLL_OVERRIDES_SECTION_NORM
                    continue

                if in_dll_section and "=" in stripped:
                    parsed = _parse_reg_key_value(line)
                    if parsed is not None:
                        raw_key, _type_prefix, dll_val, _trailing, _leading = parsed
                        dll_key = _normalize_dll_key(raw_key)
                        if dll_key:
                            overrides[dll_key] = dll_val.strip()
        except OSError as e:
            logger.warning("Failed reading Wine DLL overrides from %s: %s", user_reg, e)

        return overrides

    def set_dll_override(
        self, prefix_dir: Path, dll_name: str, override_type: str = "native,builtin"
    ) -> bool:
        """
        Atomically injects or updates a DLL override in user.reg.
        Refuses to write if the prefix has not been initialized by Proton yet,
        contains an unsupported/invalid registry header or encoding (e.g. UTF-16),
        if inputs contain injection characters, or if an active wineserver is
        using the prefix.
        Serializes cross-instance/cross-process updates with an advisory flock,
        preserves untouched lines byte-for-byte, preserves file mode and symlinks,
        and rotates backups with a durable two-phase journal so failed writes
        never overwrite prior backup generations.
        """
        validated = _validate_override_inputs(dll_name, override_type)
        if validated is None:
            logger.warning(
                "Refusing to write invalid DLL override '%r'='%r'.",
                dll_name,
                override_type,
            )
            return False
        clean_dll, clean_type = validated

        with self._lock:
            prefix_path = Path(prefix_dir)
            if not self.is_prefix_initialized(prefix_path):
                logger.warning(
                    "Refusing to write DLL override '%s': Proton prefix at %s is not initialized.",
                    dll_name,
                    prefix_path,
                )
                return False

            if self.is_prefix_busy(prefix_path):
                logger.warning(
                    "Refusing to write DLL override '%s': Proton prefix at %s is busy.",
                    dll_name,
                    prefix_path,
                )
                return False

            user_reg = prefix_path / "user.reg"
            resolved = _resolve_reg_target(user_reg)
            if resolved is None:
                return False
            target_path, _ = resolved

            lock_path = target_path.with_name(f".{target_path.name}.dmm.lock")
            lock_fd: int | None = None
            staged_target: Path | None = None
            plan = None
            published = False
            try:
                lock_fd = os.open(
                    lock_path,
                    os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                fcntl.flock(lock_fd, fcntl.LOCK_EX)

                # Reconcile any interrupted prior backup rotation before reading
                reconcile_file_backups(target_path)

                # Re-verify target state and busy guard under the exclusive lock
                resolved_locked = _resolve_reg_target(user_reg)
                if resolved_locked is None:
                    return False
                target_path, orig_st = resolved_locked
                if self.is_prefix_busy(prefix_path):
                    logger.warning(
                        "Refusing to write DLL override '%s': Proton prefix at %s became busy.",
                        dll_name,
                        prefix_path,
                    )
                    return False

                orig_sig = (orig_st.st_dev, orig_st.st_ino, orig_st.st_size, orig_st.st_mtime_ns)
                orig_mode = stat.S_IMODE(orig_st.st_mode)

                original_bytes = target_path.read_bytes()
                if not _has_valid_wine_header(original_bytes):
                    logger.warning(
                        "Refusing to modify %s: missing or unsupported Wine registry header.",
                        target_path,
                    )
                    return False

                updated_bytes = self._inject_override_into_reg_bytes(
                    original_bytes, clean_dll, clean_type
                )

                # 1. Stage updated target file with preserved permissions and fsync
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=target_path.parent,
                    prefix=f".{target_path.name}.tmp.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp_file:
                    staged_target = Path(tmp_file.name)
                    try:
                        os.fchmod(tmp_file.fileno(), orig_mode)
                    except AttributeError, NotImplementedError:
                        os.chmod(staged_target, orig_mode)
                    tmp_file.write(updated_bytes)
                    tmp_file.flush()
                    os.fsync(tmp_file.fileno())

                # 2. Prepare durable backup rotation (leaves target & prior backups intact)
                plan = prepare_backup_rotation(target_path, staged_target, retention=1)

                # 3. Verify target was not modified externally right before publication
                try:
                    current_st = os.lstat(target_path)
                except OSError:
                    current_st = None
                if (
                    current_st is None
                    or (
                        current_st.st_dev,
                        current_st.st_ino,
                        current_st.st_size,
                        current_st.st_mtime_ns,
                    )
                    != orig_sig
                ):
                    logger.warning(
                        "Aborting user.reg update at %s: file changed concurrently.",
                        target_path,
                    )
                    if plan is not None:
                        abort_backup_rotation(plan, restore_target=False)
                        plan = None
                    if staged_target is not None:
                        staged_target.unlink(missing_ok=True)
                        staged_target = None
                    return False

                # 4. Atomically publish updated target file and sync directory
                os.replace(staged_target, target_path)
                staged_target = None
                published = True
                fsync_directory(target_path.parent)

                # 5. Commit backup rotation only after target publication succeeded
                if plan is not None:
                    commit_backup_rotation(plan)
                    plan = None
                return True
            except Exception as e:
                logger.error(
                    "Failed atomic update of Wine user.reg at %s: %s",
                    user_reg,
                    e,
                    exc_info=True,
                )
                if not published:
                    if plan is not None:
                        try:
                            abort_backup_rotation(plan, restore_target=False)
                        except Exception as abort_err:
                            logger.debug(
                                "Failed aborting pending backup rotation for %s: %s",
                                target_path,
                                abort_err,
                            )
                        plan = None
                    if staged_target is not None:
                        try:
                            staged_target.unlink(missing_ok=True)
                        except OSError as unlink_err:
                            logger.debug(
                                "Failed unlinking staged file %s: %s", staged_target, unlink_err
                            )
                return False
            finally:
                if lock_fd is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError as err:
                        logger.debug("Failed unlocking registry lock fd: %s", err)
                    try:
                        os.close(lock_fd)
                    except OSError as err:
                        logger.debug("Failed closing registry lock fd: %s", err)

    @staticmethod
    def _inject_override_into_reg_bytes(
        content: bytes, clean_dll: str, override_type: str
    ) -> bytes:
        """
        Update or insert a DLL override inside [Software\\Wine\\DllOverrides]
        operating on raw byte lines so untouched non-UTF-8 lines are preserved verbatim.
        Preserves leading '*' key prefixes, typed string prefixes, and trailing comments.
        """
        line_sep = b"\r\n" if b"\r\n" in content else b"\n"
        raw_lines = _split_raw_lines(content)
        default_entry_bytes = _format_override_line(clean_dll, "", override_type)

        in_target_section = False
        section_found = False
        key_updated = False
        last_non_empty_in_section = -1
        out_entries: list[tuple[bytes, bytes]] = []

        for body, nl in raw_lines:
            eff_nl = nl if nl else line_sep
            decoded = _try_decode_line(body)
            if decoded is None:
                # Non-UTF-8 line: emit raw bytes completely untouched
                out_entries.append((body, nl))
                if in_target_section and body.strip():
                    last_non_empty_in_section = len(out_entries) - 1
                continue

            stripped = decoded.strip()
            header_match = _SECTION_HEADER_RE.match(stripped)

            if header_match:
                if in_target_section and not key_updated:
                    insert_at = (
                        last_non_empty_in_section + 1
                        if last_non_empty_in_section >= 0
                        else len(out_entries)
                    )
                    out_entries.insert(insert_at, (default_entry_bytes, line_sep))
                    key_updated = True

                norm_sec = _normalize_section_path(header_match.group(1))
                if norm_sec == _DLL_OVERRIDES_SECTION_NORM:
                    in_target_section = True
                    section_found = True
                    last_non_empty_in_section = len(out_entries)
                else:
                    in_target_section = False

                out_entries.append((body, nl if nl else line_sep))
                continue

            if in_target_section:
                if stripped and not stripped.startswith((";", "#")) and "=" in stripped:
                    parsed = _parse_reg_key_value(decoded)
                    if parsed is not None:
                        raw_key, type_prefix, _val, trailing, leading_ws = parsed
                        if _normalize_dll_key(raw_key) == clean_dll:
                            if not key_updated:
                                updated_line = _format_override_line(
                                    raw_key,
                                    type_prefix,
                                    override_type,
                                    trailing=trailing,
                                    leading_ws=leading_ws,
                                )
                                out_entries.append((updated_line, eff_nl))
                                last_non_empty_in_section = len(out_entries) - 1
                                key_updated = True
                            # Skip duplicate entries (e.g. if both "*dll" and "dll" existed)
                            continue
                out_entries.append((body, nl))
                if stripped:
                    last_non_empty_in_section = len(out_entries) - 1
            else:
                out_entries.append((body, nl))

        if in_target_section and not key_updated:
            insert_at = (
                last_non_empty_in_section + 1
                if last_non_empty_in_section >= 0
                else len(out_entries)
            )
            if insert_at > 0 and out_entries[insert_at - 1][1] == b"":
                prev_body, _ = out_entries[insert_at - 1]
                out_entries[insert_at - 1] = (prev_body, line_sep)
            out_entries.insert(insert_at, (default_entry_bytes, line_sep))
            key_updated = True

        if not section_found:
            if out_entries:
                prev_body, prev_nl = out_entries[-1]
                if not prev_nl:
                    out_entries[-1] = (prev_body, line_sep)
                if prev_body.strip() != b"":
                    out_entries.append((b"", line_sep))
            out_entries.append((rb"[Software\\Wine\\DllOverrides]", line_sep))
            out_entries.append((default_entry_bytes, line_sep))

        return b"".join(body + nl for body, nl in out_entries)

    @classmethod
    def _inject_override_into_reg_text(
        cls, content: str, clean_dll: str, override_type: str
    ) -> str:
        """
        Update or insert '"<clean_dll>"="<override_type>"' inside
        [Software\\Wine\\DllOverrides] while preserving all other lines and formatting.
        """
        return cls._inject_override_into_reg_bytes(
            content.encode("utf-8"), clean_dll, override_type
        ).decode("utf-8")
