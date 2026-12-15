"""Multi-format profile importers and translation engine.

Supports:
- Dunamodmanager native JSON profiles
- Vortex profiles (modState) and Vortex collections (collection.json / info.json)
- Mod Organizer 2 (MO2) modlist.txt and profile ZIP archives (with meta.ini parsing)
- URL lists and freeform text containing Nexus/NXM mod links
"""

import configparser
import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference, normalize_mod_uid
from dunamodmanager.core.utils.mod_url_parser import parse_mod_links

logger = logging.getLogger(__name__)

MAX_PROFILE_INPUT = 8 * 1024 * 1024
MAX_PROFILE_EXPANDED = 16 * 1024 * 1024
MAX_PROFILE_MEMBERS = 10000
MAX_PROFILE_ITEMS = 10000


def _check_input_size(size: int) -> None:
    if size > MAX_PROFILE_INPUT:
        raise ValueError("Profile input is too large")


def _check_items(count: int) -> None:
    if count > MAX_PROFILE_ITEMS:
        raise ValueError("Profile contains too many items")


@dataclass
class ImportedModItem:
    """Normalized mod representation parsed from an external profile format."""

    name: str
    mod_uid: str = ""
    provider_mod_id: str = ""
    game_domain: str = ""
    url: str = ""
    file_id: str = ""
    file_name: str = ""
    enabled: bool = True
    status: ModStatus | None = None
    source: str = "unknown"
    version: str = ""


@dataclass
class ImportResult:
    """Summary of a translated profile import."""

    profile_name: str
    source_format: str
    states: list[dict[str, Any]] = field(default_factory=list)
    matched_count: int = 0
    unmatched_mods: list[dict[str, Any]] = field(default_factory=list)
    total_items: int = 0


def _clean_mod_title(title: str) -> str:
    """Clean and normalize a mod title for fuzzy matching."""
    if not title:
        return ""
    # Lowercase
    cleaned = title.lower()
    # Strip common archive extensions
    cleaned = re.sub(r"\.(zip|7z|rar|tar(\.gz|\.bz2|\.xz)?)$", "", cleaned, flags=re.IGNORECASE)
    # Strip version patterns like v1.0, 1.2.3, -v2
    cleaned = re.sub(r"[-_ ]*v?\d+(\.\d+)+[a-z]?\b", "", cleaned, flags=re.IGNORECASE)
    # Strip special characters
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    # Collapse whitespace
    return " ".join(cleaned.split())


