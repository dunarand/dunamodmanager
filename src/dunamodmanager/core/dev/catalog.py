"""Data models and loader for developer testing scenario catalogs."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)


@dataclass
class ScenarioFile:
    """Represents a downloadable file within a mod revision."""

    file_id: int
    version: str
    file_name: str
    category: str = "MAIN"
    is_primary: bool = False
    size_in_bytes: int = 102400
    description: str = ""
    layout: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScenarioFile:
        cat = str(data.get("category") or data.get("category_name") or "MAIN").upper()
        return cls(
            file_id=int(data["file_id"]),
            version=str(data.get("version", "1.0.0")),
            file_name=str(data.get("file_name", f"file_{data['file_id']}.zip")),
            category=cat,
            is_primary=bool(data.get("is_primary", cat == "MAIN")),
            size_in_bytes=int(data.get("size_in_bytes", 102400)),
            description=str(data.get("description", "")),
            layout=dict(data.get("layout", {})),
        )

    def to_nexus_file_dict(self) -> dict[str, Any]:
        """Convert to Nexus API v1 files endpoint item format."""
        cat_id = 1 if self.category == "MAIN" else (3 if self.category == "OPTIONAL" else 4)
        return {
            "file_id": self.file_id,
            "name": self.file_name,
            "version": self.version,
            "category_id": cat_id,
            "category_name": self.category,
            "is_primary": self.is_primary,
            "size_kb": max(1, self.size_in_bytes // 1024),
            "size_in_bytes": self.size_in_bytes,
            "file_name": self.file_name,
            "description": self.description,
            "mod_version": self.version,
        }

    def to_dict(self) -> dict[str, Any]:
        """Convert to scenario catalog dictionary representation."""
        return {
            "file_id": self.file_id,
            "version": self.version,
            "file_name": self.file_name,
            "category": self.category,
            "is_primary": self.is_primary,
            "size_in_bytes": self.size_in_bytes,
            "description": self.description,
            "layout": self.layout,
        }


@dataclass
class FileUpdate:
    """Represents an upgrade path from old_file_id to new_file_id."""

    old_file_id: int
    new_file_id: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FileUpdate:
        return cls(
            old_file_id=int(data["old_file_id"]),
            new_file_id=int(data["new_file_id"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_file_id": self.old_file_id,
            "new_file_id": self.new_file_id,
            "uploaded_timestamp": 0,
        }


@dataclass
class ModRequirement:
    """Represents an upstream requirement on another mod."""

    mod_id: int
    mod_name: str = ""
    notes: str = ""
    url: str = ""
    is_external: bool = False
    is_optional: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any] | int) -> ModRequirement:
        if isinstance(data, int):
            return cls(mod_id=data)
        return cls(
            mod_id=int(data["mod_id"]),
            mod_name=str(data.get("mod_name", f"Requirement {data['mod_id']}")),
            notes=str(data.get("notes", "")),
            url=str(data.get("url", "")),
            is_external=bool(data.get("is_external", False)),
            is_optional=bool(data.get("is_optional", False)),
        )

    def to_nexus_dict(self) -> dict[str, Any]:
        return {
            "mod_id": str(self.mod_id),
            "modId": self.mod_id,
            "mod_name": self.mod_name or f"Requirement {self.mod_id}",
            "modName": self.mod_name or f"Requirement {self.mod_id}",
            "notes": self.notes,
            "url": self.url,
            "is_external": self.is_external,
            "is_optional": self.is_optional,
        }

    def to_dict(self) -> dict[str, Any]:
        """Convert to scenario catalog dictionary representation."""
        return {
            "mod_id": self.mod_id,
            "mod_name": self.mod_name,
            "notes": self.notes,
            "url": self.url,
            "is_external": self.is_external,
            "is_optional": self.is_optional,
        }


@dataclass
class ModRevision:
    """Represents the state of a mod published at a specific point in time."""

    version: str
    summary: str = ""
    description: str = ""
    picture_url: str = ""
    author: str = ""
    requirements: list[ModRequirement] = field(default_factory=list)
    files: list[ScenarioFile] = field(default_factory=list)
    file_updates: list[FileUpdate] = field(default_factory=list)
    fomod: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any], default_author: str = "") -> ModRevision:
        raw_reqs = data.get("requirements", [])
        reqs = [
            r if isinstance(r, ModRequirement) else ModRequirement.from_dict(r) for r in raw_reqs
        ]

        raw_files = data.get("files", [])
        files = [f if isinstance(f, ScenarioFile) else ScenarioFile.from_dict(f) for f in raw_files]

        raw_updates = data.get("file_updates", [])
        updates = [u if isinstance(u, FileUpdate) else FileUpdate.from_dict(u) for u in raw_updates]

        return cls(
            version=str(data.get("version", "1.0.0")),
            summary=str(data.get("summary", "")),
            description=str(data.get("description", "")),
            picture_url=str(data.get("picture_url", "")),
            author=str(data.get("author", default_author)),
            requirements=reqs,
            files=files,
            file_updates=updates,
            fomod=data.get("fomod"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to scenario catalog dictionary representation."""
        res: dict[str, Any] = {
            "version": self.version,
            "summary": self.summary,
            "description": self.description,
            "picture_url": self.picture_url,
            "author": self.author,
            "requirements": [r.to_dict() for r in self.requirements],
            "files": [f.to_dict() for f in self.files],
            "file_updates": [u.to_dict() for u in self.file_updates],
        }
        if self.fomod:
            res["fomod"] = self.fomod
        return res


