"""Steam VDF localconfig parser and LaunchOptions merger for Proton DLL overrides."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from dunamodmanager.core.steam import find_steam_roots

logger = logging.getLogger(__name__)

# Matches quoted VDF strings (with escaped quotes/backslashes), braces, or comments
_VDF_TOKEN_RE = re.compile(
    r'//[^\r\n]*|"((?:\\.|[^"\\])*)"|(\{)|(\})',
    re.MULTILINE,
)

# Matches WINEDLLOVERRIDES="...", WINEDLLOVERRIDES='...', or WINEDLLOVERRIDES=unquoted
_WINEDLLOVERRIDES_RE = re.compile(r"""WINEDLLOVERRIDES=(?:"((?:\\.|[^"\\])*)"|'([^']*)'|(\S+))""")

# Matches leading KEY=VALUE environment variable tokens
_ENV_ASSIGN_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=(?:"(?:\\.|[^"\\])*"|\'[^\']*\'|\S+)$')


def _unescape_vdf_string(raw: str) -> str:
    """Unescape Valve KeyValues escaped characters inside a quoted string."""
    if "\\" not in raw:
        return raw
    result: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == '"':
                result.append('"')
            elif nxt == "\\":
                result.append("\\")
            elif nxt == "n":
                result.append("\n")
            elif nxt == "t":
                result.append("\t")
            else:
                result.append(nxt)
            i += 2
        else:
            result.append(ch)
            i += 1
    return "".join(result)


def _read_vdf_section(path: Path, section: tuple[str, ...]) -> dict[str, str | None] | None:
    """Read direct keys in a KeyValues section. Subsections have a null value."""
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError as err:
        logger.debug("Could not read Steam configuration %s: %s", path, err)
        return None

    stack: list[str] = []
    key: str | None = None
    values: dict[str, str | None] = {}
    for match in _VDF_TOKEN_RE.finditer(content):
        value, opening, closing = match.groups()
        if value is not None:
            if key is None:
                key = _unescape_vdf_string(value).lower()
            else:
                if tuple(stack) == section:
                    values[key] = _unescape_vdf_string(value)
                key = None
        elif opening:
            if tuple(stack) == section and key is not None:
                values[key] = None
            stack.append(key or "")
            key = None
        elif closing and stack:
            if tuple(stack) == section:
                return values
            stack.pop()
            key = None
    return None


def normalize_override_mode(mode: str) -> list[str]:
    """Normalize Wine override mode string ('n,b' or 'native,builtin') into canonical tokens."""
    tokens: list[str] = []
    for part in mode.strip().lower().split(","):
        p = part.strip()
        if p in ("n", "native"):
            tokens.append("native")
        elif p in ("b", "builtin"):
            tokens.append("builtin")
        elif p:
            tokens.append(p)
    return tokens


def is_override_mode_satisfied(
    actual_mode: str | None, required_mode: str = "native,builtin"
) -> bool:
    """
    Check if actual_mode satisfies required_mode.
    For 'native,builtin' (or 'n,b'), native must be enabled and prioritized first.
    """
    if not actual_mode:
        return False
    actual_tokens = normalize_override_mode(actual_mode)
    req_tokens = normalize_override_mode(required_mode)
    if not actual_tokens or not req_tokens:
        return False

    if req_tokens[0] == "native":
        return actual_tokens[0] == "native"
    return actual_tokens == req_tokens


def _to_short_override_mode(mode: str) -> str:
    """Convert override mode ('native,builtin') to concise Steam launch option form ('n,b')."""
    tokens = normalize_override_mode(mode)
    if not tokens:
        return "n,b"
    short_map = {"native": "n", "builtin": "b"}
    return ",".join(short_map.get(t, t) for t in tokens)


