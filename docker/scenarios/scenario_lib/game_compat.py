"""Headless offline game-configuration compatibility verification harness.

Runs end-to-end compatibility checks for bundled game plugins inside an isolated
temporary workspace (designed for Docker RAM tmpfs + --network none):
  1. Synthetic Steam library, Proton prefix, and native XDG environment seeding
  2. Portable path & target-root resolution verification
  3. Real ZIP extraction, archive transform evaluation, idempotency, and guard clauses
  4. Real staging/deployment (same-FS hardlink + cross-FS fallback) and clean undeploy
  5. Tool preset discovery & ignored-binary filtering
  6. Proxy DLL override probe detection against an initialized Proton prefix
  7. Troubleshooting graph integrity check
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import tarfile
import tempfile
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from dunamodmanager.core.archive import extract_archive
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.paths import resolve_portable_path
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    HardlinkStrategy,
    IgnoreStrategy,
    SymlinkStrategy,
)
from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
from dunamodmanager.core.services.proton.detector import ProxyDllDetector
from dunamodmanager.core.services.proton.environment import ProtonEnvironmentService
from dunamodmanager.core.services.proton.registry import ProtonPrefixRegService
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
from dunamodmanager.core.services.steam.vdf import SteamVdfService
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService
from dunamodmanager.core.staging import disable_mod, stage_mod
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine

DEFAULT_CATALOG_DIR = Path(__file__).resolve().parent.parent / "catalogs" / "game_compat"


@dataclass
class CheckOutcome:
    """Single check outcome within a game compatibility verification run."""

    name: str
    category: str
    passed: bool
    details: str = ""
    errors: list[str] = field(default_factory=list)
    xfail_reason: str | None = None

    @property
    def is_xfail(self) -> bool:
        return not self.passed and bool(self.xfail_reason)


@dataclass
class GameCompatReport:
    """Aggregated verification report for one game plugin."""

    domain: str
    display_name: str
    passed: bool
    checks: list[CheckOutcome] = field(default_factory=list)

    @property
    def failed_checks(self) -> list[CheckOutcome]:
        return [c for c in self.checks if not c.passed and not c.is_xfail]

    @property
    def xfail_checks(self) -> list[CheckOutcome]:
        return [c for c in self.checks if c.is_xfail]

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "display_name": self.display_name,
            "passed": self.passed,
            "total_checks": len(self.checks),
            "failed_count": len(self.failed_checks),
            "xfail_count": len(self.xfail_checks),
            "checks": [asdict(c) for c in self.checks],
        }


def load_compat_catalog(catalog_path: Path = DEFAULT_CATALOG_DIR) -> dict[str, Any]:
    """Load the declarative game compatibility catalog from a directory of per-game YAMLs or a file.

    Directory layout:
      - `_common.yaml` (optional): defines `common_cases` applied to every game.
      - `<domain>.yaml`: defines per-game `cases`, `tool_checks`, and `proxy_probe_checks`.
    """
    if catalog_path.is_dir():
        common_cases: list[dict[str, Any]] = []
        games: dict[str, dict[str, Any]] = {}

        common_file = catalog_path / "_common.yaml"
        if common_file.is_file():
            raw_common = yaml.safe_load(common_file.read_text(encoding="utf-8"))
            if not isinstance(raw_common, dict):
                raise ValueError(f"Invalid common compatibility catalog: {common_file}")
            common_cases = list(raw_common.get("common_cases") or [])

        for yaml_file in sorted(catalog_path.glob("*.yaml")):
            if yaml_file.name.startswith("_"):
                continue
            raw_game = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
            if not isinstance(raw_game, dict):
                raise ValueError(f"Invalid per-game compatibility catalog: {yaml_file}")
            domain = str(raw_game.get("domain") or yaml_file.stem).strip().lower()
            games[domain] = raw_game

        return {
            "schema_version": 1,
            "common_cases": common_cases,
            "games": games,
        }

    raw = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid compatibility catalog format: {catalog_path}")
    return raw


def _write_synthetic_archive(
    archive_path: Path,
    files: list[str] | dict[str, str],
    *,
    archive_format: str = "zip",
    symlinks: dict[str, str] | None = None,
    empty_dirs: list[str] | None = None,
) -> None:
    """Create a real ZIP or TAR.GZ archive containing the specified files, dirs, and symlinks."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    file_items: list[tuple[str, bytes]] = []
    if isinstance(files, dict):
        for rel_path, content in files.items():
            file_items.append((rel_path, content.encode("utf-8")))
    else:
        for rel_path in files:
            file_items.append((rel_path, f"synthetic payload for {rel_path}\n".encode("utf-8")))

    if archive_format == "tar.gz":
        with tarfile.open(archive_path, "w:gz") as tf:
            for d in empty_dirs or []:
                info = tarfile.TarInfo(d.rstrip("/") + "/")
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            for rel_path, data in file_items:
                info = tarfile.TarInfo(rel_path)
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))
            for link_path, target in (symlinks or {}).items():
                info = tarfile.TarInfo(link_path)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tf.addfile(info)
        return

    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for d in empty_dirs or []:
            zf.writestr(d.rstrip("/") + "/", "")
        for rel_path, data in file_items:
            zf.writestr(rel_path, data)
        for link_path, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(link_path)
            info.create_system = 3  # Unix
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, target)


