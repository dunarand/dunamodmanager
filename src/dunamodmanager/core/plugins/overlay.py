"""Plugin overlay loading and sparse delta persistence.

Implements the System Base + User Overlay architecture:
- Pristine bundled defaults live in src/dunamodmanager/configs/plugins/<game_id>/game.yaml
- Sparse user overrides live in ~/.config/dunamodmanager/plugins/<game_id>.yaml
- Deep recursive merge on load, sparse delta diff on save, reset-to-default deletes user override.
"""

import copy
import json
import logging
import os
import re
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from dunamodmanager.core.plugins.archive_transforms import (
    apply_archive_transform_overrides,
    compute_archive_transform_overrides,
    validate_archive_transform_overrides,
)
from dunamodmanager.core.plugins.base import KNOWN_STOREFRONT_DOMAINS, BaseGamePlugin
from dunamodmanager.core.utils.atomic_io import atomic_write_yaml
from dunamodmanager.core.utils.dict_overlay import (
    clean_empty_structures,
    deep_merge,
    sparse_delta_diff,
)

logger = logging.getLogger(__name__)

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

DEFAULT_BUNDLED_PLUGINS_DIR = Path(__file__).resolve().parent.parent.parent / "configs" / "plugins"
DEFAULT_USER_CONFIG_DIR = (
    Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config")) / "dunamodmanager"
)
DEFAULT_USER_PLUGINS_DIR = DEFAULT_USER_CONFIG_DIR / "plugins"
BUNDLED_INDEX_FILENAME = "index.json"
BUNDLED_INDEX_VERSION = 1


def _slugify(name: str) -> str:
    """Normalize identifier string into a clean lowercase slug."""
    return re.sub(r"[^a-zA-Z0-9_-]", "", name.lower().replace(" ", ""))


def build_bundled_plugin_index(bundled_dir: Path) -> dict[str, Any]:
    """Build a deterministic alias/slug lookup index for bundled game plugins."""
    domains: list[str] = []
    # Keep lookup priority aligned with GamePluginRegistry.find_plugin:
    # domain_name & game_id -> display_name -> storefront domain slugs.
    primary_aliases: dict[str, str] = {}
    display_aliases: dict[str, str] = {}
    storefront_aliases: dict[str, str] = {}
    stem_slugs: dict[str, str] = {}
    canonical_slugs: dict[str, str] = {}
    alias_slugs: dict[str, str] = {}

    if bundled_dir.is_dir():
        entries: list[tuple[str, Path]] = []
        with os.scandir(bundled_dir) as it:
            for entry in sorted(it, key=lambda item: item.name):
                if not entry.is_dir() or entry.name.startswith(("_", ".")):
                    continue
                game_yaml = Path(entry.path) / "game.yaml"
                if game_yaml.is_file():
                    entries.append((entry.name, game_yaml))

        for dir_name, _game_yaml in entries:
            domains.append(dir_name)
            dir_slug = _slugify(dir_name)
            if dir_slug:
                stem_slugs.setdefault(dir_slug, dir_name)

        for dir_name, game_yaml in entries:
            with open(game_yaml, encoding="utf-8") as f:
                data = yaml.load(f, Loader=_YAML_LOADER)
            if not isinstance(data, dict):
                continue

            domain_val = data.get("domain_name")
            if isinstance(domain_val, str) and domain_val.strip():
                domain_key = domain_val.lower().strip()
                primary_aliases.setdefault(domain_key, dir_name)
                domain_slug = _slugify(domain_val)
                if domain_slug:
                    canonical_slugs.setdefault(domain_slug, dir_name)
                    alias_slugs.setdefault(domain_slug, dir_name)

            game_id_val = data.get("game_id")
            if isinstance(game_id_val, str) and game_id_val.strip():
                primary_aliases.setdefault(game_id_val.lower().strip(), dir_name)
                gid_slug = _slugify(game_id_val)
                if gid_slug:
                    alias_slugs.setdefault(gid_slug, dir_name)

            display_val = data.get("display_name")
            if isinstance(display_val, str) and display_val.strip():
                display_aliases.setdefault(display_val.lower().strip(), dir_name)
                disp_slug = _slugify(display_val)
                if disp_slug:
                    alias_slugs.setdefault(disp_slug, dir_name)

            raw_domains = data.get("domains")
            if isinstance(raw_domains, dict):
                for val in raw_domains.values():
                    if isinstance(val, str) and val.strip():
                        storefront_aliases.setdefault(val.lower().strip(), dir_name)
            legacy_ts = data.get("thunderstore_community")
            if isinstance(legacy_ts, str) and legacy_ts.strip():
                storefront_aliases.setdefault(legacy_ts.lower().strip(), dir_name)

    aliases: dict[str, str] = {}
    for mapping in (primary_aliases, display_aliases, storefront_aliases):
        for key, value in mapping.items():
            aliases.setdefault(key, value)

    merged_canonical_slugs = {**canonical_slugs, **stem_slugs}
    merged_slugs = {**alias_slugs, **canonical_slugs, **stem_slugs}

    return {
        "version": BUNDLED_INDEX_VERSION,
        "domains": sorted(domains),
        "aliases": dict(sorted(aliases.items())),
        "slugs": dict(sorted(merged_slugs.items())),
        "canonical_slugs": dict(sorted(merged_canonical_slugs.items())),
    }


_BUNDLED_PATH_CACHE: dict[str, Path | None] = {}
_BUNDLED_CANONICAL_PATH_CACHE: dict[str, Path | None] = {}
_BUNDLED_INDEX_BUILT = False
_BUNDLED_INDEX_DATA: dict[str, Any] | None = None
_BUNDLED_INDEX_LOADED = False
_BUNDLED_RAW_CACHE: dict[tuple[str, bool, bool], dict[str, Any] | None] = {}
_BUNDLED_CACHE_LOCK = threading.Lock()