class SteamVdfService:
    """Discovers and parses Steam localconfig.vdf and merges LaunchOptions safely."""

    def __init__(self, steam_roots: list[Path] | None = None) -> None:
        self._steam_roots = steam_roots

    def get_steam_roots(self) -> list[Path]:
        """Discovers native Steam, custom libraries, and Flatpak Steam paths."""
        if self._steam_roots is not None:
            return [p for p in self._steam_roots if p.exists()]
        return find_steam_roots()

    def get_compatibility_tool(self, app_id: str, game_root: Path | None) -> str | None:
        """Read the game's Steam Play override, preferring the Steam client that owns it."""
        roots = self.get_steam_roots()
        if game_root is not None:
            roots.sort(key=lambda root: not game_root.is_relative_to(root / "steamapps"))
        section = ("installconfigstore", "software", "valve", "steam", "compattoolmapping", app_id)
        for root in roots:
            config_path = root / "config/config.vdf"
            values = _read_vdf_section(config_path, section)
            if values is not None:
                return values.get("name")
            if (
                game_root is not None
                and game_root.is_relative_to(root / "steamapps")
                and config_path.is_file()
            ):
                break
        return None

    @staticmethod
    def has_installed_depot(game_root: Path, app_id: str, depot_id: str) -> bool | None:
        """Check the install's app manifest, returning None when the depot list is unavailable."""
        if game_root.parent.name != "common" or game_root.parent.parent.name != "steamapps":
            return None
        manifest = game_root.parent.parent / f"appmanifest_{app_id}.acf"
        depots = _read_vdf_section(manifest, ("appstate", "installeddepots"))
        return depot_id in depots if depots is not None else None

    def _find_localconfig_files(self) -> list[Path]:
        """Locate all userdata/<id>/config/localconfig.vdf files ordered by mtime descending."""
        candidates: list[tuple[float, Path]] = []
        seen: set[str] = set()

        for root in self.get_steam_roots():
            userdata_dir = root / "userdata"
            if not userdata_dir.is_dir():
                continue
            try:
                for user_dir in userdata_dir.iterdir():
                    if not user_dir.is_dir():
                        continue
                    vdf_path = user_dir / "config" / "localconfig.vdf"
                    if vdf_path.is_file():
                        resolved = str(vdf_path.resolve())
                        if resolved not in seen:
                            seen.add(resolved)
                            try:
                                mtime = vdf_path.stat().st_mtime
                            except OSError as e:
                                logger.debug(
                                    "Failed stating %s, defaulting mtime to 0.0: %s",
                                    vdf_path,
                                    e,
                                )
                                mtime = 0.0
                            candidates.append((mtime, vdf_path))
            except OSError as e:
                logger.debug("Failed scanning Steam userdata directory %s: %s", userdata_dir, e)

        candidates.sort(key=lambda item: item[0], reverse=True)
        return [path for _, path in candidates]

    def get_launch_options(self, app_id: str | int) -> str | None:
        """
        Finds and returns the configured LaunchOptions string for the given app_id
        across discovered Steam userdata accounts.
        """
        target_app_id = str(app_id).strip().lower()
        if not target_app_id:
            return None

        fallback_opts: str | None = None
        for vdf_path in self._find_localconfig_files():
            try:
                content = vdf_path.read_text(encoding="utf-8", errors="replace")
                found, launch_opts = self._extract_launch_options_from_vdf(content, target_app_id)
                if found:
                    if launch_opts:
                        return launch_opts
                    if fallback_opts is None and launch_opts is not None:
                        fallback_opts = launch_opts
            except OSError as e:
                logger.debug("Failed reading localconfig.vdf at %s: %s", vdf_path, e)

        return fallback_opts

    @staticmethod
    def _extract_launch_options_from_vdf(
        content: str, target_app_id: str
    ) -> tuple[bool, str | None]:
        """
        Stack-based KeyValues VDF parser that extracts LaunchOptions for target_app_id
        under an 'apps' section. Returns (app_found, launch_options_or_none).
        """
        stack: list[str] = []
        pending_key: str | None = None
        app_found = False

        for match in _VDF_TOKEN_RE.finditer(content):
            str_val, open_brace, close_brace = match.groups()
            if str_val is not None:
                if pending_key is None:
                    pending_key = _unescape_vdf_string(str_val)
                else:
                    val = _unescape_vdf_string(str_val)
                    # Check if we are directly inside [..., "apps", "<target_app_id>"]
                    if (
                        len(stack) >= 2
                        and stack[-2] == "apps"
                        and stack[-1] == target_app_id
                        and pending_key.lower() == "launchoptions"
                    ):
                        return True, val
                    pending_key = None
            elif open_brace is not None:
                section_name = (pending_key or "").lower()
                stack.append(section_name)
                pending_key = None
                if len(stack) >= 2 and stack[-2] == "apps" and stack[-1] == target_app_id:
                    app_found = True
            elif close_brace is not None:
                pending_key = None
                if stack:
                    stack.pop()

        if app_found:
            return True, None
        return False, None

    def parse_env_overrides_from_launch_options(self, launch_str: str | None) -> dict[str, str]:
        """
        Extracts WINEDLLOVERRIDES tokens from a launch options string.
        Supports both individual ('version=n,b;winmm=n,b') and comma-grouped
        ('dinput8,version=n,b') syntax.
        """
        if not launch_str:
            return {}

        overrides: dict[str, str] = {}
        for match in _WINEDLLOVERRIDES_RE.finditer(launch_str):
            raw_val = match.group(1) or match.group(2) or match.group(3) or ""
            raw_val = _unescape_vdf_string(raw_val)
            for segment in raw_val.split(";"):
                seg = segment.strip()
                if not seg or "=" not in seg:
                    continue
                lhs, mode = seg.split("=", 1)
                mode_clean = mode.strip().lower()
                for dll_part in lhs.split(","):
                    dll_name = dll_part.strip().lstrip("*").lower().removesuffix(".dll")
                    if dll_name:
                        overrides[dll_name] = mode_clean

        return overrides

    def merge_launch_options(self, original_launch: str | None, additions: list[str]) -> str:
        """
        Intelligently merges required DLL overrides (e.g. 'winhttp=n,b') into
        an existing launch string, preserving gamemoderun, mangohud, custom env vars,
        trailing game CLI flags, and ensuring %command% is present.
        """
        # Parse additions into ordered (dll, mode) pairs
        required_pairs: list[tuple[str, str]] = []
        seen_req: set[str] = set()
        for item in additions:
            for sub in item.split(";"):
                sub_clean = sub.strip()
                if not sub_clean:
                    continue
                if "=" in sub_clean:
                    lhs, mode = sub_clean.split("=", 1)
                    short_mode = _to_short_override_mode(mode)
                else:
                    lhs = sub_clean
                    short_mode = "n,b"
                for dll_part in lhs.split(","):
                    dll_name = dll_part.strip().lstrip("*").lower().removesuffix(".dll")
                    if dll_name and dll_name not in seen_req:
                        seen_req.add(dll_name)
                        required_pairs.append((dll_name, short_mode))

        orig = (original_launch or "").strip()
        if not required_pairs:
            return orig or "%command%"

        # Case 1: Empty launch options
        if not orig:
            joined = ";".join(f"{dll}={mode}" for dll, mode in required_pairs)
            return f'WINEDLLOVERRIDES="{joined}" %command%'

        # Case 2: WINEDLLOVERRIDES= already exists in original_launch
        match = _WINEDLLOVERRIDES_RE.search(orig)
        if match:
            raw_existing = match.group(1) or match.group(2) or match.group(3) or ""
            raw_existing = _unescape_vdf_string(raw_existing)

            ordered_dlls: list[str] = []
            dll_modes: dict[str, str] = {}
            passthrough_segments: list[str] = []

            for segment in raw_existing.split(";"):
                seg = segment.strip()
                if not seg:
                    continue
                if "=" not in seg:
                    passthrough_segments.append(seg)
                    continue
                lhs, mode = seg.split("=", 1)
                mode_clean = mode.strip()
                for dll_part in lhs.split(","):
                    dll_name = dll_part.strip().lstrip("*").lower().removesuffix(".dll")
                    if dll_name:
                        if dll_name not in dll_modes:
                            ordered_dlls.append(dll_name)
                        dll_modes[dll_name] = mode_clean

            for req_dll, req_mode in required_pairs:
                if req_dll not in dll_modes:
                    ordered_dlls.append(req_dll)
                    dll_modes[req_dll] = req_mode
                elif not is_override_mode_satisfied(dll_modes[req_dll], req_mode):
                    dll_modes[req_dll] = req_mode

            rebuilt_segments = [f"{d}={dll_modes[d]}" for d in ordered_dlls] + passthrough_segments
            new_env_token = f'WINEDLLOVERRIDES="{";".join(rebuilt_segments)}"'
            merged = orig[: match.start()] + new_env_token + orig[match.end() :]

            if "%command%" not in merged:
                merged = self._ensure_command_placeholder(merged)
            return merged

        # Case 3: WINEDLLOVERRIDES= does not exist yet
        joined = ";".join(f"{dll}={mode}" for dll, mode in required_pairs)
        env_prefix = f'WINEDLLOVERRIDES="{joined}"'

        if "%command%" in orig:
            return f"{env_prefix} {orig}"

        return self._ensure_command_placeholder(f"{env_prefix} {orig}")

    def has_wrapper_in_launch_options(
        self, launch_str: str | None, wrapper_name: str = "run_bepinex.sh"
    ) -> bool:
        """
        Check if wrapper script (e.g. 'run_bepinex.sh') is present in launch options.
        """
        if not launch_str:
            return False
        clean = launch_str.strip()
        pattern = re.compile(
            rf"(?:^|\s|/|\"|')({re.escape(wrapper_name)})(?:$|\s|\"|')",
            re.IGNORECASE,
        )
        return bool(pattern.search(clean))

    def merge_wrapper_launch_options(
        self,
        original_launch: str | None,
        wrapper_cmd: str = "./run_bepinex.sh %command%",
    ) -> str:
        """
        Merges a Linux native wrapper command (e.g. './run_bepinex.sh %command%') into
        existing Steam launch options without duplicating or corrupting options.
        """
        orig = (original_launch or "").strip()
        if not orig:
            return wrapper_cmd

        wrapper_base = wrapper_cmd.replace("%command%", "").strip()
        script_name = wrapper_base.lstrip("./").strip()

        if self.has_wrapper_in_launch_options(orig, script_name):
            return orig

        if "%command%" in orig:
            return orig.replace("%command%", f"{wrapper_base} %command%")

        return f"{orig} {wrapper_cmd}".strip()

    @staticmethod
    def _ensure_command_placeholder(launch_str: str) -> str:
        """
        Insert %command% into a launch string that lacks it, placing env assignments
        before %command% and game CLI flags (-foo, +bar, /baz) after %command%.
        """
        tokens = launch_str.split()
        env_tokens: list[str] = []
        idx = 0
        while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
            env_tokens.append(tokens[idx])
            idx += 1

        rest = tokens[idx:]
        if not rest:
            return " ".join(env_tokens + ["%command%"])

        # Place %command% before CLI flags (starts with -, +, or /)
        if rest[0].startswith(("-", "+", "/")):
            return " ".join(env_tokens + ["%command%"] + rest)

        # Otherwise (e.g. 'gamemoderun' without %command%), append %command% at the end
        return " ".join(env_tokens + rest + ["%command%"])
