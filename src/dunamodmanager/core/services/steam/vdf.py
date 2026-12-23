"""Steam VDF localconfig parser and LaunchOptions merger for Proton DLL overrides."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from pathlib import Path

from dunamodmanager.core.steam import find_steam_roots

logger = logging.getLogger(__name__)

# Matches comments, quoted VDF strings (with escapes), braces, or unquoted KeyValues tokens
_VDF_TOKEN_RE = re.compile(
    r'//[^\r\n]*|"((?:\\.|[^"\\])*)"|(\{)|(\})|([^\s"{}]+)',
    re.MULTILINE,
)

# Matches standalone leading KEY=VALUE environment variable tokens
_ENV_ASSIGN_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=(?:"(?:\\.|[^"\\])*"|\'[^\']*\'|\S+)$')

_LAUNCH_OPTIONS_SECTION_PREFIX = (
    "userlocalconfigstore",
    "software",
    "valve",
    "steam",
    "apps",
)


def _iter_vdf_tokens(content: str) -> Iterator[tuple[str | None, bool, bool]]:
    """Yield (unescaped_string_or_none, is_open_brace, is_close_brace) from KeyValues text."""
    for match in _VDF_TOKEN_RE.finditer(content):
        quoted_val, open_brace, close_brace, unquoted_val = match.groups()
        if quoted_val is not None:
            yield _unescape_vdf_string(quoted_val), False, False
        elif unquoted_val is not None:
            yield unquoted_val, False, False
        elif open_brace is not None:
            yield None, True, False
        elif close_brace is not None:
            yield None, False, True


def _read_vdf_text(path: Path) -> str:
    """Read a Valve KeyValues file preserving non-UTF-8 byte values losslessly."""
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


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
        content = _read_vdf_text(path)
    except FileNotFoundError:
        return None
    except OSError as err:
        logger.debug("Could not read Steam configuration %s: %s", path, err)
        return None

    stack: list[str] = []
    key: str | None = None
    values: dict[str, str | None] = {}
    for value, opening, closing in _iter_vdf_tokens(content):
        if value is not None:
            if key is None:
                key = value.lower()
            else:
                if tuple(stack) == section:
                    values[key] = value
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


def _tokenize_launch_options(launch_str: str) -> list[str]:
    """Split a LaunchOptions string on unquoted whitespace, preserving quotes and escapes."""
    tokens: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(launch_str)
    while i < n:
        ch = launch_str[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
        elif in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(launch_str[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
        else:
            if ch.isspace():
                if buf:
                    tokens.append("".join(buf))
                    buf = []
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(launch_str[i + 1])
                i += 2
                continue
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            buf.append(ch)
            i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def _strip_outer_quotes(raw_val: str) -> str:
    """Strip one pair of matching surrounding quotes without double-unescaping backslashes."""
    if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ('"', "'"):
        return raw_val[1:-1]
    return raw_val


def parse_winedlloverrides(raw_value: str) -> dict[str, str]:
    """Parse a WINEDLLOVERRIDES value string into lowercased DLL->mode pairs.

    Supports semicolon-delimited entries, comma-grouped DLL lists, leading '*',
    and optional '.dll' suffixes.
    """
    overrides: dict[str, str] = {}
    if not raw_value:
        return overrides
    for segment in raw_value.split(";"):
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


def _steamid64_to_account_id(steam_id_64: str) -> str | None:
    """Convert a SteamID64 string to a userdata account directory ID."""
    if not steam_id_64.isdigit():
        return None
    val = int(steam_id_64)
    account_id = val - 76561197960265728
    return str(account_id) if account_id > 0 else None


def normalize_override_mode(mode: str) -> list[str]:
    """Normalize Wine override mode string ('n,b' or 'native,builtin') into canonical tokens."""
    tokens: list[str] = []
    for part in mode.strip().lower().split(","):
        p = part.strip()
        if p in ("n", "native"):
            tokens.append("native")
        elif p in ("b", "builtin"):
            tokens.append("builtin")
        elif p in ("d", "disabled"):
            tokens.append("disabled")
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
    short_map = {"native": "n", "builtin": "b", "disabled": "d"}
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

    @staticmethod
    def _most_recent_account_id(steam_root: Path) -> str | None:
        """Return the userdata account ID marked MostRecent=1 in loginusers.vdf if present."""
        loginusers = steam_root / "config" / "loginusers.vdf"
        if not loginusers.is_file():
            return None
        try:
            content = _read_vdf_text(loginusers)
        except OSError:
            return None

        stack: list[str] = []
        pending_key: str | None = None
        current_user_id: str | None = None
        for value, opening, closing in _iter_vdf_tokens(content):
            if value is not None:
                if pending_key is None:
                    pending_key = value
                else:
                    if (
                        len(stack) == 2
                        and stack[0] == "users"
                        and pending_key.lower() == "mostrecent"
                        and value == "1"
                        and current_user_id
                    ):
                        return _steamid64_to_account_id(current_user_id)
                    pending_key = None
            elif opening:
                sec = (pending_key or "").lower()
                if len(stack) == 1 and stack[0] == "users":
                    current_user_id = pending_key
                stack.append(sec)
                pending_key = None
            elif closing and stack:
                if len(stack) == 2:
                    current_user_id = None
                stack.pop()
                pending_key = None
        return None

    def _find_localconfig_files(self) -> list[Path]:
        """Locate userdata/<id>/config/localconfig.vdf files ordered by active user then mtime."""
        candidates: list[tuple[int, float, Path]] = []
        seen: set[str] = set()

        for root in self.get_steam_roots():
            most_recent_id = self._most_recent_account_id(root)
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
                            is_recent = (
                                1 if (most_recent_id and user_dir.name == most_recent_id) else 0
                            )
                            candidates.append((is_recent, mtime, vdf_path))
            except OSError as e:
                logger.debug("Failed scanning Steam userdata directory %s: %s", userdata_dir, e)

        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [path for _, _, path in candidates]

    def get_launch_options(self, app_id: str | int) -> str | None:
        """
        Finds and returns the configured LaunchOptions string for the given app_id
        across discovered Steam userdata accounts. Stops scanning older accounts
        once the most-recent account containing the app entry is found.
        """
        target_app_id = str(app_id).strip().lower()
        if not target_app_id:
            return None

        for vdf_path in self._find_localconfig_files():
            try:
                content = _read_vdf_text(vdf_path)
                found, launch_opts = self._extract_launch_options_from_vdf(content, target_app_id)
                if found:
                    return launch_opts
            except OSError as e:
                logger.debug("Failed reading localconfig.vdf at %s: %s", vdf_path, e)

        return None

    @staticmethod
    def _extract_launch_options_from_vdf(
        content: str, target_app_id: str
    ) -> tuple[bool, str | None]:
        """
        Stack-based KeyValues VDF parser that extracts LaunchOptions for target_app_id
        strictly under UserLocalConfigStore -> Software -> Valve -> Steam -> apps -> <app_id>,
        using last-wins semantics for duplicate keys.
        Returns (app_found, launch_options_or_none).
        """
        target_section = (*_LAUNCH_OPTIONS_SECTION_PREFIX, target_app_id)
        stack: list[str] = []
        pending_key: str | None = None
        app_found = False
        launch_options: str | None = None

        for value, opening, closing in _iter_vdf_tokens(content):
            if value is not None:
                if pending_key is None:
                    pending_key = value
                else:
                    if tuple(stack) == target_section and pending_key.lower() == "launchoptions":
                        launch_options = value
                    pending_key = None
            elif opening:
                section_name = (pending_key or "").lower()
                stack.append(section_name)
                pending_key = None
                if tuple(stack) == target_section:
                    app_found = True
            elif closing:
                pending_key = None
                if stack:
                    stack.pop()

        if app_found:
            return True, launch_options
        return False, None

    def parse_env_overrides_from_launch_options(self, launch_str: str | None) -> dict[str, str]:
        """
        Extracts standalone WINEDLLOVERRIDES tokens occurring before %command%.
        Supports both individual ('version=n,b;winmm=n,b') and comma-grouped
        ('dinput8,version=n,b') syntax without double-unescaping VDF values.
        """
        if not launch_str:
            return {}

        overrides: dict[str, str] = {}
        for token in _tokenize_launch_options(launch_str):
            if token == "%command%":
                break
            if token.startswith("WINEDLLOVERRIDES="):
                raw_val = _strip_outer_quotes(token[len("WINEDLLOVERRIDES=") :])
                overrides.update(parse_winedlloverrides(raw_val))

        return overrides

    def merge_launch_options(self, original_launch: str | None, additions: list[str]) -> str:
        """
        Intelligently merges required DLL overrides (e.g. 'winhttp=n,b') into
        an existing launch string, preserving gamemoderun, mangohud, custom env vars,
        trailing game CLI flags, and ensuring %command% is present.
        Only standalone WINEDLLOVERRIDES= assignments before %command% are consolidated.
        """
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

        tokens = _tokenize_launch_options(orig)
        cmd_idx = tokens.index("%command%") if "%command%" in tokens else len(tokens)
        override_indices = [
            idx for idx in range(cmd_idx) if tokens[idx].startswith("WINEDLLOVERRIDES=")
        ]

        # Case 2: One or more standalone WINEDLLOVERRIDES= tokens exist before %command%
        if override_indices:
            ordered_dlls: list[str] = []
            dll_modes: dict[str, str] = {}
            passthrough_segments: list[str] = []

            for idx in override_indices:
                raw_existing = _strip_outer_quotes(tokens[idx][len("WINEDLLOVERRIDES=") :])
                for segment in raw_existing.split(";"):
                    seg = segment.strip()
                    if not seg:
                        continue
                    if "=" not in seg:
                        passthrough_segments.append(seg)
                        continue
                    lhs, mode = seg.split("=", 1)
                    mode_clean = mode.strip()
                    dll_parts = [
                        p.strip().lstrip("*").lower().removesuffix(".dll")
                        for p in lhs.split(",")
                        if p.strip()
                    ]
                    # Preserve non-override key=value segments containing escapes verbatim
                    if "\\" in mode_clean:
                        passthrough_segments.append(seg)
                        continue
                    for dll_name in dll_parts:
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

            rebuilt_segments = passthrough_segments + [f"{d}={dll_modes[d]}" for d in ordered_dlls]
            # Keep passthrough segments in their relative order when possible
            if passthrough_segments and any("\\" in s for s in passthrough_segments):
                ordered_out: list[str] = []
                seen_keys: set[str] = set()
                for idx in override_indices:
                    raw_existing = _strip_outer_quotes(tokens[idx][len("WINEDLLOVERRIDES=") :])
                    for segment in raw_existing.split(";"):
                        seg = segment.strip()
                        if not seg:
                            continue
                        if "=" not in seg or "\\" in seg.split("=", 1)[1]:
                            if seg not in ordered_out:
                                ordered_out.append(seg)
                            continue
                        lhs = seg.split("=", 1)[0]
                        for dll_part in lhs.split(","):
                            dll_name = dll_part.strip().lstrip("*").lower().removesuffix(".dll")
                            if dll_name and dll_name not in seen_keys:
                                seen_keys.add(dll_name)
                                ordered_out.append(f"{dll_name}={dll_modes[dll_name]}")
                for d in ordered_dlls:
                    if d not in seen_keys:
                        seen_keys.add(d)
                        ordered_out.append(f"{d}={dll_modes[d]}")
                rebuilt_segments = ordered_out
            else:
                rebuilt_segments = [
                    f"{d}={dll_modes[d]}" for d in ordered_dlls
                ] + passthrough_segments

            new_env_token = f'WINEDLLOVERRIDES="{";".join(rebuilt_segments)}"'
            first_idx = override_indices[0]
            drop_indices = set(override_indices[1:])
            new_tokens: list[str] = []
            for idx, tok in enumerate(tokens):
                if idx == first_idx:
                    new_tokens.append(new_env_token)
                elif idx in drop_indices:
                    continue
                else:
                    new_tokens.append(tok)

            merged = " ".join(new_tokens)
            if "%command%" not in new_tokens:
                merged = self._ensure_command_placeholder(merged)
            return merged

        # Case 3: WINEDLLOVERRIDES= does not exist before %command%
        joined = ";".join(f"{dll}={mode}" for dll, mode in required_pairs)
        env_prefix = f'WINEDLLOVERRIDES="{joined}"'

        if "%command%" in tokens:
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

        tokens = _tokenize_launch_options(orig)
        if "%command%" in tokens:
            cmd_idx = tokens.index("%command%")
            tokens = [*tokens[:cmd_idx], wrapper_base, "%command%", *tokens[cmd_idx + 1 :]]
            return " ".join(tokens)

        env_tokens: list[str] = []
        idx = 0
        while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
            env_tokens.append(tokens[idx])
            idx += 1
        rest = tokens[idx:]
        if not rest:
            return " ".join([*env_tokens, wrapper_cmd])
        if rest[0].startswith(("-", "+", "/")):
            return " ".join([*env_tokens, wrapper_cmd, *rest])
        return " ".join([*env_tokens, *rest, wrapper_cmd])

    @staticmethod
    def _ensure_command_placeholder(launch_str: str) -> str:
        """
        Insert %command% into a launch string that lacks it, placing env assignments
        and wrapper commands before %command% and game CLI flags (-foo, +bar, /baz)
        after %command%.
        """
        tokens = _tokenize_launch_options(launch_str)
        env_tokens: list[str] = []
        idx = 0
        while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
            env_tokens.append(tokens[idx])
            idx += 1

        rest = tokens[idx:]
        if not rest:
            return " ".join([*env_tokens, "%command%"])

        if rest[0].startswith(("-", "+", "/")):
            return " ".join([*env_tokens, "%command%", *rest])

        # If no '--' wrapper separator is present, place %command% before trailing game flags
        if "--" not in rest:
            for offset in range(1, len(rest)):
                if rest[offset].startswith(("-", "+", "/")):
                    return " ".join([*env_tokens, *rest[:offset], "%command%", *rest[offset:]])

        return " ".join([*env_tokens, *rest, "%command%"])