def _seed_fake_game_env(
    plugin: BaseGamePlugin,
    root: Path,
) -> dict[str, Path]:
    """Seed an isolated Steam library, game dir, Proton prefix, and VDFs for a plugin."""
    steam_root = root / "Steam"
    steamapps = steam_root / "steamapps"
    app_id = str(plugin.steam_app_id or "999999")
    installdir = plugin.display_name.replace(":", "").strip() or plugin.domain_name
    game_dir = steamapps / "common" / installdir
    prefix_dir = steamapps / "compatdata" / app_id / "pfx"
    user_dir = prefix_dir / "drive_c" / "users" / "steamuser"

    game_dir.mkdir(parents=True, exist_ok=True)
    (prefix_dir / "drive_c" / "windows" / "system32").mkdir(parents=True, exist_ok=True)
    (user_dir / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
    (user_dir / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)
    (user_dir / "AppData" / "LocalLow").mkdir(parents=True, exist_ok=True)
    (user_dir / "Documents").mkdir(parents=True, exist_ok=True)
    (prefix_dir / "drive_c" / "ProgramData").mkdir(parents=True, exist_ok=True)
    (prefix_dir / "user.reg").write_text(
        "WINE REGISTRY Version 2\n\n[Software\\\\Wine\\\\DllOverrides] 1700000000\n",
        encoding="utf-8",
    )
    (steamapps / "compatdata" / app_id / "version").write_text(
        "Proton Experimental\n", encoding="utf-8"
    )

    # Seed primary executable so Windows/Proton detection works
    exe_names = list(plugin.exe_names or [f"{plugin.domain_name}.exe"])
    primary_exe = next((e for e in exe_names if e.lower().endswith(".exe")), exe_names[0])
    exe_path = game_dir / primary_exe
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    exe_path.write_bytes(b"MZ" + b"\x00" * 62)

    # Write libraryfolders.vdf and appmanifest_<id>.acf
    (steamapps / "libraryfolders.vdf").write_text(
        f""""libraryfolders"
{{
    "0"
    {{
        "path"          "{steam_root.as_posix()}"
        "apps"
        {{
            "{app_id}"  "1000000000"
        }}
    }}
}}
""",
        encoding="utf-8",
    )
    (steamapps / f"appmanifest_{app_id}.acf").write_text(
        f""""AppState"
{{
    "appid"       "{app_id}"
    "name"        "{plugin.display_name}"
    "StateFlags"  "4"
    "installdir"  "{installdir}"
}}
""",
        encoding="utf-8",
    )

    return {
        "steam_root": steam_root,
        "game_dir": game_dir,
        "prefix_dir": prefix_dir,
    }


def _snapshot_tree(base: Path) -> set[str]:
    """Return relative POSIX paths of all files/symlinks under base."""
    if not base.exists():
        return set()
    found: set[str] = set()
    for dirpath, _dirnames, filenames in os.walk(base):
        dp = Path(dirpath)
        for fname in filenames:
            full = dp / fname
            found.add(full.relative_to(base).as_posix())
    return found


def _strategy_name(strategy: Any) -> str:
    if isinstance(strategy, CopyStrategy):
        return "copy"
    if isinstance(strategy, SymlinkStrategy):
        return "symlink"
    if isinstance(strategy, HardlinkStrategy):
        return "hardlink"
    if isinstance(strategy, IgnoreStrategy):
        return "ignore"
    return type(strategy).__name__.lower()


def _resolve_target_root_dirs(
    plugin: BaseGamePlugin,
    game_dir: Path,
    prefix_dir: Path,
) -> dict[str, Path]:
    """Resolve all declared named target_roots to concrete directories."""
    resolved_roots: dict[str, Path] = {}
    for root_id, target in (plugin.target_roots or {}).items():
        raw_path = (
            getattr(target, "proton_path", None)
            or getattr(target, "path", None)
            or getattr(target, "native_path", None)
        )
        if not raw_path:
            continue
        resolved = resolve_portable_path(raw_path, prefix_dir=prefix_dir, deployment_root=game_dir)
        if resolved is not None:
            resolved_roots[root_id] = resolved
    return resolved_roots


def _format_deployed_path(
    path: Path,
    game_dir: Path,
    target_root_dirs: dict[str, Path],
) -> str:
    """Format a deployed Path relative to game_dir or as '<target_root_id>:<rel_path>'."""
    try:
        return path.relative_to(game_dir).as_posix()
    except ValueError:
        pass
    resolved_game = game_dir.resolve()
    try:
        return path.resolve().relative_to(resolved_game).as_posix()
    except ValueError:
        pass
    for root_id, root_dir in target_root_dirs.items():
        for base in (root_dir, root_dir.resolve()):
            try:
                return f"{root_id}:{path.relative_to(base).as_posix()}"
            except ValueError:
                pass
    return path.as_posix()


def _check_portable_paths(
    plugin: BaseGamePlugin,
    game_dir: Path,
    prefix_dir: Path,
) -> CheckOutcome:
    """Verify target_roots, game_log_dirs, and mod_log_dirs resolve cleanly."""
    errors: list[str] = []

    for root_id, target in (plugin.target_roots or {}).items():
        for attr in ("path", "proton_path", "native_path"):
            raw_path = getattr(target, attr, None)
            if raw_path:
                resolved = resolve_portable_path(
                    raw_path, prefix_dir=prefix_dir, deployment_root=game_dir
                )
                if resolved is None:
                    errors.append(
                        f"target_roots[{root_id!r}].{attr}={raw_path!r} failed to resolve"
                    )

    for label, paths in (
        ("game_log_dirs", plugin.game_log_dirs or []),
        ("mod_log_dirs", plugin.mod_log_dirs or []),
    ):
        for raw_path in paths:
            resolved = resolve_portable_path(
                raw_path, prefix_dir=prefix_dir, deployment_root=game_dir
            )
            if resolved is None:
                errors.append(f"{label} entry {raw_path!r} failed to resolve")

    return CheckOutcome(
        name="portable_paths",
        category="environment",
        passed=not errors,
        details=(
            f"Checked {len(plugin.target_roots or {})} target roots, "
            f"{len(plugin.game_log_dirs or [])} game log dirs, "
            f"{len(plugin.mod_log_dirs or [])} mod log dirs"
        ),
        errors=errors,
    )


def _run_mod_case(
    plugin: BaseGamePlugin,
    case: dict[str, Any],
    work_root: Path,
    game_dir: Path,
    prefix_dir: Path,
    secondary_game_dir: Path | None,
    db: DatabaseManager,
) -> CheckOutcome:
    """Execute one positive or guard-clause mod package case end-to-end."""
    case_id = str(case["id"])
    kind = str(case.get("kind", "deploy"))
    files = case.get("files", [])
    archive_format = str(case.get("archive_format", "zip"))
    default_ext = ".tar.gz" if archive_format == "tar.gz" else ".zip"
    mod_title = str(case.get("mod_title", "SampleMod"))
    archive_name = str(case.get("archive_name", f"{case_id}{default_ext}"))
    xfail_reason = case.get("xfail_reason")
    errors: list[str] = []

    case_dir = work_root / f"case_{case_id}_{uuid.uuid4().hex[:6]}"
    case_dir.mkdir(parents=True, exist_ok=True)
    zip_path = case_dir / archive_name
    mod_uid = str(uuid.uuid4())
    staging_dir = case_dir / f"staged_mod_{mod_uid}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    _write_synthetic_archive(
        zip_path,
        files,
        archive_format=archive_format,
        symlinks=case.get("symlinks"),
        empty_dirs=case.get("empty_dirs"),
    )

    # 1. Extraction (including Zip Slip / Tar symlink rejection guards)
    if kind in ("guard_reject_extract", "guard_no_symlinks"):
        rejected = False
        try:
            extract_archive(zip_path, staging_dir)
        except Exception:
            rejected = True
        if kind == "guard_reject_extract" and not rejected:
            errors.append("Expected extraction to reject malicious archive, but it succeeded")
        escaped = case_dir.parent / "escaped_evil.txt"
        if escaped.exists():
            errors.append(f"Traversal member escaped to {escaped}")
        # Verify zero symlinks exist inside staging_dir
        for root_p, dirnames, filenames in os.walk(staging_dir):
            for name in dirnames + filenames:
                p = Path(root_p) / name
                if p.is_symlink():
                    errors.append(f"Symlink materialized in staging: {p} -> {os.readlink(p)}")
        return CheckOutcome(
            name=case_id,
            category=kind,
            passed=not errors,
            details=str(case.get("description", "")),
            errors=errors,
            xfail_reason=xfail_reason,
        )

    try:
        extract_archive(zip_path, staging_dir)
    except Exception as exc:
        return CheckOutcome(
            name=case_id,
            category=kind,
            passed=False,
            details=str(case.get("description", "")),
            errors=[f"Unexpected extraction failure: {exc}"],
            xfail_reason=xfail_reason,
        )

    (staging_dir / ".dmm_staged").write_text(archive_name, encoding="utf-8")

    # 1b. Non-FOMOD manual-variant / multi-option selection workflow
    if kind == "manual_variant":
        recipe_svc = StagingRecipeService(db)
        target_root_dirs = _resolve_target_root_dirs(plugin, game_dir, prefix_dir)
        baseline_files = _snapshot_tree(game_dir)
        target_baselines = {rid: _snapshot_tree(rdir) for rid, rdir in target_root_dirs.items()}

        # Verify raw extraction is NOT auto-transformed or blindly deployed
        raw_recipe = ArchiveTransformEngine(db).evaluate_transforms(
            staging_dir, plugin, mod_uid, mod_title, file_name=archive_name
        )
        if raw_recipe is not None:
            errors.append(
                "Multi-variant archive should not auto-transform, "
                f"got {raw_recipe.auto_transform_id!r}"
            )
        raw_deployed = stage_mod(staging_dir, game_dir, plugin=plugin, clear_conflict_cache=False)
        if raw_deployed:
            errors.append(f"Raw multi-variant archive deployed without selection: {raw_deployed}")
            disable_mod(
                staging_dir,
                game_dir,
                plugin=plugin,
                clear_conflict_cache=False,
                redeploy_fallbacks=False,
            )

        detected = sorted(
            recipe_svc.detect_variant_folders(staging_dir, game_id=plugin.domain_name)
        )
        if "expected_detected_variants" in case:
            exp_variants = sorted(case["expected_detected_variants"])
            if detected != exp_variants:
                errors.append(
                    f"detect_variant_folders mismatch: expected={exp_variants}, got={detected}"
                )

        # Execute each user selection step (including switching from Option A to Option B)
        for step_idx, step in enumerate(case.get("variant_steps", [])):
            # Cleanly re-extract pristine archive into staging (matching DMM recipe re-application)
            if step_idx > 0:
                disable_mod(
                    staging_dir,
                    game_dir,
                    plugin=plugin,
                    clear_conflict_cache=False,
                    redeploy_fallbacks=False,
                )
                shutil.rmtree(staging_dir)
                staging_dir.mkdir(parents=True, exist_ok=True)
                extract_archive(zip_path, staging_dir)
                (staging_dir / ".dmm_staged").write_text(archive_name, encoding="utf-8")

            root_sub = step.get("root_subfolder")
            folder_maps = dict(step.get("folder_mappings") or {})
            excluded = list(step.get("excluded_patterns") or [])
            user_recipe = StagingRecipe(
                game_id=plugin.domain_name,
                mod_uid=mod_uid,
                recipe_type=RecipeType.FOLDER_MAP if folder_maps else RecipeType.FILE_FILTER,
                root_subfolder=root_sub,
                folder_mappings=folder_maps,
                excluded_patterns=excluded,
            )
            try:
                recipe_svc.apply_recipe_to_staging(staging_dir, user_recipe, use_transaction=False)
            except Exception as exc:
                errors.append(f"variant_steps[{step_idx}] apply failed: {exc}")
                break

            deployed_paths = stage_mod(
                staging_dir, game_dir, plugin=plugin, clear_conflict_cache=False
            )
            deployed_rel = {
                _format_deployed_path(p, game_dir, target_root_dirs) for p in deployed_paths
            }
            exp_step = set(step.get("expected_deployed", []))
            if deployed_rel != exp_step:
                missing = sorted(exp_step - deployed_rel)
                extra = sorted(deployed_rel - exp_step)
                errors.append(
                    f"variant_steps[{step_idx}] deployed mismatch: "
                    f"missing={missing}, unexpected={extra}"
                )

        # Final cleanup and stray check across game_dir + target_roots
        disable_mod(
            staging_dir,
            game_dir,
            plugin=plugin,
            clear_conflict_cache=False,
            redeploy_fallbacks=False,
        )
        stray = sorted(_snapshot_tree(game_dir) - baseline_files)
        if stray:
            errors.append(f"Stray files left in game_dir after manual_variant cleanup: {stray}")
        for rid, rdir in target_root_dirs.items():
            target_stray = sorted(_snapshot_tree(rdir) - target_baselines[rid])
            if target_stray:
                errors.append(
                    f"Stray files left in target_root {rid!r} "
                    f"after manual_variant cleanup: {target_stray}"
                )

        return CheckOutcome(
            name=case_id,
            category=kind,
            passed=not errors,
            details=str(case.get("description", "")),
            errors=errors,
            xfail_reason=xfail_reason,
        )

    # 2. ArchiveTransformEngine preview & evaluation
    engine = ArchiveTransformEngine(db)
    preview = engine.preview_transforms(
        staging_dir,
        plugin,
        mod_uid=mod_uid,
        mod_title=mod_title,
        file_name=archive_name,
    )
    if "expected_skipped_reason" in case:
        exp_skip = case["expected_skipped_reason"]
        if preview.skipped_reason != exp_skip:
            errors.append(f"Expected skipped_reason={exp_skip!r}, got {preview.skipped_reason!r}")

    recipe = engine.evaluate_transforms(
        staging_dir,
        plugin,
        mod_uid,
        mod_title,
        file_name=archive_name,
    )
    actual_rule_id = recipe.auto_transform_id if recipe else None
    if "expected_rule_id" in case:
        exp_rule = case["expected_rule_id"]
        if actual_rule_id != exp_rule:
            errors.append(f"Expected transform rule {exp_rule!r}, got {actual_rule_id!r}")

    # 3. Apply recipe to staging & verify idempotency (no double-nesting)
    if recipe is not None:
        try:
            StagingRecipeService(db).apply_recipe_to_staging(
                staging_dir, recipe, use_transaction=False
            )
        except Exception as exc:
            return CheckOutcome(
                name=case_id,
                category=kind,
                passed=False,
                details=str(case.get("description", "")),
                errors=[f"apply_recipe_to_staging raised {type(exc).__name__}: {exc}"],
                xfail_reason=xfail_reason,
            )
        # Re-evaluating after transform must not re-match the same wrapping rule into double nesting
        re_recipe = engine.evaluate_transforms(
            staging_dir,
            plugin,
            mod_uid,
            mod_title,
            file_name=archive_name,
        )
        if re_recipe is not None and re_recipe.auto_transform_id == actual_rule_id:
            errors.append(
                f"Transform rule {actual_rule_id!r} is not idempotent: "
                "re-matched already transformed staging"
            )

    # 4. Issue / structure diagnostics
    if "expected_issues" in case:
        issues = plugin.check_mod_issues(staging_dir)
        exp_issues = case["expected_issues"]
        if "is_fomod" in exp_issues and bool(issues.get("is_fomod")) != bool(
            exp_issues["is_fomod"]
        ):
            errors.append(
                f"Expected is_fomod={exp_issues['is_fomod']}, got {issues.get('is_fomod')}"
            )
        if "has_nested_archives" in exp_issues and bool(issues.get("nested_archives")) != bool(
            exp_issues["has_nested_archives"]
        ):
            errors.append(
                f"Expected has_nested_archives={exp_issues['has_nested_archives']}, "
                f"got {issues.get('nested_archives')}"
            )
        if "has_unrecognized_items" in exp_issues and bool(
            issues.get("unrecognized_items")
        ) != bool(exp_issues["has_unrecognized_items"]):
            errors.append(
                f"Expected has_unrecognized_items={exp_issues['has_unrecognized_items']}, "
                f"got {issues.get('unrecognized_items')}"
            )
        if "has_deployable_files" in exp_issues and bool(
            issues.get("has_deployable_files")
        ) != bool(exp_issues["has_deployable_files"]):
            errors.append(
                f"Expected has_deployable_files={exp_issues['has_deployable_files']}, "
                f"got {issues.get('has_deployable_files')}"
            )

    # 5. Real deployment & teardown (same-FS, including named target_roots)
    target_root_dirs = _resolve_target_root_dirs(plugin, game_dir, prefix_dir)
    baseline_files = _snapshot_tree(game_dir)
    target_baselines = {rid: _snapshot_tree(rdir) for rid, rdir in target_root_dirs.items()}
    order_index = case.get("order_index")
    staging_before = _snapshot_tree(staging_dir)

    deployed_paths = stage_mod(
        staging_dir,
        game_dir,
        plugin=plugin,
        order_index=order_index,
        clear_conflict_cache=False,
    )
    deployed_rel = {_format_deployed_path(p, game_dir, target_root_dirs) for p in deployed_paths}

    if "expected_deployed" in case:
        exp_deployed = set(case["expected_deployed"])
        if deployed_rel != exp_deployed:
            missing = sorted(exp_deployed - deployed_rel)
            extra = sorted(deployed_rel - exp_deployed)
            errors.append(f"Deployed files mismatch: missing={missing}, unexpected={extra}")

    # Verify staging files were never renamed when order_index is used
    if order_index is not None:
        staging_after = {p for p in _snapshot_tree(staging_dir) if not p.startswith(".dmm_")}
        staging_orig = {p for p in staging_before if not p.startswith(".dmm_")}
        if staging_after != staging_orig:
            errors.append(
                "Staging files mutated during ordered deploy: "
                f"before={sorted(staging_orig)}, after={sorted(staging_after)}"
            )

    # Verify fallback strategy declarations
    for rel_path, expected_strat in (case.get("expected_fallback_strategies") or {}).items():
        actual_strat = _strategy_name(
            plugin.get_deployment_strategy(Path(rel_path), can_hardlink=False)
        )
        if actual_strat != expected_strat:
            errors.append(
                f"Fallback strategy for {rel_path!r}: "
                f"expected {expected_strat!r}, got {actual_strat!r}"
            )

    # Clean undeploy and verify zero stray files remain in game_dir or target_roots
    disable_mod(
        staging_dir,
        game_dir,
        plugin=plugin,
        clear_conflict_cache=False,
        redeploy_fallbacks=False,
    )
    after_disable_files = _snapshot_tree(game_dir)
    stray = sorted(after_disable_files - baseline_files)
    if stray:
        errors.append(f"Stray files left in game_dir after disable_mod: {stray}")
    for rid, rdir in target_root_dirs.items():
        target_stray = sorted(_snapshot_tree(rdir) - target_baselines[rid])
        if target_stray:
            errors.append(
                f"Stray files left in target_root {rid!r} after disable_mod: {target_stray}"
            )

    # 6. Cross-filesystem fallback deployment (when secondary mount is on a different device)
    if (
        secondary_game_dir is not None
        and kind == "deploy"
        and case.get("expected_fallback_strategies")
    ):
        sec_baseline = _snapshot_tree(secondary_game_dir)
        sec_deployed = stage_mod(
            staging_dir,
            secondary_game_dir,
            plugin=plugin,
            order_index=order_index,
            clear_conflict_cache=False,
        )
        sec_by_rel = {
            _format_deployed_path(p, secondary_game_dir, target_root_dirs): p for p in sec_deployed
        }
        for rel_path, expected_strat in (case.get("expected_fallback_strategies") or {}).items():
            dest = sec_by_rel.get(rel_path)
            if dest is None:
                continue
            if expected_strat == "symlink" and not dest.is_symlink():
                errors.append(
                    f"Cross-FS deploy expected symlink for {rel_path!r}, got regular file"
                )
            elif expected_strat == "copy" and dest.is_symlink():
                errors.append(f"Cross-FS deploy expected copy for {rel_path!r}, got symlink")

        disable_mod(
            staging_dir,
            secondary_game_dir,
            plugin=plugin,
            clear_conflict_cache=False,
            redeploy_fallbacks=False,
        )
        sec_stray = sorted(_snapshot_tree(secondary_game_dir) - sec_baseline)
        if sec_stray:
            errors.append(f"Stray files left in secondary_game_dir after disable_mod: {sec_stray}")

    return CheckOutcome(
        name=case_id,
        category=kind,
        passed=not errors,
        details=str(case.get("description", "")),
        errors=errors,
        xfail_reason=xfail_reason,
    )


