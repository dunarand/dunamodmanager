import json
import logging
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.timing import timed

logger = logging.getLogger(__name__)


def normalize_steam_app_id(raw: Any) -> str | None:
    """Coerce valid Steam App IDs (str or non-bool int) to a trimmed string, else None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    return None


def match_glob_pattern(path_str: str, pattern: str) -> bool:
    """Matches a relative POSIX path against a glob pattern.

    Supports:
      - '**' matching zero or more directory levels.
      - '*' matching characters within a single component (not crossing '/').
      - '?' matching any single character except '/'.
    """
    if pattern in ("**", "*"):
        return True
    return bool(_compile_glob_pattern(pattern).match(path_str))


@lru_cache(maxsize=2048)
def _compile_glob_pattern(pattern: str) -> re.Pattern[str]:
    parts: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i : i + 2] == "**":
            parts.append(".*")
            i += 2
            if i < n and pattern[i] == "/":
                parts.append("/?")
                i += 1
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.compile(f"^{''.join(parts)}$", re.IGNORECASE)


@dataclass
class DeployOrderConfig:
    """Game plugin deploy order and asset priority configuration."""

    enabled: bool = False
    strategy: str = "prefix_rename"  # "prefix_rename", "plugins_txt", "none"
    rule: str = "last_wins"  # "last_wins", "first_wins"
    target_patterns: list[str] = field(default_factory=list)
    prefix_format: str = "{index:04d}_"  # e.g., 0010_filename.ext
    tail_prefix_format: str = "~{index:04d}_"  # e.g., ~0010_filename.ext
    step_size: int = 1  # Index spacing between mods
    output_file: str | None = None  # Target text or manifest file path (portable token)
    proton_output_file: str | None = None
    native_output_file: str | None = None
    backup_retention: int = 5  # Number of historical manifest backups preserved
    entry_mapping: dict[str, Any] = field(default_factory=dict)
    sequence_format: str = "patch_{index:03d}.pak"  # Sequential index filename template
    auto_detect_base_index: bool = True  # Scans target directory to detect highest vanilla index
    default_start_index: int = 0  # Fallback start index if no vanilla files found
    companion_extensions: list[str] = field(
        default_factory=lambda: [".utoc", ".ucas", ".sig"]
    )  # Co-dependent companion extensions (e.g. UE IoStore triplets)
    plugins_txt_path: str | None = None  # %LOCALAPPDATA%/<Game>/plugins.txt
    loadorder_txt_path: str | None = None  # %LOCALAPPDATA%/<Game>/loadorder.txt
    ccc_file_path: str | None = None  # Optional Creation Club list (e.g. Skyrim.ccc)
    data_subdir: str = "Data"  # Subdirectory containing plugins
    prefix_active_asterisk: bool = True  # True: '*Mod.esp'; False: 'Mod.esp'
    sync_file_timestamps: bool = False  # Legacy engine mtime-based load order
    light_plugins_supported: bool = True  # True if engine supports ESL/ESPFE
    medium_plugins_supported: bool = False
    bethesda_header_format: str = "classic"
    full_plugin_limit: int = 254  # Maximum full (.esm / .esp) plugins
    light_plugin_limit: int = 4096  # Maximum light (.esl / ESPFE) plugins
    medium_plugin_limit: int = 256
    hardcoded_masters: list[str] = field(default_factory=list)
    optional_masters: list[str] = field(default_factory=list)
    conflicting_order_files: list[str] = field(default_factory=list)

    def is_orderable_path(self, rel_path: Path | str) -> bool:
        """Check if a relative path matches deploy order target patterns or companions."""
        if not self.enabled:
            return False
        rel_path_obj = rel_path if isinstance(rel_path, Path) else Path(rel_path)
        rel_str = rel_path_obj.as_posix()
        if any(match_glob_pattern(rel_str, pat) for pat in self.target_patterns):
            return True
        if not self.target_patterns:
            if self.is_bethesda_strategy:
                return rel_path_obj.suffix.lower() in (".esm", ".esp", ".esl")
            if self.is_manifest_strategy:
                return True
        # Check companion extensions (e.g. .utoc, .ucas, .sig) accompanying an orderable pattern
        suffix = rel_path_obj.suffix.lower()
        if suffix in {ext.lower() for ext in self.companion_extensions}:
            for pat in self.target_patterns:
                pat_suffix = Path(pat).suffix.lower()
                candidate_str = (
                    rel_path_obj.with_suffix(pat_suffix).as_posix()
                    if pat_suffix
                    else rel_path_obj.with_suffix(".pak").as_posix()
                )
                if match_glob_pattern(candidate_str, pat):
                    return True
        return False

    matches_target = is_orderable_path

    @property
    def uses_prefix_rename(self) -> bool:
        """Whether deployed files receive load-order filename prefixes."""
        return self.enabled and self.strategy == "prefix_rename"

    @property
    def is_sequential_strategy(self) -> bool:
        """Whether load order uses contiguous sequential indexing."""
        return self.enabled and self.strategy == "sequential_index"

    @property
    def renames_deployed_files(self) -> bool:
        """Whether deployed files receive filename mutations (prefix or index) on disk."""
        return self.enabled and self.strategy in ("prefix_rename", "sequential_index")

    @property
    def is_manifest_strategy(self) -> bool:
        """Whether load order is synchronized to an external text or manifest file."""
        return self.enabled and self.strategy in ("text_lines", "xml_manifest", "lsx_manifest")

    @property
    def is_bethesda_strategy(self) -> bool:
        """Whether load order uses the Bethesda plugins.txt strategy."""
        return self.enabled and self.strategy == "plugins_txt"

    def format_prefix(self, index: int) -> str:
        """Format index according to prefix_format string."""
        try:
            return self.prefix_format.format(index=index)
        except Exception as e:
            logger.debug(
                "Failed formatting prefix with '%s' for index %d: %s",
                self.prefix_format,
                index,
                e,
            )
            return f"{index:04d}_"

    def format_tier_prefix(self, tier: str | None, index: int) -> str:
        """Format index according to tier-specific prefix format string."""
        if not self.uses_prefix_rename:
            return ""
        tier_upper = (tier or "").upper()
        if tier_upper in ("UNORDERED", "BODY", "BODY_UNORDERED"):
            return ""
        if tier_upper == "TAIL":
            try:
                return self.tail_prefix_format.format(index=index)
            except Exception as e:
                logger.debug(
                    "Failed formatting tail prefix with '%s' for index %d: %s",
                    self.tail_prefix_format,
                    index,
                    e,
                )
                return f"~{index:04d}_"
        if tier_upper == "HEAD":
            return self.format_prefix(index)
        # Infer from index tier boundaries if tier is unspecified
        if index >= 9000:
            try:
                return self.tail_prefix_format.format(index=index)
            except Exception as e:
                logger.debug(
                    "Failed formatting tail prefix with '%s' for index %d: %s",
                    self.tail_prefix_format,
                    index,
                    e,
                )
                return f"~{index:04d}_"
        return self.format_prefix(index)

    def format_sequential_stem(self, index: int) -> str:
        """Format index into base stem according to sequence_format."""
        fmt_path = Path(self.sequence_format)
        stem_fmt = fmt_path.stem
        try:
            return stem_fmt.format(index=index)
        except Exception as e:
            logger.debug(
                "Failed formatting sequential stem with '%s' for index %d: %s",
                stem_fmt,
                index,
                e,
            )
            return f"patch_{index:03d}"

    def format_sequential_name(self, index: int, extension: str | None = None) -> str:
        """Format index according to sequence_format, optionally preserving companion extension."""
        stem = self.format_sequential_stem(index)
        if extension is not None:
            ext = extension if extension.startswith(".") or not extension else f".{extension}"
            return f"{stem}{ext}"
        try:
            return self.sequence_format.format(index=index)
        except Exception as e:
            logger.debug(
                "Failed formatting sequential name with '%s' for index %d: %s",
                self.sequence_format,
                index,
                e,
            )
            return f"patch_{index:03d}.pak"

    def get_sequence_regex(self) -> re.Pattern[str]:
        """Compile regex pattern for matching files formatted with sequence_format."""
        pat = re.sub(r"\{index[^}]*\}", r"(?P<index>\\d+)", self.sequence_format)
        parts = pat.split(r"(?P<index>\d+)")
        escaped_parts = [re.escape(p) for p in parts]
        idx_group = r"(?P<index>\d+)"
        regex_str = f"^{idx_group.join(escaped_parts)}$"
        return re.compile(regex_str, re.IGNORECASE)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "strategy": self.strategy,
            "rule": self.rule,
            "target_patterns": list(self.target_patterns),
            "prefix_format": self.prefix_format,
            "tail_prefix_format": self.tail_prefix_format,
            "step_size": self.step_size,
            "output_file": self.output_file,
            "proton_output_file": self.proton_output_file,
            "native_output_file": self.native_output_file,
            "backup_retention": self.backup_retention,
            "entry_mapping": dict(self.entry_mapping),
            "sequence_format": self.sequence_format,
            "auto_detect_base_index": self.auto_detect_base_index,
            "default_start_index": self.default_start_index,
            "companion_extensions": list(self.companion_extensions),
            "plugins_txt_path": self.plugins_txt_path,
            "loadorder_txt_path": self.loadorder_txt_path,
            "ccc_file_path": self.ccc_file_path,
            "data_subdir": self.data_subdir,
            "prefix_active_asterisk": self.prefix_active_asterisk,
            "sync_file_timestamps": self.sync_file_timestamps,
            "light_plugins_supported": self.light_plugins_supported,
            "medium_plugins_supported": self.medium_plugins_supported,
            "bethesda_header_format": self.bethesda_header_format,
            "full_plugin_limit": self.full_plugin_limit,
            "light_plugin_limit": self.light_plugin_limit,
            "medium_plugin_limit": self.medium_plugin_limit,
            "hardcoded_masters": list(self.hardcoded_masters),
            "optional_masters": list(self.optional_masters),
            "conflicting_order_files": list(self.conflicting_order_files),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "DeployOrderConfig":
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=bool(data.get("enabled", False)),
            strategy=str(data.get("strategy", "prefix_rename")),
            rule=str(data.get("rule", "last_wins")),
            target_patterns=list(data.get("target_patterns", [])),
            prefix_format=str(data.get("prefix_format", "{index:04d}_")),
            tail_prefix_format=str(data.get("tail_prefix_format", "~{index:04d}_")),
            step_size=int(data.get("step_size", 1)),
            output_file=str(data["output_file"]) if data.get("output_file") else None,
            proton_output_file=data.get("proton_output_file"),
            native_output_file=data.get("native_output_file"),
            backup_retention=int(data.get("backup_retention", 5)),
            entry_mapping=dict(data.get("entry_mapping", {})),
            sequence_format=str(data.get("sequence_format", "patch_{index:03d}.pak")),
            auto_detect_base_index=bool(data.get("auto_detect_base_index", True)),
            default_start_index=int(data.get("default_start_index", 0)),
            companion_extensions=list(data.get("companion_extensions", [".utoc", ".ucas", ".sig"])),
            plugins_txt_path=str(data["plugins_txt_path"])
            if data.get("plugins_txt_path")
            else None,
            loadorder_txt_path=str(data["loadorder_txt_path"])
            if data.get("loadorder_txt_path")
            else None,
            ccc_file_path=str(data["ccc_file_path"]) if data.get("ccc_file_path") else None,
            data_subdir=str(data.get("data_subdir", "Data")),
            prefix_active_asterisk=bool(data.get("prefix_active_asterisk", True)),
            sync_file_timestamps=bool(data.get("sync_file_timestamps", False)),
            light_plugins_supported=bool(data.get("light_plugins_supported", True)),
            medium_plugins_supported=bool(data.get("medium_plugins_supported", False)),
            bethesda_header_format=str(data.get("bethesda_header_format", "classic")),
            full_plugin_limit=int(data.get("full_plugin_limit", 254)),
            light_plugin_limit=int(data.get("light_plugin_limit", 4096)),
            medium_plugin_limit=int(data.get("medium_plugin_limit", 256)),
            hardcoded_masters=list(data.get("hardcoded_masters", [])),
            optional_masters=list(data.get("optional_masters", [])),
            conflicting_order_files=list(data.get("conflicting_order_files", [])),
        )


@dataclass
class TargetRootConfig:
    """Configuration for a named deployment target directory."""

    id: str
    label: str
    path: str | None = None  # None -> game deployment_root, or portable path token
    default: bool = False
    proton_path: str | None = None
    native_target: str | None = None
    native_path: str | None = None
    proton_target: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "path": self.path,
            "default": self.default,
            "proton_path": self.proton_path,
            "native_target": self.native_target,
            "native_path": self.native_path,
            "proton_target": self.proton_target,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "TargetRootConfig":
        if not isinstance(data, dict):
            return cls(id="game_root", label="Game Directory", default=True)
        return cls(
            id=str(data.get("id", "game_root")),
            label=str(data.get("label", "Game Directory")),
            path=str(data["path"]) if data.get("path") else None,
            default=bool(data.get("default", False)),
            proton_path=data.get("proton_path"),
            native_target=data.get("native_target"),
            native_path=data.get("native_path"),
            proton_target=data.get("proton_target"),
        )


@dataclass
class DeploymentRule:
    """Rule specifying deployment strategy for a glob pattern."""

    pattern: str
    strategy: str  # "symlink", "copy", "hardlink", "ignore"
    fallback: str | None = None  # "copy", "symlink" if hardlink cannot be used
    target_root: str = "game_root"


@dataclass
class ProxyOverrideRule:
    """Declarative rule for a proxy DLL loader requiring a Proton DLL override."""

    id: str
    name: str
    target_dll: str
    override_type: str = "native,builtin"
    probe_patterns: list[str] = field(default_factory=list)
    description: str = ""
    url: str = ""
    nexus_mod_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "target_dll": self.target_dll,
            "override_type": self.override_type,
            "probe_patterns": list(self.probe_patterns),
        }
        if self.description:
            data["description"] = self.description
        if self.url:
            data["url"] = self.url
        if self.nexus_mod_ids:
            data["mod_ids"] = list(self.nexus_mod_ids)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProxyOverrideRule":
        return cls(
            id=str(data.get("id", "")).strip(),
            name=str(data.get("name", "")).strip(),
            target_dll=str(data.get("target_dll", "")).strip().lower().removesuffix(".dll"),
            override_type=str(data.get("override_type", "native,builtin")).strip(),
            probe_patterns=[str(p) for p in data.get("probe_patterns", []) if str(p).strip()],
            description=str(data.get("description", "")).strip(),
            url=str(data.get("url", "")).strip(),
            nexus_mod_ids=[str(m).strip() for m in data.get("mod_ids", []) if str(m).strip()],
        )


@dataclass
class FrameworkOnboardingConfig:
    """Declarative onboarding card configuration referencing a ProxyOverrideRule."""

    enabled: bool = False
    rule_id: str = ""
    title: str = ""
    description: str = ""
    docs_url: str = ""
    framework_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "enabled": self.enabled,
            "rule_id": self.rule_id,
            "title": self.title,
            "description": self.description,
            "docs_url": self.docs_url,
        }
        if self.framework_name:
            data["framework_name"] = self.framework_name
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "FrameworkOnboardingConfig":
        if not isinstance(data, dict):
            return cls()
        rule_id = str(data.get("rule_id") or data.get("framework_id") or "").strip()
        return cls(
            enabled=bool(data.get("enabled", False)),
            rule_id=rule_id,
            title=str(data.get("title", "")).strip(),
            description=str(data.get("description", "")).strip(),
            docs_url=str(data.get("docs_url", "")).strip(),
            framework_name=str(data.get("framework_name", "")).strip(),
        )


@dataclass
class ArchiveTransformCondition:
    """Trigger and guard condition for an archive ingestion transform."""

    has_any: list[str] = field(default_factory=list)
    missing_all: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.has_any:
            data["has_any"] = list(self.has_any)
        if self.missing_all:
            data["missing_all"] = list(self.missing_all)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ArchiveTransformCondition":
        if not data or not isinstance(data, dict):
            return cls()
        raw_has_any = data.get("has_any")
        raw_missing_all = data.get("missing_all")
        return cls(
            has_any=[str(p).strip() for p in raw_has_any if p is not None and str(p).strip()]
            if isinstance(raw_has_any, list)
            else [],
            missing_all=[
                str(p).strip() for p in raw_missing_all if p is not None and str(p).strip()
            ]
            if isinstance(raw_missing_all, list)
            else [],
        )


@dataclass
class ArchiveTransformMapping:
    """Routing mapping for archive restructuring."""

    match: str
    to: str
    exclude: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "match": self.match,
            "to": self.to,
        }
        if self.exclude:
            data["exclude"] = list(self.exclude)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ArchiveTransformMapping":
        raw_match = data.get("match")
        raw_to = data.get("to")
        raw_exclude = data.get("exclude")
        return cls(
            match="" if raw_match is None else str(raw_match).strip(),
            to="" if raw_to is None else str(raw_to).strip(),
            exclude=[str(e).strip() for e in raw_exclude if e is not None and str(e).strip()]
            if isinstance(raw_exclude, list)
            else [],
        )


@dataclass
class ArchiveTransformRule:
    """Declarative rule to transform and restructure ingested mod archives."""

    id: str
    name: str
    description: str = ""
    unwrap_single_folder: bool = True
    enabled: bool = True
    when: ArchiveTransformCondition = field(default_factory=ArchiveTransformCondition)
    route: list[ArchiveTransformMapping] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "unwrap_single_folder": self.unwrap_single_folder,
            "when": self.when.to_dict(),
            "route": [r.to_dict() for r in self.route],
        }
        if not self.enabled:
            data["enabled"] = False
        if self.description:
            data["description"] = self.description
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ArchiveTransformRule":
        raw_route = data.get("route")
        routes = (
            [ArchiveTransformMapping.from_dict(r) for r in raw_route if isinstance(r, dict)]
            if isinstance(raw_route, list)
            else []
        )
        raw_enabled = data.get("enabled", True)
        enabled = raw_enabled if isinstance(raw_enabled, bool) else bool(raw_enabled)
        raw_id = data.get("id")
        raw_name = data.get("name")
        raw_desc = data.get("description")
        return cls(
            id="" if raw_id is None else str(raw_id).strip(),
            name="" if raw_name is None else str(raw_name).strip(),
            description="" if raw_desc is None else str(raw_desc).strip(),
            unwrap_single_folder=bool(data.get("unwrap_single_folder", True)),
            enabled=enabled,
            when=ArchiveTransformCondition.from_dict(data.get("when")),
            route=routes,
        )


def validate_manifest_rel_path(rel_path: str, field_name: str = "rel_path") -> str:
    """Validate that a deployment manifest path is a safe, canonical relative POSIX path."""
    if not isinstance(rel_path, str) or not rel_path or not rel_path.strip():
        raise ValueError(f"Deployment manifest {field_name} must be a non-empty relative path")
    if "\x00" in rel_path or "\\" in rel_path:
        raise ValueError(
            f"Deployment manifest {field_name} '{rel_path}' contains forbidden path characters"
        )
    if rel_path.startswith("/") or rel_path.endswith("/") or "//" in rel_path:
        raise ValueError(
            f"Deployment manifest {field_name} '{rel_path}' must be a normalized relative path"
        )
    if (
        len(rel_path) >= 2
        and rel_path[1] == ":"
        and rel_path[0].isascii()
        and rel_path[0].isalpha()
    ):
        raise ValueError(f"Deployment manifest {field_name} '{rel_path}' must not be absolute")
    for seg in rel_path.split("/"):
        if seg in ("", ".", ".."):
            raise ValueError(
                f"Deployment manifest {field_name} '{rel_path}' contains path traversal segments"
            )
    return rel_path


@dataclass(slots=True)
class DeploymentRecord:
    """Record of a single deployed file."""

    rel_path: str
    strategy: str
    source_rel_path: str | None = None
    sha256: str | None = None
    overridden_by: str | None = None
    target_root: str = "game_root"
    physical_root: str | None = None
    deployment_id: str | None = None
    dest_dev: int | None = None
    dest_ino: int | None = None
    dest_size: int | None = None
    dest_mtime_ns: int | None = None

    @property
    def dest_rel_path(self) -> str:
        return self.rel_path

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "rel_path": self.rel_path,
            "strategy": self.strategy,
            "source_rel_path": self.source_rel_path,
            "sha256": self.sha256,
            "overridden_by": self.overridden_by,
            "target_root": self.target_root,
        }
        if self.physical_root is not None:
            data["physical_root"] = self.physical_root
        if self.deployment_id is not None:
            data["deployment_id"] = self.deployment_id
        if self.dest_dev is not None:
            data["dest_dev"] = self.dest_dev
        if self.dest_ino is not None:
            data["dest_ino"] = self.dest_ino
        if self.dest_size is not None:
            data["dest_size"] = self.dest_size
        if self.dest_mtime_ns is not None:
            data["dest_mtime_ns"] = self.dest_mtime_ns
        return data


class DeploymentManifestError(ValueError):
    """Raised when an existing deployment manifest is unreadable or invalid."""


@dataclass
class DeploymentManifest:
    """Manifest of all files deployed for a specific staged mod."""

    mod_uid: str
    file_name: str
    deployed_files: list[DeploymentRecord] = field(default_factory=list)
    deployment_root: str | None = None

    def __post_init__(self) -> None:
        from dunamodmanager.core.models.mod_identity import normalize_mod_uid

        self.mod_uid = normalize_mod_uid(self.mod_uid)

    def matches_deployment_root(self, current_root: Path | str) -> bool:
        """Return True when the recorded root matches current_root, or if none was recorded."""
        if not self.deployment_root:
            return True
        return Path(self.deployment_root).resolve() == Path(current_root).resolve()

    def deployment_root_mismatch(self, current_root: Path | str) -> tuple[Path, Path] | None:
        """Return (recorded_root, current_root) when they resolve to different directories."""
        if not self.deployment_root:
            return None
        recorded = Path(self.deployment_root).resolve()
        current = Path(current_root).resolve()
        return None if recorded == current else (recorded, current)

    def _to_payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "mod_uid": self.mod_uid,
            "file_name": self.file_name,
            "deployed_files": [r.to_dict() for r in self.deployed_files],
        }
        if self.deployment_root is not None:
            data["deployment_root"] = self.deployment_root
        return data

    def to_json(self) -> str:
        return json.dumps(self._to_payload(), separators=(",", ":"))

    @classmethod
    def from_json(cls, content: str) -> "DeploymentManifest":
        data = json.loads(content)
        if not isinstance(data, dict):
            raise ValueError("Deployment manifest JSON payload must be an object")
        raw_deployed = data.get("deployed_files", [])
        if not isinstance(raw_deployed, list):
            raise ValueError("Deployment manifest 'deployed_files' must be a list")
        records = []
        for r in raw_deployed:
            if not isinstance(r, dict) or "rel_path" not in r or "strategy" not in r:
                raise ValueError("Deployment manifest record is missing required fields")
            rel_p = validate_manifest_rel_path(str(r["rel_path"]), "rel_path")
            raw_src_rel = r.get("source_rel_path")
            if raw_src_rel is None:
                src_rel_p = rel_p
            else:
                src_rel_str = str(raw_src_rel)
                src_rel_p = (
                    rel_p
                    if src_rel_str == rel_p
                    else validate_manifest_rel_path(src_rel_str, "source_rel_path")
                )
            raw_phys = r.get("physical_root")
            phys_root = raw_phys.strip() if isinstance(raw_phys, str) and raw_phys.strip() else None
            raw_dep_id = r.get("deployment_id")
            dep_id = (
                raw_dep_id.strip() if isinstance(raw_dep_id, str) and raw_dep_id.strip() else None
            )

            def _optional_int(field_name: str) -> int | None:
                val = r.get(field_name)
                if val is None:
                    return None
                if isinstance(val, bool) or not isinstance(val, int):
                    raise ValueError(
                        f"Deployment manifest record field '{field_name}' must be an integer"
                    )
                return val

            records.append(
                DeploymentRecord(
                    rel_path=rel_p,
                    strategy=str(r["strategy"]),
                    source_rel_path=src_rel_p,
                    sha256=r.get("sha256"),
                    overridden_by=r.get("overridden_by"),
                    target_root=str(r.get("target_root") or "game_root"),
                    physical_root=phys_root,
                    deployment_id=dep_id,
                    dest_dev=_optional_int("dest_dev"),
                    dest_ino=_optional_int("dest_ino"),
                    dest_size=_optional_int("dest_size"),
                    dest_mtime_ns=_optional_int("dest_mtime_ns"),
                )
            )
        raw_dep_root = data.get("deployment_root")
        dep_root = (
            raw_dep_root.strip() if isinstance(raw_dep_root, str) and raw_dep_root.strip() else None
        )
        return cls(
            mod_uid=str(data.get("mod_uid", "")),
            file_name=str(data.get("file_name", "")),
            deployed_files=records,
            deployment_root=dep_root,
        )

    @timed("fs")
    def save(self, path: Path, *, fsync: bool = True) -> None:
        atomic_write_json(path, self._to_payload(), indent=None, fsync=fsync)

    @classmethod
    @timed("fs")
    def load(cls, path: Path) -> "DeploymentManifest | None":
        try:
            if path.is_symlink():
                raise ValueError(f"Deployment manifest '{path}' must not be a symlink")
            return cls.from_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            logger.debug("Deployment manifest does not exist at '%s'", path)
            return None
        except json.JSONDecodeError as e:
            logger.warning("Failed to parse deployment manifest JSON from %s: %s", path, e)
            return None
        except ValueError:
            raise
        except Exception as e:
            logger.warning("Failed to load deployment manifest from %s: %s", path, e)
            return None

    @classmethod
    @timed("fs")
    def load_strict(cls, path: Path) -> "DeploymentManifest | None":
        """Load a manifest, returning None only when the file does not exist.

        Raises DeploymentManifestError when the manifest is unreadable, a symlink,
        not a regular file, or contains invalid JSON/schema data.
        """
        import stat

        try:
            st = path.lstat()
        except FileNotFoundError:
            logger.debug("Deployment manifest does not exist at '%s'", path)
            return None
        except OSError as err:
            raise DeploymentManifestError(
                f"Deployment manifest '{path}' is unreadable: {err}"
            ) from err
        if stat.S_ISLNK(st.st_mode):
            raise DeploymentManifestError(f"Deployment manifest '{path}' must not be a symlink")
        if not stat.S_ISREG(st.st_mode):
            raise DeploymentManifestError(f"Deployment manifest '{path}' must be a regular file")
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as err:
            raise DeploymentManifestError(
                f"Deployment manifest '{path}' could not be read: {err}"
            ) from err
        try:
            return cls.from_json(content)
        except (json.JSONDecodeError, ValueError, TypeError) as err:
            raise DeploymentManifestError(
                f"Deployment manifest '{path}' is invalid: {err}"
            ) from err


def has_active_deployments(game_staging_dir: Path, deployment_root: Path | None = None) -> bool:
    """Return True if any non-empty deployment manifest exists under game_staging_dir."""
    if not game_staging_dir.is_dir():
        return False
    for manifest_path in game_staging_dir.glob("*/.dmm_manifest.json"):
        try:
            manifest = DeploymentManifest.load(manifest_path)
        except ValueError:
            return True
        if manifest is None or not manifest.deployed_files:
            continue
        if deployment_root is None or manifest.matches_deployment_root(deployment_root):
            return True
    return False


@dataclass
class LaunchTarget:
    """Declarative or synthesized launch target for a game plugin."""

    id: str
    name: str
    runner: str = "steam"  # "proton", "steam", "native", "direct"
    executable: str | None = None
    command_args: str = ""
    working_dir: str | None = None
    steam_app_id: str | None = None
    default: bool = False
    requires_steam: bool = True
    env_vars: dict[str, str] = field(default_factory=dict)
    pre_launch_tools: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.pre_launch_tools, list)
            or any(not isinstance(item, str) or not item.strip() for item in self.pre_launch_tools)
            or len(set(self.pre_launch_tools)) != len(self.pre_launch_tools)
        ):
            raise ValueError("Launch target pre_launch_tools must be unique non-empty preset IDs")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "runner": self.runner,
            "executable": self.executable,
            "command_args": self.command_args,
            "working_dir": self.working_dir,
            "steam_app_id": self.steam_app_id,
            "default": self.default,
            "requires_steam": self.requires_steam,
            "env_vars": dict(self.env_vars),
            "pre_launch_tools": list(self.pre_launch_tools),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LaunchTarget":
        return cls(
            id=str(data.get("id", "")),
            name=str(data.get("name", "")),
            runner=str(data.get("runner", "steam")),
            executable=data.get("executable"),
            command_args=str(data.get("command_args", "")),
            working_dir=data.get("working_dir"),
            steam_app_id=normalize_steam_app_id(data.get("steam_app_id")),
            default=bool(data.get("default", False)),
            requires_steam=bool(data.get("requires_steam", True)),
            env_vars=dict(data.get("env_vars", {})),
            pre_launch_tools=data.get("pre_launch_tools", []),
        )


@dataclass
class LaunchResult:
    """Observable outcome of a game launch operation."""

    game_id: str
    target: LaunchTarget
    used_fallback: bool = False
    fallback_reason: str = ""
    steam_offline_warning: bool = False
    pid: int | None = None
    log_path: Path | None = None
    pre_launch_tools_ran: list[str] = field(default_factory=list)
