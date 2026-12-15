"""Proton prefix Wine registry (user.reg) reader and atomic modifier."""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
from pathlib import Path

from dunamodmanager.core.models.enums import ProtonPrefixState
from dunamodmanager.core.utils.atomic_io import atomic_write_text, rotate_file_backups

logger = logging.getLogger(__name__)

# Matches Wine registry section headers with optional trailing epoch timestamp:
# e.g. [Software\\Wine\\DllOverrides] 1728394012
_SECTION_HEADER_RE = re.compile(r"^\[([^\]]+)\]")

# Matches key-value pairs inside a Wine registry section:
# e.g. "winhttp"="native,builtin" or "*winhttp"="n,b"
_REG_KEY_VALUE_RE = re.compile(r'^"?([^"=]+)"?\s*=\s*"?([^"]*)"?$')

_DLL_OVERRIDES_SECTION_NORM = r"software\wine\dlloverrides"


def _normalize_section_path(section_raw: str) -> str:
    """Normalize Wine registry section path for case-insensitive comparison."""
    return re.sub(r"\\+", r"\\", section_raw.strip()).lower()


def _normalize_dll_key(key_raw: str) -> str:
    """Normalize a DLL key name by stripping quotes, leading '*', and '.dll' suffix."""
    return key_raw.strip().strip('"').lstrip("*").strip().lower().removesuffix(".dll")