def _check_tools(
    plugin: BaseGamePlugin,
    tool_spec: dict[str, Any],
    work_root: Path,
) -> CheckOutcome:
    """Verify ToolDiscoveryService discovers expected tools and ignores blacklisted binaries."""
    errors: list[str] = []
    loader = ToolConfigLoader(user_dir=work_root / "user_tools")
    discovery = ToolDiscoveryService(config_loader=loader)

    for entry in tool_spec.get("expected_detected_tools", []):
        tool_id = str(entry["id"])
        exe_rel = str(entry["exe_path"])
        probe_dir = work_root / f"tool_probe_{tool_id}"
        exe_file = probe_dir / exe_rel
        exe_file.parent.mkdir(parents=True, exist_ok=True)
        exe_file.write_bytes(b"MZ" + b"\x00" * 62)

        discovered = discovery.discover_tools_in_staging(
            plugin.domain_name,
            str(uuid.uuid4()),
            tool_id,
            probe_dir,
            has_deployable_files=False,
        )
        matched_exes = [Path(t.executable_path).as_posix() for t in discovered]
        if exe_rel not in matched_exes:
            errors.append(
                f"Expected exe {exe_rel!r} (tool {tool_id!r}) to be discovered, "
                f"got {matched_exes!r}"
            )

    for ignored_exe in tool_spec.get("expected_ignored_exes", []):
        probe_dir = work_root / f"tool_ignored_{uuid.uuid4().hex[:6]}"
        exe_file = probe_dir / ignored_exe
        exe_file.parent.mkdir(parents=True, exist_ok=True)
        exe_file.write_bytes(b"MZ" + b"\x00" * 62)
        discovered = discovery.discover_tools_in_staging(
            plugin.domain_name,
            str(uuid.uuid4()),
            ignored_exe,
            probe_dir,
            has_deployable_files=True,
        )
        if discovered:
            errors.append(
                f"Expected ignored executable {ignored_exe!r} to discover no tools, "
                f"got {[t.name for t in discovered]!r}"
            )

    return CheckOutcome(
        name="tool_presets_and_ignores",
        category="tools",
        passed=not errors,
        details=(
            f"Verified {len(tool_spec.get('expected_detected_tools', []))} tool presets and "
            f"{len(tool_spec.get('expected_ignored_exes', []))} ignored exes"
        ),
        errors=errors,
    )