def _get_default_bundled_index(bundled_dir: Path) -> dict[str, Any] | None:
    """Load the prebuilt bundled plugin index once for the default bundled directory."""
    global _BUNDLED_INDEX_DATA, _BUNDLED_INDEX_LOADED
    if bundled_dir != DEFAULT_BUNDLED_PLUGINS_DIR:
        return None
    with _BUNDLED_CACHE_LOCK:
        if _BUNDLED_INDEX_LOADED:
            return _BUNDLED_INDEX_DATA
        index_path = bundled_dir / BUNDLED_INDEX_FILENAME
        loaded: dict[str, Any] | None = None
        if index_path.is_file():
            try:
                raw = json.loads(index_path.read_text(encoding="utf-8"))
                if (
                    isinstance(raw, dict)
                    and raw.get("version") == BUNDLED_INDEX_VERSION
                    and isinstance(raw.get("domains"), list)
                    and isinstance(raw.get("aliases"), dict)
                    and isinstance(raw.get("slugs"), dict)
                    and isinstance(raw.get("canonical_slugs"), dict)
                ):
                    loaded = raw
            except (OSError, ValueError) as exc:
                logger.debug("Could not load bundled plugin index %s: %s", index_path, exc)
        _BUNDLED_INDEX_DATA = loaded
        _BUNDLED_INDEX_LOADED = True
        return loaded


@dataclass(slots=True)
class OverlayRemovalState:
    """Tracks whether an overlay was removed and whether temporary backups were erased."""

    deleted: bool
    cleanup_complete: bool = True

    def __bool__(self) -> bool:
        return self.deleted