class ProtonPrefixRegService:
    """Safe, atomic parser and modifier for Wine prefix registry files (user.reg)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def is_prefix_initialized(self, prefix_dir: Path | None) -> bool:
        """Returns True if prefix_dir exists and contains an initialized user.reg."""
        if prefix_dir is None:
            return False
        try:
            p = Path(prefix_dir)
            return p.is_dir() and (p / "user.reg").is_file()
        except OSError as e:
            logger.debug("Failed checking prefix path %s: %s", prefix_dir, e)
            return False

    def is_prefix_busy(self, prefix_dir: Path | None) -> bool:
        """
        Checks if an active wineserver or Wine process is currently using prefix_dir.
        Checks Wine's /tmp/.wine-<uid>/server-<dev>-<ino>/socket first,
        then falls back to inspecting /proc environ for WINEPREFIX.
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

            # 2. Check /proc for processes with WINEPREFIX matching resolved_pfx
            pfx_bytes = f"WINEPREFIX={resolved_pfx}".encode("utf-8")
            compat_parent = resolved_pfx.parent
            compat_bytes = f"STEAM_COMPAT_DATA_PATH={compat_parent}".encode("utf-8")
            proc_root = Path("/proc")
            if proc_root.is_dir():
                my_pid = str(os.getpid())
                for entry in proc_root.iterdir():
                    if not entry.name.isdigit() or entry.name == my_pid:
                        continue
                    try:
                        env_data = (entry / "environ").read_bytes()
                        if pfx_bytes in env_data or compat_bytes in env_data:
                            return True
                    except OSError as e:
                        logger.debug("Could not read /proc/%s/environ: %s", entry.name, e)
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
        Handles Wine section header epoch timestamps and leading '*' key prefixes.
        Returns lowercased dictionary: {'winhttp': 'native,builtin', ...}
        """
        if not self.is_prefix_initialized(prefix_dir) or prefix_dir is None:
            return {}

        user_reg = Path(prefix_dir) / "user.reg"
        overrides: dict[str, str] = {}

        try:
            content = user_reg.read_text(encoding="utf-8", errors="replace")
            in_dll_section = False

            for line in content.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith((";", "#")):
                    continue

                header_match = _SECTION_HEADER_RE.match(stripped)
                if header_match:
                    norm_sec = _normalize_section_path(header_match.group(1))
                    in_dll_section = norm_sec == _DLL_OVERRIDES_SECTION_NORM
                    continue

                if in_dll_section and "=" in stripped:
                    kv_match = _REG_KEY_VALUE_RE.match(stripped)
                    if kv_match:
                        dll_key = _normalize_dll_key(kv_match.group(1))
                        dll_val = kv_match.group(2).strip()
                        if dll_key:
                            overrides[dll_key] = dll_val
        except OSError as e:
            logger.warning("Failed reading Wine DLL overrides from %s: %s", user_reg, e)

        return overrides

    def set_dll_override(
        self, prefix_dir: Path, dll_name: str, override_type: str = "native,builtin"
    ) -> bool:
        """
        Atomically injects or updates a DLL override in user.reg.
        Refuses to write if the prefix has not been initialized by Proton yet
        or if an active wineserver is using the prefix.
        Preserves all comments, section timestamps, other sections, and existing keys.
        Uses atomic backup rotation and fsync-backed replacement.
        """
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

            clean_dll = _normalize_dll_key(dll_name)
            clean_type = override_type.strip()
            if not clean_dll:
                return False

            user_reg = prefix_path / "user.reg"
            backup_path = prefix_path / "user.reg.dmm.bak"

            try:
                original_content = user_reg.read_text(encoding="utf-8", errors="replace")
                updated_content = self._inject_override_into_reg_text(
                    original_content, clean_dll, clean_type
                )

                # 1. Atomically rotate backup snapshot before modifying
                rotate_file_backups(user_reg, retention=1)

                # 2. Atomically write updated user.reg with file and directory fsync
                atomic_write_text(user_reg, updated_content, encoding="utf-8")
                return True
            except Exception as e:
                logger.error(
                    "Failed atomic update of Wine user.reg at %s: %s",
                    user_reg,
                    e,
                    exc_info=True,
                )
                # Restore from backup if user.reg was missing or corrupted
                if backup_path.is_file() and not user_reg.is_file():
                    try:
                        shutil.copy2(backup_path, user_reg)
                    except OSError as e:
                        logger.debug("Failed restoring user.reg from backup %s: %s", backup_path, e)
                return False

    @staticmethod
    def _inject_override_into_reg_text(content: str, clean_dll: str, override_type: str) -> str:
        """
        Update or insert '"<clean_dll>"="<override_type>"' inside
        [Software\\Wine\\DllOverrides] while preserving all other lines and formatting.
        """
        line_sep = "\r\n" if "\r\n" in content else "\n"
        lines = content.splitlines()
        new_entry_line = f'"{clean_dll}"="{override_type}"'

        in_target_section = False
        section_found = False
        key_updated = False
        last_non_empty_in_section = -1
        out_lines: list[str] = []

        for line in lines:
            stripped = line.strip()
            header_match = _SECTION_HEADER_RE.match(stripped)

            if header_match:
                if in_target_section and not key_updated:
                    # Insert before trailing blank lines of the target section
                    insert_at = (
                        last_non_empty_in_section + 1
                        if last_non_empty_in_section >= 0
                        else len(out_lines)
                    )
                    out_lines.insert(insert_at, new_entry_line)
                    key_updated = True

                norm_sec = _normalize_section_path(header_match.group(1))
                if norm_sec == _DLL_OVERRIDES_SECTION_NORM:
                    in_target_section = True
                    section_found = True
                    last_non_empty_in_section = len(out_lines)
                else:
                    in_target_section = False

                out_lines.append(line)
                continue

            if in_target_section:
                if stripped and not stripped.startswith((";", "#")) and "=" in stripped:
                    kv_match = _REG_KEY_VALUE_RE.match(stripped)
                    if kv_match and _normalize_dll_key(kv_match.group(1)) == clean_dll:
                        if not key_updated:
                            out_lines.append(new_entry_line)
                            last_non_empty_in_section = len(out_lines) - 1
                            key_updated = True
                        # Skip duplicate entries (e.g. if both "*dll" and "dll" existed)
                        continue
                out_lines.append(line)
                if stripped:
                    last_non_empty_in_section = len(out_lines) - 1
            else:
                out_lines.append(line)

        if in_target_section and not key_updated:
            insert_at = (
                last_non_empty_in_section + 1 if last_non_empty_in_section >= 0 else len(out_lines)
            )
            out_lines.insert(insert_at, new_entry_line)
            key_updated = True

        if not section_found:
            if out_lines and out_lines[-1].strip() != "":
                out_lines.append("")
            out_lines.append(r"[Software\\Wine\\DllOverrides]")
            out_lines.append(new_entry_line)

        return line_sep.join(out_lines) + line_sep