def _check_proxy_overrides(
    plugin: BaseGamePlugin,
    probe_specs: list[dict[str, Any]],
    game_dir: Path,
    prefix_dir: Path,
) -> CheckOutcome:
    """Verify ProtonEnvironmentService detects proxy DLL probes against the fake prefix."""
    errors: list[str] = []
    plugin_copy = BaseGamePlugin.from_dict(plugin.to_dict())
    plugin_copy.deployment_root = game_dir

    created: list[Path] = []
    try:
        for spec in probe_specs:
            for rel_path in spec.get("files", []):
                target = game_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    target.write_bytes(b"MZ" + b"\x00" * 62)
                    created.append(target)

        env_svc = ProtonEnvironmentService(
            vdf_service=SteamVdfService(),
            reg_service=ProtonPrefixRegService(),
            detector=ProxyDllDetector(),
        )
        results = env_svc.evaluate_game_overrides(plugin_copy, prefix_dir=prefix_dir)
        by_id = {r.rule.id: r for r in results}

        for spec in probe_specs:
            rule_id = str(spec["rule_id"])
            res = by_id.get(rule_id)
            if res is None:
                errors.append(f"Proxy override rule {rule_id!r} not evaluated")
            elif not res.all_probes_present:
                errors.append(
                    f"Proxy override rule {rule_id!r} did not detect seeded probes "
                    f"(matched={res.matched_files})"
                )
    finally:
        for path in created:
            if path.exists():
                path.unlink()

    return CheckOutcome(
        name="proxy_override_probes",
        category="proton",
        passed=not errors,
        details=f"Verified {len(probe_specs)} proxy override probe rules",
        errors=errors,
    )