def match_imported_items(
    imported_items: list[ImportedModItem],
    local_mods: list[dict[str, Any]],
    game_name: str,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """Match imported mod items against locally installed mods for the given game.

    Args:
        imported_items: List of normalized mod items from external profile.
        local_mods: Current local mods returned by db.get_local_mods(game_name).
        game_name: Target game identifier.

    Returns:
        tuple of (states, matched_count, unmatched_mods):
          - states: list of dicts suitable for db.profiles.save_profile_state
          - matched_count: number of local mods matched
          - unmatched_mods: list of imported items that were not found locally
    """
    states: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    matched_count = 0
    # Index every file variant separately. A provider parent may own many packages.
    candidates = []
    for mod in local_mods:
        files = mod.get("files") or [mod]
        for file in files:
            candidates.append({**mod, **file})
    for item in imported_items:
        reference = None
        if item.provider_mod_id:
            reference = ProviderModReference(
                item.game_domain or game_name, ModSourceType(item.source), item.provider_mod_id
            )
            if reference.game_domain != game_name:
                raise ValueError("Profile item belongs to another game")
        matches = candidates
        if item.mod_uid:
            uid = normalize_mod_uid(item.mod_uid)
            matches = [m for m in matches if m.get("mod_uid") == uid]
        elif reference:
            matches = [
                m
                for m in matches
                if (
                    m.get("source") == reference.source
                    and str(m.get("provider_mod_id") or "").casefold()
                    == reference.provider_mod_id.casefold()
                )
            ]
        else:
            clean_title = _clean_mod_title(item.name)
            matches = [
                m
                for m in matches
                if (
                    item.file_name
                    and item.file_name.casefold() == str(m.get("file_name") or "").casefold()
                    or clean_title
                    and clean_title == _clean_mod_title(str(m.get("title") or m.get("name") or ""))
                )
            ]
        if item.file_name:
            matches = [m for m in matches if m.get("file_name") == item.file_name]
        if item.file_id:
            matches = [m for m in matches if str(m.get("file_id") or "") == item.file_id]
        if item.version:
            matches = [
                m
                for m in matches
                if str(m.get("local_version") or m.get("version") or "") == item.version
            ]
        # Do not pick an arbitrary package/version when the parent alone is ambiguous.
        unique = {
            (m.get("mod_uid"), m.get("file_name") or m.get("active_file_name")): m for m in matches
        }
        target = next(iter(unique.values())) if len(unique) == 1 else None
        status = (
            item.status or (ModStatus.ENABLED if item.enabled else ModStatus.DOWNLOADED)
        ).value
        if target:
            matched_count += 1
            states.append(
                {
                    "mod_uid": target["mod_uid"],
                    "file_name": target.get("file_name") or target.get("active_file_name"),
                    "status": status,
                }
            )
        else:
            entry = {
                "name": item.name,
                "mod_uid": item.mod_uid or None,
                "source": reference.source.value if reference else item.source,
                "provider_mod_id": reference.provider_mod_id if reference else None,
                "file_id": item.file_id,
                "version": item.version,
                "enabled": item.enabled,
                "url": item.url,
            }
            unmatched.append(entry)
            states.append(
                {
                    **entry,
                    "file_name": item.file_name
                    or "external:"
                    + json.dumps(
                        [
                            entry["source"],
                            entry["provider_mod_id"],
                            item.name,
                            item.file_id,
                            item.version,
                        ],
                        separators=(",", ":"),
                    ),
                    "status": status,
                }
            )
    return states, matched_count, unmatched


class DmmProfileImporter:
    """Importer for native Dunamodmanager JSON profile exports."""

    @staticmethod
    def can_import(data: dict[str, Any]) -> bool:
        """Check if data structure matches DMM profile export."""
        return isinstance(data, dict) and "states" in data and isinstance(data["states"], list)

    @staticmethod
    def parse(
        data: dict[str, Any], default_name: str = "Imported Profile"
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse DMM profile dictionary into profile name and items."""
        profile_name = str(data.get("profile_name") or default_name).strip()
        items: list[ImportedModItem] = []

        for s in data.get("states", []):
            if isinstance(s, dict):
                f_name = str(s.get("file_name", "")).strip()
                m_id = str(s.get("mod_uid", "")).strip()
                status = ModStatus(str(s.get("status", ModStatus.DOWNLOADED.value)).strip())
                is_enabled = status in (ModStatus.ENABLED, ModStatus.STAGED, ModStatus.ACTIVE_TOOL)

                if f_name or m_id:
                    items.append(
                        ImportedModItem(
                            name=f_name or f"Mod-{m_id}",
                            mod_uid=normalize_mod_uid(m_id) if m_id else "",
                            file_name=f_name,
                            enabled=is_enabled,
                            status=status,
                            source="dmm",
                        )
                    )

        return profile_name, items


class VortexProfileImporter:
    """Importer for Vortex profile JSON exports and Vortex collection JSON manifests."""

    @staticmethod
    def can_import(data: dict[str, Any]) -> bool:
        """Check if data matches Vortex profile or collection structure."""
        if not isinstance(data, dict):
            return False
        # Profile check: modState or mods mapping with enabled flags
        if "modState" in data or (
            "id" in data and "mods" in data and isinstance(data["mods"], dict)
        ):
            return True
        # Collection check: info + mods list
        if "info" in data and ("mods" in data or "collection" in data):
            return True
        return False

    @staticmethod
    def parse(
        data: dict[str, Any], default_name: str = "Vortex Profile"
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse Vortex data into profile name and items."""
        items: list[ImportedModItem] = []

        # 1. Vortex Collection format
        if "info" in data and isinstance(data["info"], dict):
            info = data["info"]
            profile_name = str(info.get("name") or default_name).strip()
            raw_mods = data.get("mods", [])

            if isinstance(raw_mods, list):
                for m in raw_mods:
                    if isinstance(m, dict):
                        m_name = str(m.get("name") or "").strip()
                        m_id = str(m.get("modId") or m.get("source", {}).get("modId") or "").strip()
                        file_id = str(
                            m.get("fileId") or m.get("source", {}).get("fileId") or ""
                        ).strip()
                        version = str(m.get("version") or "").strip()
                        optional = bool(m.get("optional", False))

                        items.append(
                            ImportedModItem(
                                name=m_name or f"Mod-{m_id}",
                                provider_mod_id=m_id,
                                file_id=file_id,
                                enabled=not optional,
                                source=ModSourceType.NEXUS.value,
                                version=version,
                            )
                        )
            return profile_name, items

        # 2. Vortex Profile format (modState or mods dict)
        profile_name = str(data.get("name") or data.get("id") or default_name).strip()
        mod_state = data.get("modState") or data.get("mods", {})

        if isinstance(mod_state, dict):
            for key, val in mod_state.items():
                is_enabled = True
                if isinstance(val, dict):
                    is_enabled = bool(val.get("enabled", True))
                elif isinstance(val, bool):
                    is_enabled = val

                # Key can be mod_id or mod name
                provider_mod_id = key if key.isdigit() else ""
                items.append(
                    ImportedModItem(
                        name=key,
                        provider_mod_id=provider_mod_id,
                        enabled=is_enabled,
                        source=ModSourceType.NEXUS.value,
                    )
                )

        return profile_name, items


class Mo2ProfileImporter:
    """Importer for Mod Organizer 2 modlist.txt and profile archives."""

    @staticmethod
    def parse_modlist_text(
        text: str, default_name: str = "MO2 Profile"
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse MO2 modlist.txt text lines into imported items.

        Format:
        +Enabled Mod
        -Disabled Mod
        *Separator (ignored)
        # Comment (ignored)
        """
        _check_input_size(len(text.encode("utf-8")))
        items: list[ImportedModItem] = []
        lines = text.splitlines()
        _check_items(len(lines))

        for line in lines:
            line_str = line.strip()
            if not line_str or line_str.startswith("#") or line_str.startswith("*"):
                continue

            prefix = line_str[0]
            name = line_str[1:].strip()
            if not name:
                continue

            if prefix == "+":
                items.append(
                    ImportedModItem(
                        name=name,
                        enabled=True,
                        source=ModSourceType.NEXUS.value,
                    )
                )
            elif prefix == "-":
                items.append(
                    ImportedModItem(
                        name=name,
                        enabled=False,
                        source=ModSourceType.NEXUS.value,
                    )
                )

        # MO2 lists modlist.txt in reverse priority order; reversing gives installation order
        items.reverse()
        return default_name, items

    @classmethod
    def parse_zip(
        cls, zip_data_or_path: str | Path | bytes | BytesIO, default_name: str = "MO2 Archive"
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse an MO2 profile ZIP archive safely in memory without extracting to disk."""
        target_name = default_name
        if isinstance(zip_data_or_path, (str, Path)):
            p = Path(zip_data_or_path)
            target_name = p.stem

        if isinstance(zip_data_or_path, (str, Path)):
            with open(zip_data_or_path, "rb") as stream:
                raw = stream.read(MAX_PROFILE_INPUT + 1)
        elif isinstance(zip_data_or_path, bytes):
            raw = zip_data_or_path
        else:
            raw = zip_data_or_path.getbuffer()
        _check_input_size(len(raw))
        target_file = BytesIO(raw)
        with zipfile.ZipFile(target_file, "r") as zf:
            members = zf.infolist()
            if len(members) > MAX_PROFILE_MEMBERS:
                raise ValueError("Profile archive contains too many members")
            selected = [
                m for m in members if Path(m.filename).name.lower() in ("modlist.txt", "meta.ini")
            ]
            if sum(m.file_size for m in selected) > MAX_PROFILE_EXPANDED:
                raise ValueError("Profile archive is too large when decompressed")
            expanded = 0

            def read_member(member: zipfile.ZipInfo) -> str:
                nonlocal expanded
                with zf.open(member) as stream:
                    data = stream.read(MAX_PROFILE_EXPANDED - expanded + 1)
                expanded += len(data)
                if expanded > MAX_PROFILE_EXPANDED:
                    raise ValueError("Profile archive is too large when decompressed")
                return data.decode("utf-8", errors="replace")

            # Locate modlist.txt
            modlist_filename = next(
                (
                    member
                    for member in selected
                    if Path(member.filename).name.lower() == "modlist.txt"
                ),
                None,
            )

            if not modlist_filename:
                raise ValueError("ZIP archive does not contain a valid MO2 'modlist.txt'")

            modlist_raw = read_member(modlist_filename)
            _, items = cls.parse_modlist_text(modlist_raw, default_name=target_name)

            # Build metadata map from any meta.ini files found in the archive
            meta_map: dict[str, dict[str, str]] = {}
            for member in selected:
                if Path(member.filename).name.lower() == "meta.ini":
                    parent_folder = Path(member.filename).parent.name
                    raw_ini = read_member(member)
                    try:
                        parser = configparser.ConfigParser()
                        parser.read_string(raw_ini)
                        provider_mod_id = parser.get("General", "modid", fallback="").strip()
                        version = parser.get("General", "version", fallback="").strip()
                        if parent_folder and (provider_mod_id or version):
                            meta_map[parent_folder.lower()] = {
                                "modid": provider_mod_id,
                                "version": version,
                            }
                    except Exception as e:
                        logger.debug("Could not parse meta.ini in %s: %s", member.filename, e)

            # Enrich items with meta.ini data if available
            for item in items:
                info = meta_map.get(item.name.lower())
                if info:
                    if info.get("modid") and info["modid"] != "0":
                        item.provider_mod_id = info["modid"]
                    if info.get("version"):
                        item.version = info["version"]

            return target_name, items


class UrlListProfileImporter:
    """Importer for URL lists and freeform text containing Nexus/NXM mod links."""

    @staticmethod
    def parse_text(
        text: str, default_name: str = "Imported Links", filter_game: str | None = None
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse text for mod links and convert into imported mod items."""
        _check_input_size(len(text.encode("utf-8")))
        parsed_links = parse_mod_links(text, filter_game=filter_game, max_matches=MAX_PROFILE_ITEMS)
        items: list[ImportedModItem] = []

        for link in parsed_links:
            name = link.title_hint or f"{link.source.value}: {link.provider_mod_id}"
            items.append(
                ImportedModItem(
                    name=name,
                    provider_mod_id=link.provider_mod_id,
                    file_id=link.file_id or "",
                    enabled=True,
                    source=link.source.value,
                    game_domain=link.game_domain,
                    url=link.original_url,
                    version=link.version or "",
                )
            )

        return default_name, items


class ProfileTranslationEngine:
    """Unified engine to auto-detect and translate diverse mod profile formats."""

    @classmethod
    def detect_and_parse(
        cls,
        source: str | Path | bytes,
        game_name: str,
        local_mods: list[dict[str, Any]],
        profile_name: str | None = None,
    ) -> ImportResult:
        """Auto-detect format of source (file path, raw JSON, text, or archive) and translate.

        Args:
            source: Path to file, raw JSON/text string, or archive bytes.
            game_name: Active game identifier.
            local_mods: List of current local mods for matching.
            profile_name: Optional override name for the profile.

        Returns:
            ImportResult containing profile name, matched states, and statistics.
        """
        # Case 1: Existing file path or Path object
        if isinstance(source, str):
            _check_input_size(len(source))
            _check_input_size(len(source.encode("utf-8")))
        elif isinstance(source, bytes):
            _check_input_size(len(source))
        if (
            isinstance(source, (str, Path))
            and not (isinstance(source, str) and source.lstrip().startswith(("{", "[")))
            and not (isinstance(source, str) and ("\n" in source or len(source) > 255))
            and Path(source).is_file()
        ):
            path = Path(source)
            suffix = path.suffix.lower()
            default_name = profile_name or path.stem

            if suffix == ".zip":
                p_name, items = Mo2ProfileImporter.parse_zip(path, default_name=default_name)
                states, matched, unmatched = match_imported_items(items, local_mods, game_name)
                return ImportResult(
                    profile_name=profile_name or p_name,
                    source_format="mo2_archive",
                    states=states,
                    matched_count=matched,
                    unmatched_mods=unmatched,
                    total_items=len(items),
                )

            # Invalid native data must fail instead of becoming an empty profile.
            if suffix == ".json":
                with open(path, "rb") as f:
                    raw = f.read(MAX_PROFILE_INPUT + 1)
                _check_input_size(len(raw))
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("JSON profile must be an object")
                return cls._parse_json_dict(data, default_name, game_name, local_mods, profile_name)

            # Check Text (.txt or other text files)
            try:
                with open(path, "rb") as f:
                    raw = f.read(MAX_PROFILE_INPUT + 1)
                _check_input_size(len(raw))
                text_content = raw.decode("utf-8", errors="replace")
                if text_content.lstrip().startswith(("{", "[")):
                    data = json.loads(text_content)
                    if not isinstance(data, dict):
                        raise ValueError("JSON profile must be an object")
                    return cls._parse_json_dict(
                        data, default_name, game_name, local_mods, profile_name
                    )
                return cls.parse_text(
                    text_content, game_name, local_mods, profile_name=default_name
                )
            except Exception as e:
                raise ValueError(f"Could not read profile file {path}: {e}") from e

        # Case 2: In-memory string content
        if isinstance(source, str):
            text = source.strip()

            if text.startswith(("{", "[")):
                data = json.loads(text)
                if not isinstance(data, dict):
                    raise ValueError("JSON profile must be an object")
                return cls._parse_json_dict(
                    data, profile_name or "Imported Profile", game_name, local_mods, profile_name
                )

            # Otherwise, parse as text / URL list
            return cls.parse_text(
                text, game_name, local_mods, profile_name=profile_name or "Imported Profile"
            )

        # Case 3: In-memory bytes (archive)
        if isinstance(source, bytes):
            bio = BytesIO(source)
            p_name, items = Mo2ProfileImporter.parse_zip(
                bio, default_name=profile_name or "Imported Archive"
            )
            states, matched, unmatched = match_imported_items(items, local_mods, game_name)
            return ImportResult(
                profile_name=profile_name or p_name,
                source_format="mo2_archive",
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(items),
            )

        raise ValueError("Unsupported source format for profile translation")

    @classmethod
    def _parse_json_dict(
        cls,
        data: Any,
        default_name: str,
        game_name: str,
        local_mods: list[dict[str, Any]],
        profile_name: str | None = None,
    ) -> ImportResult:
        """Helper to parse a JSON dictionary into ImportResult."""
        if not isinstance(data, dict):
            raise ValueError("JSON profile must be an object")
        for key in ("states", "modState", "mods"):
            value = data.get(key)
            if isinstance(value, (list, dict)):
                _check_items(len(value))
        if DmmProfileImporter.can_import(data):
            p_name, items = DmmProfileImporter.parse(data, default_name=default_name)
            states, matched, unmatched = match_imported_items(items, local_mods, game_name)
            return ImportResult(
                profile_name=profile_name or p_name,
                source_format="dmm",
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(items),
            )

        if VortexProfileImporter.can_import(data):
            p_name, items = VortexProfileImporter.parse(data, default_name=default_name)
            fmt = "vortex_collection" if "info" in data else "vortex_profile"
            states, matched, unmatched = match_imported_items(items, local_mods, game_name)
            return ImportResult(
                profile_name=profile_name or p_name,
                source_format=fmt,
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(items),
            )

        raise ValueError("Unrecognized JSON profile schema (not DMM or Vortex)")

    @classmethod
    def parse_text(
        cls,
        text: str,
        game_name: str,
        local_mods: list[dict[str, Any]],
        profile_name: str | None = None,
    ) -> ImportResult:
        """Parse text which can be an MO2 modlist or a list of URLs/freeform text."""
        _check_input_size(len(text.encode("utf-8")))
        lines = [line.strip() for line in text.splitlines() if line.strip()]

        # Heuristic for MO2 modlist:
        # lines starting with + or - with few or no http links
        mo2_lines = [
            item_line
            for item_line in lines
            if item_line.startswith("+") or item_line.startswith("-") or item_line.startswith("*")
        ]
        has_http = any(
            "http://" in item_line or "https://" in item_line or "nxm://" in item_line
            for item_line in lines
        )

        if mo2_lines and len(mo2_lines) >= len(lines) * 0.5 and not has_http:
            p_name, items = Mo2ProfileImporter.parse_modlist_text(
                text, default_name=profile_name or "MO2 Profile"
            )
            states, matched, unmatched = match_imported_items(items, local_mods, game_name)
            return ImportResult(
                profile_name=profile_name or p_name,
                source_format="mo2_modlist",
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(items),
            )

        # URL list / freeform text parsing
        p_name, items = UrlListProfileImporter.parse_text(
            text, default_name=profile_name or "Imported Links", filter_game=game_name
        )
        states, matched, unmatched = match_imported_items(items, local_mods, game_name)
        return ImportResult(
            profile_name=profile_name or p_name,
            source_format="url_list",
            states=states,
            matched_count=matched,
            unmatched_mods=unmatched,
            total_items=len(items),
        )