@dataclass
class ScenarioMod:
    """A mod defined in the scenario catalog with multiple chronological revisions."""

    mod_id: int
    name: str
    author: str = "Scenario Fixtures"
    install: list[int] = field(default_factory=list)
    revisions: dict[str, ModRevision] = field(default_factory=dict)
    fomod: dict[str, Any] | None = None
    recipe: dict[str, Any] | None = None
    recipes: dict[int, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScenarioMod:
        mod_id = int(data["mod_id"])
        name = str(data["name"])
        author = str(data.get("author", "Scenario Fixtures"))
        install = [int(fid) for fid in data.get("install", [])]

        raw_revs = data.get("revisions", {})
        revisions: dict[str, ModRevision] = {}

        # Merge base / installed fields forward into published if omitted
        installed_raw = dict(raw_revs.get("installed", {}))
        for phase_key, rev_dict in raw_revs.items():
            merged = dict(installed_raw)
            merged.update(rev_dict)
            revisions[phase_key] = ModRevision.from_dict(merged, default_author=author)

        raw_recipes = data.get("recipes", {})
        recipes: dict[int, dict[str, Any]] = {}
        if isinstance(raw_recipes, dict):
            for k, v in raw_recipes.items():
                try:
                    recipes[int(k)] = dict(v)
                except (ValueError, TypeError) as e:
                    logger.debug("Skipping invalid recipe entry for key %r: %s", k, e)
                    continue

        return cls(
            mod_id=mod_id,
            name=name,
            author=author,
            install=install,
            revisions=revisions,
            fomod=data.get("fomod"),
            recipe=data.get("recipe"),
            recipes=recipes,
        )

    def get_revision(self, phase: str = "installed") -> ModRevision:
        """Get the active revision for phase (falls back to installed or first available)."""
        if phase in self.revisions:
            return self.revisions[phase]
        if "installed" in self.revisions:
            return self.revisions["installed"]
        if self.revisions:
            return next(iter(self.revisions.values()))
        return ModRevision(version="1.0.0", summary=self.name, author=self.author)

    def get_recipe_for_file(self, file_id: int) -> dict[str, Any] | None:
        """Return file-specific recipe if defined, falling back to mod-level recipe."""
        if file_id in self.recipes:
            return self.recipes[file_id]
        return self.recipe

    def to_dict(self) -> dict[str, Any]:
        """Convert to scenario catalog dictionary representation."""
        res: dict[str, Any] = {
            "mod_id": self.mod_id,
            "name": self.name,
            "author": self.author,
            "install": self.install,
            "revisions": {k: v.to_dict() for k, v in self.revisions.items()},
        }
        if self.fomod:
            res["fomod"] = self.fomod
        if self.recipe:
            res["recipe"] = self.recipe
        if self.recipes:
            res["recipes"] = self.recipes
        return res


@dataclass
class ScenarioCatalog:
    """Complete collection of mods and hooks for a developer test scenario."""

    scenario: str
    game_domain: str
    mods: list[ScenarioMod] = field(default_factory=list)
    hooks: list[dict[str, Any]] = field(default_factory=list)
    _mods_by_id: dict[int, ScenarioMod] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self._mods_by_id = {m.mod_id: m for m in self.mods}

    def get_mod(self, mod_id: int | str) -> ScenarioMod | None:
        try:
            return self._mods_by_id.get(int(mod_id))
        except (ValueError, TypeError) as e:
            logger.debug("Invalid integer mod_id format %r: %s", mod_id, e)
            return None

    def to_dict(self) -> dict[str, Any]:
        """Convert to scenario catalog dictionary representation."""
        return {
            "scenario": self.scenario,
            "game_domain": self.game_domain,
            "mods": [m.to_dict() for m in self.mods],
            "hooks": self.hooks,
        }


def load_scenario_catalog(source: str | Path | dict[str, Any]) -> ScenarioCatalog:
    """Load a scenario catalog from a file path, YAML string, JSON string, or raw dictionary."""
    if isinstance(source, Path):
        content = source.read_text(encoding="utf-8")
        if source.suffix == ".json":
            raw = json.loads(content)
        else:
            raw = yaml.safe_load(content)
    elif isinstance(source, str):
        if "\n" in source:
            raw = yaml.safe_load(source)
        else:
            try:
                p = Path(source)
                if p.exists() and p.is_file():
                    content = p.read_text(encoding="utf-8")
                    raw = json.loads(content) if p.suffix == ".json" else yaml.safe_load(content)
                else:
                    raw = yaml.safe_load(source)
            except OSError as e:
                logger.debug("Failed checking path %r, parsing source as YAML text: %s", source, e)
                raw = yaml.safe_load(source)
    elif isinstance(source, dict):
        raw = source
    else:
        raise TypeError(f"Unsupported scenario catalog source type: {type(source)}")

    if not isinstance(raw, dict):
        raise ValueError("Scenario catalog root must be a mapping/dictionary")

    scenario_name = str(raw.get("scenario", "default"))
    game_domain = str(raw.get("game_domain") or "")
    mods = [ScenarioMod.from_dict(m) for m in raw.get("mods", [])]
    hooks = list(raw.get("hooks", []))

    return ScenarioCatalog(
        scenario=scenario_name,
        game_domain=game_domain,
        mods=mods,
        hooks=hooks,
    )


def get_scenario_state_path() -> Path:
    """Path to active scenario state JSON file."""
    state_home = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    state_dir = state_home / "dmm-dev"
    return state_dir / "scenario.json"


def get_scenario_state() -> tuple[Path | None, str]:
    """Retrieve active scenario catalog path and phase ('installed' | 'published').

    Precedence:
    1. Persisted scenario state file ~/.local/state/dmm-dev/scenario.json
       (ensures live phase shifts across separate runner invocations are respected,
       never shadowed by an inherited DMM_DEV_SCENARIO_PHASE environment variable).
    2. Fallback to environment variables DMM_DEV_SCENARIO & DMM_DEV_SCENARIO_PHASE
       when no state file exists (e.g. unit tests).
    """
    state_file = get_scenario_state_path()
    if state_file.exists():
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid scenario state in {state_file}: expected an object")
        cat_path_str = data.get("catalog")
        phase = data.get("phase", "installed")
        if cat_path_str:
            p = Path(cat_path_str)
            if p.exists():
                return p, str(phase)

    env_cat = os.environ.get("DMM_DEV_SCENARIO")
    env_phase = os.environ.get("DMM_DEV_SCENARIO_PHASE", "installed")
    if env_cat:
        p = Path(env_cat)
        if p.exists():
            return p, env_phase

    return None, "installed"


def get_scenario_state_details() -> dict[str, Any]:
    """Retrieve full scenario state details dictionary from state JSON file."""
    state_file = get_scenario_state_path()
    if state_file.exists():
        try:
            return json.loads(state_file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.debug("Failed to read scenario state file: %s", e)
    return {}


def set_scenario_state(
    catalog_path: str | Path | None,
    phase: str = "installed",
    status: str = "ready",
    error: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Save active scenario catalog path, phase, and status to state JSON atomically."""
    state_file = get_scenario_state_path()
    if catalog_path is None:
        if state_file.exists():
            state_file.unlink(missing_ok=True)
        return

    data: dict[str, Any] = {
        "catalog": str(Path(catalog_path).resolve()),
        "phase": phase,
        "status": status,
    }
    if error:
        data["error"] = error
    if details:
        for k, v in details.items():
            if k not in ("catalog", "phase", "status", "error"):
                data[k] = v
    atomic_write_json(state_file, data, indent=2)