class PluginOverlayLoader:
    """Orchestrates loading, overlaying, and sparse persistence of game plugins."""

    def __init__(
        self,
        bundled_dir: Path | None = None,
        user_dir: Path | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self.read_only = read_only
        self.bundled_dir = bundled_dir or DEFAULT_BUNDLED_PLUGINS_DIR
        self.user_dir = user_dir or (
            (
                Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"))
                / "dunamodmanager"
                / "plugins"
            )
            if read_only
            else DEFAULT_USER_PLUGINS_DIR
        )
        self._lock = threading.RLock()
        self._user_load_failures: dict[Path, set[str]] = {}
        self._user_load_errors: dict[Path, str] = {}
        self._user_validation_warnings: dict[Path, tuple[set[str], list[str]]] = {}
        self._user_index_cache: tuple[tuple[Any, ...], dict[str, Path], dict[str, Path]] | None = (
            None
        )
        self._custom_bundled_index_cache: (
            tuple[tuple[Any, ...], dict[str, Path], dict[str, Path], dict[str, Path]] | None
        ) = None
        if not read_only:
            self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        """Ensure user plugins directory exists."""
        self.user_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _scan_bundled_dir(bundled_dir: Path) -> tuple[tuple[Any, ...], list[tuple[str, Path]]]:
        snapshot: list[tuple[Any, ...]] = []
        entries: list[tuple[str, Path]] = []
        with os.scandir(bundled_dir) as it:
            for entry in sorted(it, key=lambda item: item.name):
                if not entry.is_dir():
                    continue
                game_yaml = Path(entry.path) / "game.yaml"
                try:
                    st = os.stat(game_yaml)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    entries.append((entry.name, game_yaml))
                    snapshot.append((entry.name, st.st_mtime_ns, st.st_ctime_ns, st.st_size))
        return tuple(snapshot), entries

    def _build_bundled_index(
        self, entries: list[tuple[str, Path]]
    ) -> tuple[dict[str, Path], dict[str, Path], dict[str, Path]]:
        stem_index: dict[str, Path] = {}
        canonical_index: dict[str, Path] = {}
        alias_index: dict[str, Path] = {}
        for dir_name, game_yaml in entries:
            dir_slug = _slugify(dir_name)
            if dir_slug:
                stem_index.setdefault(dir_slug, game_yaml)

        for _dir_name, game_yaml in entries:
            try:
                with open(game_yaml, encoding="utf-8") as f:
                    data = yaml.load(f, Loader=_YAML_LOADER)
                if isinstance(data, dict):
                    domain_val = data.get("domain_name")
                    if domain_val is not None:
                        domain_slug = _slugify(str(domain_val))
                        if domain_slug:
                            canonical_index.setdefault(domain_slug, game_yaml)
                    for key in ("domain_name", "game_id", "display_name"):
                        val = data.get(key)
                        if val is not None:
                            alias_slug = _slugify(str(val))
                            if alias_slug:
                                alias_index.setdefault(alias_slug, game_yaml)
            except Exception as e:
                if self.read_only:
                    raise
                logger.debug("Error inspecting bundled YAML %s: %s", game_yaml, e)

        return stem_index, canonical_index, alias_index

    def find_bundled_game_yaml(
        self, identifier: str, *, canonical_only: bool = False
    ) -> Path | None:
        """Locate bundled game.yaml by directory name, domain_name, or (optional) display alias."""
        if not self.bundled_dir.is_dir():
            return None

        slug = _slugify(identifier)
        is_default_bundled = self.bundled_dir == DEFAULT_BUNDLED_PLUGINS_DIR
        if is_default_bundled:
            target_cache = _BUNDLED_CANONICAL_PATH_CACHE if canonical_only else _BUNDLED_PATH_CACHE
            with _BUNDLED_CACHE_LOCK:
                if slug in target_cache:
                    return target_cache[slug]
                if _BUNDLED_INDEX_BUILT:
                    return None

            if slug:
                direct = self.bundled_dir / slug / "game.yaml"
                if direct.is_file():
                    with _BUNDLED_CACHE_LOCK:
                        _BUNDLED_PATH_CACHE[slug] = direct
                        _BUNDLED_CANONICAL_PATH_CACHE[slug] = direct
                    return direct

            return self._build_and_lookup_default_bundled(slug, canonical_only=canonical_only)

        return self._lookup_custom_bundled_game_yaml(slug, canonical_only=canonical_only)

    def _build_and_lookup_default_bundled(
        self, slug: str, *, canonical_only: bool = False
    ) -> Path | None:
        global _BUNDLED_INDEX_BUILT
        index = _get_default_bundled_index(self.bundled_dir)
        with _BUNDLED_CACHE_LOCK:
            if not _BUNDLED_INDEX_BUILT:
                if index is not None:
                    for key, dir_name in index["slugs"].items():
                        _BUNDLED_PATH_CACHE.setdefault(
                            key, self.bundled_dir / dir_name / "game.yaml"
                        )
                    for key, dir_name in index["canonical_slugs"].items():
                        path = self.bundled_dir / dir_name / "game.yaml"
                        _BUNDLED_CANONICAL_PATH_CACHE[key] = path
                        _BUNDLED_PATH_CACHE[key] = path
                    _BUNDLED_INDEX_BUILT = True
                else:
                    _, entries = self._scan_bundled_dir(self.bundled_dir)
                    stem_index, canonical_index, alias_index = self._build_bundled_index(entries)
                    for key, path in alias_index.items():
                        _BUNDLED_PATH_CACHE.setdefault(key, path)
                    for key, path in canonical_index.items():
                        _BUNDLED_CANONICAL_PATH_CACHE.setdefault(key, path)
                        _BUNDLED_PATH_CACHE.setdefault(key, path)
                    for key, path in stem_index.items():
                        _BUNDLED_CANONICAL_PATH_CACHE[key] = path
                        _BUNDLED_PATH_CACHE[key] = path
                    _BUNDLED_INDEX_BUILT = True
            target_cache = _BUNDLED_CANONICAL_PATH_CACHE if canonical_only else _BUNDLED_PATH_CACHE
            return target_cache.get(slug)

    def resolve_bundled_domain(self, identifier: str) -> tuple[bool, str | None]:
        """Resolve an identifier against the prebuilt default bundled index.

        Returns ``(True, dir_name_or_None)`` when the prebuilt index answered
        authoritatively, or ``(False, None)`` when no prebuilt index applies
        (for example, custom bundled directories in tests).
        """
        index = _get_default_bundled_index(self.bundled_dir)
        if index is None:
            return False, None
        key = identifier.lower().strip()
        if not key:
            return True, None
        matched = index["aliases"].get(key)
        if isinstance(matched, str):
            return True, matched
        return True, None

    def _lookup_custom_bundled_game_yaml(
        self, slug: str, *, canonical_only: bool = False
    ) -> Path | None:
        with self._lock:
            if slug:
                direct = self.bundled_dir / slug / "game.yaml"
                if direct.is_file():
                    return direct

            snapshot, entries = self._scan_bundled_dir(self.bundled_dir)
            snapshot_key = (self.bundled_dir, self.read_only, snapshot)
            if (
                self._custom_bundled_index_cache is not None
                and self._custom_bundled_index_cache[0] == snapshot_key
            ):
                _, stem_index, canonical_index, alias_index = self._custom_bundled_index_cache
            else:
                stem_index, canonical_index, alias_index = self._build_bundled_index(entries)
                self._custom_bundled_index_cache = (
                    snapshot_key,
                    stem_index,
                    canonical_index,
                    alias_index,
                )
            if canonical_only:
                return stem_index.get(slug) or canonical_index.get(slug)
            return stem_index.get(slug) or canonical_index.get(slug) or alias_index.get(slug)

    def _scan_user_dir(self) -> tuple[tuple[Any, ...], list[Path], list[Path]]:
        entries: list[tuple[Any, ...]] = []
        yaml_files: list[Path] = []
        game_dirs: list[Path] = []
        with os.scandir(self.user_dir) as it:
            for entry in sorted(it, key=lambda item: item.name):
                try:
                    st = entry.stat(follow_symlinks=True)
                    is_dir = stat.S_ISDIR(st.st_mode)
                    is_file = stat.S_ISREG(st.st_mode)
                    sig: tuple[Any, ...] = (
                        entry.name,
                        is_dir,
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                        st.st_size,
                    )
                except OSError:
                    try:
                        lst = entry.stat(follow_symlinks=False)
                        is_dir = stat.S_ISDIR(lst.st_mode)
                        is_file = False
                        sig = (
                            entry.name,
                            is_dir,
                            "lstat",
                            lst.st_mtime_ns,
                            lst.st_ctime_ns,
                            lst.st_size,
                        )
                    except OSError:
                        is_dir = False
                        is_file = False
                        sig = (entry.name, None)

                if is_dir:
                    game_yaml = Path(entry.path) / "game.yaml"
                    try:
                        sub_st = os.stat(game_yaml)
                        if stat.S_ISREG(sub_st.st_mode):
                            game_dirs.append(Path(entry.path))
                            sig = (*sig, sub_st.st_mtime_ns, sub_st.st_ctime_ns, sub_st.st_size)
                        else:
                            sig = (*sig, None)
                    except OSError:
                        sig = (*sig, None)
                elif is_file and os.path.splitext(entry.name)[1] in (".yaml", ".yml"):
                    yaml_files.append(Path(entry.path))

                entries.append(sig)
        return (self.user_dir, self.read_only, tuple(entries)), yaml_files, game_dirs

    def _find_user_game_yaml(self, identifier: str) -> Path | None:
        """Locate user override YAML file in user_dir."""
        with self._lock:
            if not self.user_dir.is_dir():
                return None

            slug = _slugify(identifier)

            # 1. Check direct file: <slug>.yaml
            candidate_file = self.user_dir / f"{slug}.yaml"
            if candidate_file.is_file() or candidate_file.is_symlink():
                return candidate_file

            # 2. Check subdirectory: <slug>/game.yaml
            candidate_dir_file = self.user_dir / slug / "game.yaml"
            if candidate_dir_file.is_file() or candidate_dir_file.is_symlink():
                return candidate_dir_file

            # 3. Check for match in user files using a directory-snapshot-keyed index
            snapshot_key, yaml_files, game_dirs = self._scan_user_dir()
            if self._user_index_cache is not None and self._user_index_cache[0] == snapshot_key:
                _, stem_index, alias_index = self._user_index_cache
            else:
                stem_index: dict[str, Path] = {}
                alias_index: dict[str, Path] = {}
                for item in yaml_files:
                    stem_slug = _slugify(item.stem)
                    if stem_slug:
                        stem_index.setdefault(stem_slug, item)
                for sub_dir in game_dirs:
                    dir_slug = _slugify(sub_dir.name)
                    if dir_slug:
                        stem_index.setdefault(dir_slug, sub_dir / "game.yaml")
                for item in yaml_files:
                    try:
                        if self.read_only:
                            from dunamodmanager.core.observation import load_mapping

                            data = load_mapping(item)
                        else:
                            data = self._read_user_yaml(item)
                        for key in ("domain_name", "game_id"):
                            val = data.get(key)
                            if val is not None:
                                alias_slug = _slugify(str(val))
                                if alias_slug:
                                    alias_index.setdefault(alias_slug, item)
                    except (OSError, ValueError, yaml.YAMLError) as err:
                        if self.read_only:
                            raise
                        self._record_user_load_failure(item, _slugify(item.stem), err)
                self._user_index_cache = (snapshot_key, stem_index, alias_index)

            matched = stem_index.get(slug) or alias_index.get(slug)
            if matched is not None:
                return matched

            # An earlier load can identify an alias even while its YAML is unreadable or sparse.
            failed_match = next(
                (
                    path
                    for path, domains in self._user_load_failures.items()
                    if slug in domains and os.path.lexists(path)
                ),
                None,
            )
            if failed_match is not None:
                return failed_match
            return next(
                (
                    path
                    for path, (domains, _warnings) in self._user_validation_warnings.items()
                    if slug in domains and os.path.lexists(path)
                ),
                None,
            )

    def find_user_overlay_path(self, identifier: str) -> Path | None:
        """Return the existing user overlay file path for a game, if any."""
        return self._find_user_game_yaml(identifier)

    def _find_all_user_game_yamls(self, identifier: str) -> list[Path]:
        """Locate all user overlay files matching identifier (canonical and non-canonical)."""
        with self._lock:
            if not self.user_dir.is_dir():
                return []
            slug = _slugify(identifier)
            if not slug:
                return []
            matches: list[Path] = []
            seen: set[Path] = set()

            def _add(candidate: Path) -> None:
                if candidate not in seen and os.path.lexists(candidate):
                    seen.add(candidate)
                    matches.append(candidate)

            canonical = self.user_dir / f"{slug}.yaml"
            _add(canonical)
            _add(self.user_dir / f"{slug}.yml")
            _add(self.user_dir / slug / "game.yaml")

            _snapshot_key, yaml_files, game_dirs = self._scan_user_dir()
            for item in yaml_files:
                if item in seen:
                    continue
                if _slugify(item.stem) == slug:
                    _add(item)
                    continue
                try:
                    data = self._read_user_yaml(item)
                except OSError, ValueError, yaml.YAMLError:
                    continue
                for key in ("domain_name", "game_id"):
                    val = data.get(key)
                    if val is not None and _slugify(str(val)) == slug:
                        _add(item)
                        break

            for sub_dir in game_dirs:
                sub_yaml = sub_dir / "game.yaml"
                if sub_yaml in seen:
                    continue
                if _slugify(sub_dir.name) == slug:
                    _add(sub_yaml)
                    continue
                try:
                    data = self._read_user_yaml(sub_yaml)
                except OSError, ValueError, yaml.YAMLError:
                    continue
                for key in ("domain_name", "game_id"):
                    val = data.get(key)
                    if val is not None and _slugify(str(val)) == slug:
                        _add(sub_yaml)
                        break

            for path, domains in self._user_load_failures.items():
                if slug in domains:
                    _add(path)
            for path, (domains, _warnings) in self._user_validation_warnings.items():
                if slug in domains:
                    _add(path)
            return matches

    @staticmethod
    def _read_user_yaml(path: Path) -> dict[str, Any]:
        with path.open(encoding="utf-8") as f:
            data = yaml.load(f, Loader=_YAML_LOADER)
        if not isinstance(data, dict):
            raise ValueError("expected a YAML mapping")
        return data

    def _record_user_load_failure(self, path: Path, slug: str, error: Exception) -> None:
        domains = self._user_load_failures.setdefault(path, set())
        self._user_load_errors[path] = str(error)
        if slug not in domains:
            logger.warning("Failed to load user YAML %s: %s", path, error)
            domains.add(slug)

    def get_overlay_error(self, identifier: str) -> str | None:
        """Return the last recorded load error for a game's user overlay, if unreadable."""
        with self._lock:
            slug = _slugify(identifier)
            for path, domains in self._user_load_failures.items():
                if slug in domains and os.path.lexists(path):
                    return self._user_load_errors.get(path) or f"Unreadable overlay at {path}"
            return None

    def get_overlay_validation_warnings(self, identifier: str) -> list[str]:
        """Return schema validation warnings recorded for a game's user overlay."""
        with self._lock:
            slug = _slugify(identifier)
            for path, (domains, warnings) in list(self._user_validation_warnings.items()):
                if slug in domains:
                    if os.path.lexists(path):
                        return list(warnings)
                    del self._user_validation_warnings[path]
            return []

    def _clear_validation_warnings_for_slug(self, slug: str) -> None:
        for path in list(self._user_validation_warnings):
            domains, _warnings = self._user_validation_warnings[path]
            if slug in domains:
                del self._user_validation_warnings[path]

    def _record_validation_warnings(
        self, path: Path, slug: str, data: dict[str, Any], *, log_warning: bool = True
    ) -> None:
        if "archive_transform_overrides" not in data:
            self._user_validation_warnings.pop(path, None)
            return
        warnings = validate_archive_transform_overrides(data.get("archive_transform_overrides"))
        if warnings:
            existing = self._user_validation_warnings.get(path)
            domains = set(existing[0]) if existing else set()
            if slug:
                domains.add(slug)
            for key in ("domain_name", "game_id", "display_name"):
                if isinstance(val := data.get(key), str) and (alias := _slugify(val)):
                    domains.add(alias)
            if log_warning and (not existing or existing[1] != warnings):
                logger.warning(
                    "Validation warnings in user overlay %s: %s",
                    path,
                    "; ".join(warnings),
                )
            self._user_validation_warnings[path] = (domains, warnings)
        else:
            self._user_validation_warnings.pop(path, None)

    def load_bundled_raw(
        self, identifier: str, *, canonical_only: bool = False
    ) -> dict[str, Any] | None:
        """Load pure bundled default dictionary for a game without user overrides."""
        with self._lock:
            slug = _slugify(identifier)
            is_default_bundled = self.bundled_dir == DEFAULT_BUNDLED_PLUGINS_DIR
            cache_key = (slug, canonical_only, self.read_only)
            if is_default_bundled:
                with _BUNDLED_CACHE_LOCK:
                    if cache_key in _BUNDLED_RAW_CACHE:
                        cached = _BUNDLED_RAW_CACHE[cache_key]
                        return copy.deepcopy(cached) if cached is not None else None

            yaml_path = self.find_bundled_game_yaml(identifier, canonical_only=canonical_only)
            if not yaml_path:
                if is_default_bundled:
                    with _BUNDLED_CACHE_LOCK:
                        _BUNDLED_RAW_CACHE[cache_key] = None
                return None
            if self.read_only:
                from dunamodmanager.core.observation import load_mapping

                data = load_mapping(yaml_path)
            else:
                try:
                    with open(yaml_path, encoding="utf-8") as f:
                        loaded = yaml.load(f, Loader=_YAML_LOADER)
                    data = loaded if isinstance(loaded, dict) else None
                except Exception as e:
                    logger.error("Failed to load bundled YAML %s: %s", yaml_path, e, exc_info=True)
                    data = None

            if is_default_bundled:
                with _BUNDLED_CACHE_LOCK:
                    _BUNDLED_RAW_CACHE[cache_key] = (
                        copy.deepcopy(data) if data is not None else None
                    )

            return data

    def _validate_user_overlay_schema(
        self, identifier: str, slug: str, data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Validate overlay field types and paths against BaseGamePlugin.from_dict."""
        bundled = self.load_bundled_raw(identifier, canonical_only=True)
        if bundled is not None:
            merged = self.merge_bundled_and_overlay(bundled, data)
            BaseGamePlugin.from_dict(merged)
            return bundled
        candidate = dict(data)
        candidate.setdefault("domain_name", slug)
        candidate.setdefault("game_id", candidate.get("domain_name", slug))
        candidate.setdefault("display_name", candidate.get("game_id", slug))
        BaseGamePlugin.from_dict(candidate)
        return None

    def load_user_overlay_raw(self, identifier: str) -> dict[str, Any] | None:
        """Load user override dictionary for a game."""
        with self._lock:
            if self.read_only:
                from dunamodmanager.core.observation import load_mapping

                yaml_path = self._find_user_game_yaml(identifier)
                return load_mapping(yaml_path) if yaml_path is not None else None
            slug = _slugify(identifier)
            yaml_path = self.user_dir / f"{slug}.yaml"
            try:
                found = self._find_user_game_yaml(identifier)
                if found is None:
                    for failed_path in list(self._user_load_failures):
                        if slug in self._user_load_failures[failed_path] and not os.path.lexists(
                            failed_path
                        ):
                            del self._user_load_failures[failed_path]
                            self._user_load_errors.pop(failed_path, None)
                    self._clear_validation_warnings_for_slug(slug)
                    return None
                yaml_path = found
                data = self._read_user_yaml(yaml_path)
                self._validate_user_overlay_schema(identifier, slug, data)
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                yaml.YAMLError,
            ) as err:
                self._record_user_load_failure(yaml_path, slug, err)
                self._user_validation_warnings.pop(yaml_path, None)
                return None
            self._user_load_failures.pop(yaml_path, None)
            self._user_load_errors.pop(yaml_path, None)
            self._record_validation_warnings(yaml_path, slug, data)
            return data

    @staticmethod
    def _migrate_legacy_overlay_domains(data: dict[str, Any]) -> dict[str, Any]:
        """Migrate legacy ``thunderstore_community`` into ``domains.thunderstore``."""
        migrated = copy.deepcopy(data)
        if "domains" in migrated and not isinstance(migrated.get("domains"), dict):
            logger.warning("Ignoring malformed non-dict 'domains' in user plugin overlay")
            migrated.pop("domains", None)
        if "thunderstore_community" not in migrated:
            return migrated
        legacy_ts = migrated.pop("thunderstore_community")
        cleaned_ts = str(legacy_ts).strip() or None if legacy_ts is not None else None
        raw_domains = migrated.get("domains")
        if not isinstance(raw_domains, dict):
            migrated["domains"] = {"thunderstore": cleaned_ts}
        elif not any(
            isinstance(key, str) and key.strip().lower() == "thunderstore" for key in raw_domains
        ):
            raw_domains["thunderstore"] = cleaned_ts
        return migrated

    @staticmethod
    def _with_synthesized_bundled_domains(bundled: dict[str, Any]) -> dict[str, Any]:
        """Return a bundled dict copy with normalized, backfilled ``domains``."""
        bundled_copy = copy.deepcopy(bundled)
        raw_ts = bundled_copy.pop("thunderstore_community", None)
        cleaned_ts = str(raw_ts).strip() or None if raw_ts is not None else None
        raw_domains = bundled_copy.get("domains")
        if isinstance(raw_domains, dict):
            normalized: dict[str, str | None] = {sf: None for sf in KNOWN_STOREFRONT_DOMAINS}
            has_ts = False
            for key, val in raw_domains.items():
                if key is None:
                    continue
                clean_key = str(key).strip().lower()
                if not clean_key:
                    continue
                if clean_key == "thunderstore":
                    has_ts = True
                if val is None:
                    normalized[clean_key] = None
                else:
                    stripped = str(val).strip()
                    normalized[clean_key] = stripped if stripped else None
            if not has_ts and cleaned_ts is not None:
                normalized["thunderstore"] = cleaned_ts
            bundled_copy["domains"] = normalized
            return bundled_copy
        domain_name_str = str(bundled_copy.get("domain_name", "") or "").strip()
        bundled_copy["domains"] = {
            "nexus": (
                domain_name_str
                if domain_name_str and domain_name_str.lower() != "generic"
                else None
            ),
            "thunderstore": cleaned_ts,
        }
        return bundled_copy

    @staticmethod
    def _apply_dict_deletion_overrides(
        merged: dict[str, Any], overlay_copy: dict[str, Any]
    ) -> None:
        """Apply explicit dict-key removals and empty-dict clears from a user overlay."""
        overlay_targets = overlay_copy.get("target_roots")
        if isinstance(overlay_targets, dict):
            if not overlay_targets:
                merged["target_roots"] = {}
            elif isinstance(merged.get("target_roots"), dict):
                for key, val in overlay_targets.items():
                    if val is None:
                        merged["target_roots"].pop(key, None)

        overlay_deploy_order = overlay_copy.get("deploy_order")
        if isinstance(overlay_deploy_order, dict) and "entry_mapping" in overlay_deploy_order:
            overlay_mapping = overlay_deploy_order["entry_mapping"]
            if isinstance(overlay_mapping, dict):
                merged.setdefault("deploy_order", {})["entry_mapping"] = copy.deepcopy(
                    overlay_mapping
                )

    @staticmethod
    def _apply_dict_deletion_deltas(
        delta: dict[str, Any],
        bundled_base: dict[str, Any],
        current_data: dict[str, Any],
    ) -> None:
        """Persist explicit deletions/clears for editable nested plugin dictionaries."""
        bundled_targets = bundled_base.get("target_roots")
        current_targets = current_data.get("target_roots")
        if (
            isinstance(bundled_targets, dict)
            and isinstance(current_targets, dict)
            and current_targets != bundled_targets
        ):
            if not current_targets:
                delta["target_roots"] = {}
            else:
                tr_delta: dict[str, Any] = {}
                for key in bundled_targets:
                    if key not in current_targets:
                        tr_delta[key] = None
                for key, curr_val in current_targets.items():
                    if key not in bundled_targets:
                        tr_delta[key] = copy.deepcopy(curr_val)
                    elif isinstance(bundled_targets[key], dict) and isinstance(curr_val, dict):
                        sub_delta = sparse_delta_diff(bundled_targets[key], curr_val)
                        if sub_delta:
                            tr_delta[key] = sub_delta
                    elif curr_val != bundled_targets[key]:
                        tr_delta[key] = copy.deepcopy(curr_val)
                if tr_delta:
                    delta["target_roots"] = tr_delta

        bundled_order = bundled_base.get("deploy_order")
        current_order = current_data.get("deploy_order")
        bundled_mapping = (
            bundled_order.get("entry_mapping") if isinstance(bundled_order, dict) else None
        )
        current_mapping = (
            current_order.get("entry_mapping") if isinstance(current_order, dict) else None
        )
        if (
            isinstance(bundled_mapping, dict)
            and isinstance(current_mapping, dict)
            and current_mapping != bundled_mapping
        ):
            delta.setdefault("deploy_order", {})["entry_mapping"] = copy.deepcopy(current_mapping)

    def merge_bundled_and_overlay(
        self, bundled: dict[str, Any], user_overlay: dict[str, Any]
    ) -> dict[str, Any]:
        overlay_copy = self._migrate_legacy_overlay_domains(user_overlay)
        bundled_base = self._with_synthesized_bundled_domains(bundled)
        merged = deep_merge(bundled_base, overlay_copy)
        self._apply_dict_deletion_overrides(merged, overlay_copy)
        if "archive_transform_overrides" in user_overlay:
            raw_overrides = user_overlay.get("archive_transform_overrides")
            merged["archive_transforms"] = apply_archive_transform_overrides(
                bundled.get("archive_transforms"),
                raw_overrides,
            )
            merged.pop("archive_transform_overrides", None)
        return merged

    def load_resolved_plugin_data(self, identifier: str) -> dict[str, Any] | None:
        """Load resolved game plugin configuration with user overlay merged.

        Deep merges user overlay over bundled defaults and applies ID-aware
        archive transform overrides when present.
        """
        with self._lock:
            bundled = self.load_bundled_raw(identifier, canonical_only=True)
            user_overlay = self.load_user_overlay_raw(identifier)

            if bundled is not None and user_overlay is not None:
                merged = self.merge_bundled_and_overlay(bundled, user_overlay)
                slug = _slugify(identifier)
                for domains, _warns in self._user_validation_warnings.values():
                    if slug in domains:
                        domains.update(
                            _slugify(value)
                            for key in ("domain_name", "game_id", "display_name")
                            if isinstance(value := bundled.get(key), str)
                        )
                return merged
            if bundled is not None:
                # A bundled directory name can differ from the domain used by saves.
                slug = _slugify(identifier)
                for domains in self._user_load_failures.values():
                    if slug in domains:
                        domains.update(
                            _slugify(value)
                            for key in ("domain_name", "game_id", "display_name")
                            if isinstance(value := bundled.get(key), str)
                        )
                self._clear_validation_warnings_for_slug(slug)
                return bundled
            if user_overlay is not None:
                return user_overlay

            return None

    def _require_writable_overlay(self, slug: str) -> None:
        for path, domains in self._user_load_failures.items():
            if slug in domains:
                raise ValueError(f"Reload or reset the unreadable plugin overlay at {path}")

    def _retire_overlay_path(self, overlay_path: Path, slug: str) -> None:
        if not overlay_path.parent.resolve().is_relative_to(self.user_dir.resolve()):
            raise ValueError(f"Plugin overlay is outside the user directory: {overlay_path}")
        overlay_path.unlink(missing_ok=True)
        self._user_load_failures.pop(overlay_path, None)
        self._user_load_errors.pop(overlay_path, None)
        self._user_validation_warnings.pop(overlay_path, None)
        parent_dir = overlay_path.parent
        if parent_dir != self.user_dir:
            try:
                parent_dir.rmdir()
            except OSError as exc:
                logger.debug("Overlay directory retained: %s", exc)
        self._user_index_cache = None

    def save_plugin_overlay(
        self,
        domain_name: str,
        current_data: dict[str, Any],
        *,
        force_replace: bool = False,
    ) -> Path:
        """Save user modifications as a sparse delta diff against bundled defaults."""
        if self.read_only:
            raise PermissionError("read-only plugins")
        with self._lock:
            domain_slug = _slugify(domain_name)
            if not domain_slug:
                raise ValueError("Plugin domain must include a valid filename character")
            if not force_replace:
                self._require_writable_overlay(domain_slug)
                # Check overlays even when this loader has not loaded the domain yet.
                self.load_user_overlay_raw(domain_name)
                self._require_writable_overlay(domain_slug)
            bundled = self.load_bundled_raw(domain_name, canonical_only=True)

            if bundled is not None:
                bundled_base = self._with_synthesized_bundled_domains(bundled)
                delta = sparse_delta_diff(bundled_base, current_data)
                delta.pop("thunderstore_community", None)
                delta.pop("archive_transforms", None)
                delta.pop("archive_transform_overrides", None)
                transform_overrides = compute_archive_transform_overrides(
                    bundled.get("archive_transforms"),
                    current_data.get("archive_transforms"),
                )
                if transform_overrides:
                    delta["archive_transform_overrides"] = transform_overrides
                delta = clean_empty_structures(delta)
                self._apply_dict_deletion_deltas(delta, bundled_base, current_data)
            else:
                # Custom game with no bundled defaults: write full configuration
                delta = {k: v for k, v in current_data.items() if k != "thunderstore_community"}

            existing_overlays = self._find_all_user_game_yamls(domain_slug)
            target_file = self.user_dir / f"{domain_slug}.yaml"
            atomic_write_yaml(target_file, delta, lock=self._lock)
            self._user_load_failures.pop(target_file, None)
            self._user_load_errors.pop(target_file, None)
            self._user_validation_warnings.pop(target_file, None)
            self._clear_validation_warnings_for_slug(domain_slug)
            for old_path in existing_overlays:
                if old_path != target_file:
                    try:
                        self._retire_overlay_path(old_path, domain_slug)
                    except (OSError, ValueError) as exc:
                        logger.warning("Could not retire superseded overlay %s: %s", old_path, exc)
            self._user_index_cache = None
            return target_file

    def reset_plugin_to_default(self, identifier: str) -> bool:
        """Reset a game plugin by deleting all matching user override files."""
        if self.read_only:
            raise PermissionError("read-only plugins")
        with self._lock:
            user_yamls = self._find_all_user_game_yamls(identifier)
            slug = _slugify(identifier)
            if not user_yamls:
                for path in list(self._user_load_failures):
                    if slug in self._user_load_failures[path] and not os.path.lexists(path):
                        del self._user_load_failures[path]
                        self._user_load_errors.pop(path, None)
                self._clear_validation_warnings_for_slug(slug)
                return False

            user_dir_resolved = self.user_dir.resolve()
            for user_yaml in user_yamls:
                if not user_yaml.parent.resolve().is_relative_to(user_dir_resolved):
                    raise ValueError(f"Plugin overlay is outside the user directory: {user_yaml}")
            for user_yaml in user_yamls:
                self._retire_overlay_path(user_yaml, slug)
            self._clear_validation_warnings_for_slug(slug)
            return True

    @contextmanager
    def removing_plugin_overlay(
        self, identifiers: tuple[str, ...], *, move_overlay: Callable[[Path], None] | None = None
    ) -> Iterator[OverlayRemovalState]:
        """Hide all matching user overlays and restore originals if removal fails."""
        if self.read_only:
            raise PermissionError("read-only plugins")
        with self._lock:
            user_yamls: list[Path] = []
            seen: set[Path] = set()
            for key in identifiers:
                if not key:
                    continue
                for path in self._find_all_user_game_yamls(key):
                    if path not in seen:
                        seen.add(path)
                        user_yamls.append(path)
            user_dir_resolved = self.user_dir.resolve()
            for user_yaml in user_yamls:
                if not user_yaml.parent.resolve().is_relative_to(user_dir_resolved):
                    raise ValueError(f"Plugin overlay is outside the user directory: {user_yaml}")
            backups: list[tuple[Path, Path, Path]] = []
            if user_yamls and move_overlay is not None:
                for user_yaml in user_yamls:
                    move_overlay(user_yaml)
            elif user_yamls:
                try:
                    for user_yaml in user_yamls:
                        backup_dir = Path(
                            tempfile.mkdtemp(dir=user_yaml.parent, prefix=".dmm-removal-")
                        )
                        backup = backup_dir / "overlay"
                        try:
                            user_yaml.rename(backup)
                        except Exception:
                            try:
                                backup_dir.rmdir()
                            except OSError as exc:
                                logger.warning(
                                    "Game configuration backup retained at %s: %s", backup_dir, exc
                                )
                            raise
                        backups.append((user_yaml, backup_dir, backup))
                except Exception:
                    for orig, bdir, bfile in reversed(backups):
                        try:
                            bfile.rename(orig)
                        except OSError as exc:
                            logger.exception(
                                "Failed to restore game configuration overlay %s from %s: %s",
                                orig,
                                bfile,
                                exc,
                            )
                        try:
                            bdir.rmdir()
                        except OSError as exc:
                            logger.warning(
                                "Game configuration backup retained at %s: %s", bdir, exc
                            )
                    raise

        if not user_yamls:
            yield OverlayRemovalState(deleted=False)
            return
        if not backups:
            # The caller owns the backup lifetime and rollback.
            yield OverlayRemovalState(deleted=True)
            with self._lock:
                for user_yaml in user_yamls:
                    self._user_load_failures.pop(user_yaml, None)
                    self._user_load_errors.pop(user_yaml, None)
                    self._user_validation_warnings.pop(user_yaml, None)
                self._user_index_cache = None
            return

        state = OverlayRemovalState(deleted=True)
        removed = False
        try:
            yield state
            removed = True
        finally:
            with self._lock:
                if not removed:
                    for user_yaml, backup_dir, backup in reversed(backups):
                        try:
                            backup.rename(user_yaml)
                        except OSError as exc:
                            logger.exception(
                                "Failed to restore game configuration overlay %s from %s: %s",
                                user_yaml,
                                backup,
                                exc,
                            )
                        try:
                            backup_dir.rmdir()
                        except OSError as exc:
                            logger.warning(
                                "Game configuration backup retained at %s: %s", backup_dir, exc
                            )
                else:
                    for user_yaml, backup_dir, backup in backups:
                        self._user_load_failures.pop(user_yaml, None)
                        self._user_load_errors.pop(user_yaml, None)
                        self._user_validation_warnings.pop(user_yaml, None)
                        try:
                            backup.unlink()
                        except OSError as exc:
                            state.cleanup_complete = False
                            logger.warning(
                                "Could not remove game configuration backup at %s: %s", backup, exc
                            )
                        try:
                            backup_dir.rmdir()
                        except OSError as exc:
                            state.cleanup_complete = False
                            logger.warning(
                                "Game configuration backup retained at %s: %s", backup_dir, exc
                            )
                        if user_yaml.parent != self.user_dir:
                            try:
                                user_yaml.parent.rmdir()
                            except OSError as exc:
                                logger.debug("Overlay directory retained: %s", exc)
                    self._user_index_cache = None

    def discover_bundled_domain_names(self) -> list[str]:
        """Discover all bundled plugin directory names."""
        index = _get_default_bundled_index(self.bundled_dir)
        if index is not None:
            return list(index["domains"])
        with self._lock:
            domains: set[str] = set()
            if self.bundled_dir.is_dir():
                for sub in self.bundled_dir.iterdir():
                    if sub.is_dir() and (sub / "game.yaml").is_file():
                        domains.add(sub.name)
            return sorted(domains)

    def discover_user_domain_names(self) -> list[str]:
        """Discover all user overlay domain names without scanning bundled presets."""
        with self._lock:
            domains: set[str] = set()
            if self.user_dir.is_dir():
                for item in self.user_dir.iterdir():
                    if item.is_file() and item.suffix in (".yaml", ".yml"):
                        domains.add(item.stem)
                    elif item.is_dir() and (item / "game.yaml").is_file():
                        domains.add(item.name)
            return sorted(domains)

    def discover_all_domain_names(self) -> list[str]:
        """Discover all unique domain names available across bundled and user directories."""
        domains = set(self.discover_bundled_domain_names())
        domains.update(self.discover_user_domain_names())
        return sorted(domains)