def _check_troubleshooting_graph(
    plugin: BaseGamePlugin,
    work_root: Path,
) -> CheckOutcome:
    """Verify bundled troubleshoot.yaml (or generic fallback) loads with a valid entry point."""
    errors: list[str] = []

    try:
        engine = TroubleshootingEngine(user_dir=work_root / "user_troubleshoot")
        wf = engine.load_config(plugin.domain_name)
        if not wf.steps:
            errors.append("Loaded troubleshooting workflow has no steps")
        elif wf.entry_point not in wf.steps:
            errors.append(f"Entry point {wf.entry_point!r} missing from workflow steps")
    except Exception as exc:
        errors.append(f"TroubleshootingEngine failed: {exc}")

    return CheckOutcome(
        name="troubleshooting_graph",
        category="troubleshooting",
        passed=not errors,
        details=f"Verified troubleshooting workflow for {plugin.domain_name}",
        errors=errors,
    )


def verify_game_config(
    domain: str,
    catalog: dict[str, Any],
    *,
    secondary_base: Path | None = None,
) -> GameCompatReport:
    """Run all headless compatibility checks for a single bundled game plugin."""
    plugin = plugin_registry.get_plugin(domain)
    checks: list[CheckOutcome] = []

    with tempfile.TemporaryDirectory(prefix=f"dmm-compat-{domain}-") as tmp_str:
        work_root = Path(tmp_str)
        env_paths = _seed_fake_game_env(plugin, work_root)
        game_dir = env_paths["game_dir"]
        prefix_dir = env_paths["prefix_dir"]

        # Optional cross-filesystem secondary game dir (e.g. /mnt/secondary_drive in Docker)
        secondary_game_dir: Path | None = None
        if secondary_base is not None and secondary_base.is_dir():
            try:
                if os.stat(secondary_base).st_dev != os.stat(work_root).st_dev:
                    sec_name = f"dmm_compat_{domain}_{uuid.uuid4().hex[:6]}"
                    secondary_game_dir = secondary_base / sec_name
                    secondary_game_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                secondary_game_dir = None

        plugin_bound = BaseGamePlugin.from_dict(plugin.to_dict())
        plugin_bound.deployment_root = game_dir

        db = DatabaseManager(work_root / "compat.db")
        try:
            checks.append(_check_portable_paths(plugin_bound, game_dir, prefix_dir))

            # Common guard-clause cases (applied to every game)
            for common_case in catalog.get("common_cases", []):
                checks.append(
                    _run_mod_case(
                        plugin_bound,
                        common_case,
                        work_root,
                        game_dir,
                        prefix_dir,
                        secondary_game_dir,
                        db,
                    )
                )

            game_spec = (catalog.get("games") or {}).get(domain, {})
            for case in game_spec.get("cases", []):
                checks.append(
                    _run_mod_case(
                        plugin_bound,
                        case,
                        work_root,
                        game_dir,
                        prefix_dir,
                        secondary_game_dir,
                        db,
                    )
                )

            if game_spec.get("tool_checks"):
                checks.append(_check_tools(plugin, game_spec["tool_checks"], work_root))

            if game_spec.get("proxy_probe_checks"):
                checks.append(
                    _check_proxy_overrides(
                        plugin, game_spec["proxy_probe_checks"], game_dir, prefix_dir
                    )
                )

            checks.append(_check_troubleshooting_graph(plugin, work_root))
        finally:
            db.close()
            if secondary_game_dir is not None and secondary_game_dir.exists():
                shutil.rmtree(secondary_game_dir, ignore_errors=True)

    return GameCompatReport(
        domain=plugin.domain_name,
        display_name=plugin.display_name,
        passed=all(c.passed or c.is_xfail for c in checks),
        checks=checks,
    )
