#!/usr/bin/env python3
"""CLI utility to seed, phase-shift, and reset scenario modlists for DMM testing.

Usage:
  python docker/scenarios/seed_modlist.py list
  python docker/scenarios/seed_modlist.py seed --scenario update_chains [--force]
  python docker/scenarios/seed_modlist.py seed --scenario stress [--count 100] [--force]
  python docker/scenarios/seed_modlist.py phase --set published
  python docker/scenarios/seed_modlist.py phase --set installed
  python docker/scenarios/seed_modlist.py reset [--scenario update_chains]
  python docker/scenarios/seed_modlist.py bisect --case culprit
"""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any

# Add project root and src to sys.path so scripts can run in standalone container or on host
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from docker.scenarios.scenario_lib.hooks import apply_scenario_hooks
from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from dunamodmanager.core.dev.catalog import (
    ScenarioCatalog,
    get_scenario_state,
    get_scenario_state_details,
    load_scenario_catalog,
    set_scenario_state,
)

logger = logging.getLogger("seed_modlist")

STRESS_GAME_DOMAIN = "dmm_stress"


def validate_catalog_identity(catalog: ScenarioCatalog) -> None:
    """Validate scenario inputs with the same identity contract as ingestion."""
    from dunamodmanager.core.models import ModSourceType, ProviderModReference
    from dunamodmanager.core.models.mod_identity import normalize_game_domain

    normalize_game_domain(catalog.game_domain)
    for mod in catalog.mods:
        ProviderModReference(catalog.game_domain, ModSourceType.NEXUS, str(mod.mod_id))


def repair_stress_catalog(path: Path) -> None:
    """Repair the legacy generated empty domain without changing installed identities."""
    from dunamodmanager.core.utils.atomic_io import atomic_write_json

    catalog = load_scenario_catalog(path)
    if not catalog.game_domain.strip():
        catalog.game_domain = STRESS_GAME_DOMAIN
        validate_catalog_identity(catalog)
        atomic_write_json(path, catalog.to_dict(), indent=2)
    else:
        validate_catalog_identity(catalog)


def check_container_environment() -> None:
    """Ensure execution is strictly inside Docker container to prevent host pollution."""
    if os.environ.get("DMM_DEV_CONTAINER") != "1" and os.environ.get("DMM_DEV_ALLOW_HOST") != "1":
        sys.stderr.write(
            "\n[FATAL] Host Environment Protection Guard:\n"
            "seed_modlist.py seeds and mutates mod installations and database records.\n"
            "It must only be executed inside the isolated Docker dev environment.\n\n"
            "Run via container CLI: ./docker/run.sh seed ... (or phase, bisect, reset)\n"
            "To override this check for sandboxed host testing, set DMM_DEV_ALLOW_HOST=1.\n\n"
        )
        sys.exit(1)


def resolve_catalog_path(
    scenario_arg: str, count: int = 100, force_regenerate: bool = False
) -> Path:
    """Resolve scenario name or explicit path to a catalog YAML/JSON file."""
    if scenario_arg == "stress":
        from dunamodmanager.core.utils.atomic_io import atomic_write_json

        cache_dir = Path.home() / ".cache" / "dmm-dev" / "scenarios" / "stress"
        cache_dir.mkdir(parents=True, exist_ok=True)
        stress_file = cache_dir / f"stress_{count}.json"
        if force_regenerate or not stress_file.exists():
            from docker.scenarios.scenario_lib.stress_generator import generate_stress_catalog

            cat = generate_stress_catalog(count=count, game_domain=STRESS_GAME_DOMAIN)
            validate_catalog_identity(cat)
            atomic_write_json(stress_file, cat.to_dict(), indent=2)
        else:
            repair_stress_catalog(stress_file)
        return stress_file.resolve()

    if scenario_arg in ("security", "threats"):
        from dunamodmanager.core.utils.atomic_io import atomic_write_json

        cache_dir = Path.home() / ".cache" / "dmm-dev" / "scenarios" / "security"
        cache_dir.mkdir(parents=True, exist_ok=True)
        threat_file = cache_dir / "threats.json"
        if force_regenerate or not threat_file.exists():
            from docker.scenarios.scenario_lib.threat_generator import generate_threat_catalog

            cat = generate_threat_catalog()
            validate_catalog_identity(cat)
            atomic_write_json(threat_file, cat.to_dict(), indent=2)
        return threat_file.resolve()

    p = Path(scenario_arg)
    if p.is_file():
        return p.resolve()

    catalogs_dir = Path(__file__).resolve().parent / "catalogs"
    candidate = catalogs_dir / f"{scenario_arg}.yaml"
    if candidate.is_file():
        return candidate.resolve()

    candidate_yml = catalogs_dir / f"{scenario_arg}.yml"
    if candidate_yml.is_file():
        return candidate_yml.resolve()

    candidate_json = catalogs_dir / f"{scenario_arg}.json"
    if candidate_json.is_file():
        return candidate_json.resolve()

    raise FileNotFoundError(
        f"Scenario catalog '{scenario_arg}' not found (checked: {p}, {candidate})"
    )


def cmd_list(args: argparse.Namespace) -> int:
    """List available scenario catalogs and current test state."""
    catalogs_dir = Path(__file__).resolve().parent / "catalogs"
    active_path, active_phase = get_scenario_state()
    details = get_scenario_state_details()
    status = details.get("status", "ready" if active_path else "none")

    print("=" * 60)
    print("DMM Scenario Modlists")
    print("=" * 60)
    if active_path:
        mark = " [PARTIAL - SEEDING INCOMPLETE]" if status == "partial" else ""
        print(f"Active Scenario: {active_path.name}{mark}")
        print(f"Active Phase:    {active_phase}")
        print(f"Active Status:   {status}")
        if status == "partial":
            if details.get("error"):
                print(f"  Error:         {details['error']}")
            installed_list = details.get("installed_mods", [])
            failed_list = details.get("failed_mods", [])
            if installed_list:
                installed_names = [
                    f"[{m.get('mod_id', '?')}] {m.get('name', 'Mod')}" for m in installed_list
                ]
                print(f"  Installed:     {', '.join(installed_names)}")
            if failed_list:
                failed_names = [
                    f"[{m.get('mod_id', '?')}] {m.get('name', 'Mod')} ({m.get('error', 'error')})"
                    for m in failed_list
                ]
                print(f"  Failed:        {', '.join(failed_names)}")
    else:
        print("Active Scenario: None")
        print(f"Active Phase:    {active_phase}")
    print("-" * 60)

    print("\nProcedural & Security Scenarios:")
    print(
        "  - stress:   High-scale realistic modlist simulation (configurable count, default: 100)"
    )
    print("  - security: Adversarial payloads (Zip Slip, zip bombs, SQLi, hostile markup)")

    if not catalogs_dir.exists():
        print(f"\nNo catalogs directory found at {catalogs_dir}")
        return 0

    catalogs = sorted(catalogs_dir.glob("*.yaml"))
    if not catalogs:
        print("\nNo file-based catalogs available.")
        return 0

    for cat_file in catalogs:
        try:
            cat = load_scenario_catalog(cat_file)
            is_active = active_path and active_path.resolve() == cat_file.resolve()
            mark = " [*]" if is_active else ""
            if is_active and status == "partial":
                mark = " [* PARTIAL]"
            print(f"\nScenario: {cat.scenario}{mark} ({cat_file.name})")
            print(f"  Game Domain: {cat.game_domain}")
            print(f"  Mods ({len(cat.mods)}):")
            for m in cat.mods:
                rev = m.get_revision("installed")
                print(f"    - [{m.mod_id}] {m.name} (v{rev.version})")
                if rev.summary:
                    print(f"      Summary: {rev.summary}")
        except Exception as e:
            print(f"\nScenario: {cat_file.stem} (Error loading: {e})")

    print("\n" + "=" * 60)
    return 0


def cmd_phase(args: argparse.Namespace) -> int:
    """Check or update active scenario phase."""
    active_path, current_phase = get_scenario_state()
    if not active_path:
        print("Error: No scenario is currently active. Run 'seed_modlist.py seed' first.")
        return 1

    details = get_scenario_state_details()
    status = details.get("status", "ready")
    if args.set:
        target_phase = args.set.lower()
        if target_phase not in ("installed", "published"):
            print(f"Error: Phase must be 'installed' or 'published' (got: {target_phase})")
            return 1
        set_scenario_state(
            active_path,
            phase=target_phase,
            status=status,
            error=details.get("error"),
            details=details,
        )
        print(f"Switched scenario '{active_path.name}' phase: {current_phase} -> {target_phase}")
        if status == "partial":
            print(f"Note: Scenario '{active_path.name}' remains in a PARTIAL state.")
        print("FakeNexusClient will now serve revisions corresponding to this phase.")
    else:
        print(f"Active Scenario: {active_path.name}")
        print(f"Current Phase:   {current_phase}")
        print(f"Current Status:  {status}")
        if status == "partial" and details.get("error"):
            print(f"Error Details:   {details['error']}")

    return 0


def cmd_seed(args: argparse.Namespace) -> int:
    """Build archives, install baseline mods, configure recipes, and apply hooks."""
    try:
        cat_path = resolve_catalog_path(
            args.scenario,
            count=getattr(args, "count", 100) or 100,
            force_regenerate=getattr(args, "force", False),
        )
        catalog = load_scenario_catalog(cat_path)
        validate_catalog_identity(catalog)
    except (OSError, ValueError) as exc:
        print(f"Error preparing scenario catalog: {exc}")
        return 1

    if catalog.scenario not in ("security_threats", "security", "threats"):
        return _seed_catalog(args, cat_path)

    from contextlib import ExitStack

    from scripts.test_display import headless_display

    with ExitStack() as stack:
        try:
            # Select the private backend before importing GTK or application consumers.
            stack.enter_context(headless_display())
            import gi

            gi.require_version("Gtk", "4.0")
            gi.require_version("Adw", "1")
            from gi.repository import Adw, Gdk, Gtk

            existing_display = Gdk.Display.get_default()
            if not Gtk.init_check() or Gdk.Display.get_default() is None:
                raise RuntimeError("GTK could not connect to the security oracle display")
            display = Gdk.Display.get_default()
            if existing_display is None and display is not None:
                # Close our connection before the server context is reaped. Embedded callers
                # retain ownership of any display that was already initialized.
                stack.callback(display.close)
            Adw.init()
        except (OSError, RuntimeError, ImportError, ValueError) as exc:
            print(f"Infrastructure error starting security oracle: {exc}")
            return 2
        return _seed_catalog(args, cat_path)


def _seed_catalog(args: argparse.Namespace, cat_path: Path) -> int:
    """Ingest a validated catalog with any required oracle infrastructure ready."""
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.dev import dev_harness
    from dunamodmanager.core.dev.archive_builder import build_catalog_archives
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.models.recipe import StagingRecipe
    from dunamodmanager.core.staging import get_mod_staging_dir

    count = getattr(args, "count", 100) or 100
    force_regen = getattr(args, "force", False)
    mod_ids = getattr(args, "mod_ids", None)
    selected_mod_ids = set(mod_ids) if mod_ids else None
    print(f"Loading scenario catalog: {cat_path}")
    catalog = load_scenario_catalog(cat_path)
    validate_catalog_identity(catalog)

    # Record previous scenario configuration to preserve if failure occurs before installation
    prev_active_game = config.active_game_id

    # 1. Validate and persist synthetic deployment root before installation
    from docker.scenarios.scenario_lib.provisioning import ensure_scenario_deployment_root

    print(f"Validating and provisioning deployment root for '{catalog.game_domain}'...")
    try:
        deployment_root = ensure_scenario_deployment_root(catalog)
        print(f"Deployment root ready: {deployment_root}")
    except Exception as e:
        print(f"Error provisioning deployment root: {e}")
        if prev_active_game != config.active_game_id:
            config.active_game_id = prev_active_game
            config.save_settings()
        return 1

    # 2. Build archives and prepare resources (Failure here preserves previous usable scenario)
    cache_base = Path.home() / ".cache" / "dmm-dev" / "scenarios" / catalog.scenario / "archives"
    is_threat_scenario = catalog.scenario in ("security_threats", "security", "threats")

    try:
        if is_threat_scenario:
            from docker.scenarios.scenario_lib.threat_generator import (
                build_threat_catalog_archives,
            )

            print(f"Building dedicated threat archives for '{catalog.scenario}'...")
            built_archives = build_threat_catalog_archives(
                catalog,
                base_cache_dir=cache_base,
                force=force_regen,
                selected_mod_ids=selected_mod_ids,
            )
        else:
            print(f"Building synthetic archives for '{catalog.scenario}'...")
            built_archives = build_catalog_archives(
                catalog,
                base_cache_dir=cache_base,
                force=force_regen,
                selected_mod_ids=selected_mod_ids,
            )
        print(f"Built {len(built_archives)} unique archive files in {cache_base}")

        # Ensure synthetic cover images exist in the archive cache
        images_dir = cache_base / "images"
        from dunamodmanager.core.dev.harness import _ensure_catalog_cover_images

        _ensure_catalog_cover_images(catalog, images_dir)

        db = DatabaseManager(config.db_path)
        manager = ModManager(db=db)
        download_dir = config.get_game_download_dir(catalog.game_domain)
        download_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"Error during scenario preparation before installation: {e}")
        # Failure after provisioning but before installation begins:
        # Preserve previous usable scenario by restoring previous active game
        if prev_active_game != config.active_game_id:
            config.active_game_id = prev_active_game
            config.save_settings()
        return 1

    target_phase = args.phase or "installed"

    if is_threat_scenario:
        from docker.scenarios.scenario_lib.threat_generator import (
            format_threat_verdicts_table,
            run_threat_scenario,
            verify_threat_catalog_fidelity,
        )

        print("Verifying threat fixture fidelity...")
        fidelity_results = verify_threat_catalog_fidelity(catalog, built_archives)
        fidelity_failed = [r for r in fidelity_results if not r.passed]
        if fidelity_failed:
            print(f"Error: {len(fidelity_failed)} threat fixtures failed fidelity inspection:")
            for f in fidelity_failed:
                print(f"  - [{f.mod_id}] {f.file_name}: {f.details}")
            if prev_active_game != config.active_game_id:
                config.active_game_id = prev_active_game
                config.save_settings()
            return 1
        print(f"Verified fidelity for all {len(fidelity_results)} threat fixtures.")

        print(f"\nExecuting threat scenario security evaluations for {catalog.game_domain}...")
        verdicts, all_passed = run_threat_scenario(
            catalog=catalog,
            built_archives=built_archives,
            manager=manager,
            db=db,
            download_dir=download_dir,
        )

        print("\n" + format_threat_verdicts_table(verdicts))

        dev_harness.set_override("fake_api", True)
        os.environ["DMM_DEV_SCENARIO_PHASE"] = target_phase

        if not all_passed:
            failed_cases = [v for v in verdicts if not v.passed]
            print(f"\n[FAILURE] {len(failed_cases)} threat case(s) failed evaluation:")
            for fc in failed_cases:
                details = fc.details or fc.actual_exception or ""
                print(f"  - [{fc.mod_id}] {fc.name}: {fc.verdict} ({details})")
            set_scenario_state(
                cat_path,
                phase=target_phase,
                status="partial",
                error=f"{len(failed_cases)} threat evaluation(s) failed",
                details={
                    "failed_threats": [fc.name for fc in failed_cases],
                    "game_domain": catalog.game_domain,
                },
            )
            return 1

        set_scenario_state(
            cat_path,
            phase=target_phase,
            status="ready",
            details={"game_domain": catalog.game_domain},
        )

        print("\n" + "=" * 60)
        print(f"Scenario '{catalog.scenario}' successfully seeded and verified!")
        print(f"Evaluated: {len(verdicts)} threat cases (all passed expected verdicts)")
        print(f"Current Phase: {target_phase}")
        print("Scenario ready for interactive GUI or headless test execution.")
        print("=" * 60)
        return 0

    print(f"\nInstalling baseline scenario mods for {catalog.game_domain}...")
    success_count = 0
    fail_count = 0
    installed_mods: list[dict[str, Any]] = []
    failed_mods: list[dict[str, Any]] = []
    installation_error: str | None = None

    for mod in catalog.mods:
        mod_uid = scenario_mod_uid(db, catalog.game_domain, mod.mod_id)
        rev = mod.get_revision("installed")
        for fid in mod.install:
            target_f = next((f for f in rev.files if f.file_id == fid), None)
            if not target_f:
                print(
                    f"Warning: File ID {fid} for mod {mod.mod_id} not found in revision 'installed'"
                )
                continue

            print(f"  -> Installing [{mod.mod_id}] {mod.name} (File: {target_f.file_name})...")
            archive_src = built_archives.get((mod.mod_id, fid))
            if not (archive_src and archive_src.is_file()):
                err_msg = f"Built archive for mod {mod.mod_id} file {fid} missing"
                print(f"  Error: {err_msg}")
                failed_mods.append(
                    {
                        "mod_id": mod.mod_id,
                        "mod_uid": mod_uid,
                        "name": mod.name,
                        "file_id": fid,
                        "file_name": target_f.file_name,
                        "error": err_msg,
                    }
                )
                fail_count += 1
                installation_error = err_msg
                continue

            try:
                dest_archive = download_dir / target_f.file_name
                shutil.copy2(archive_src, dest_archive)

                # Record file in database downloads and local files
                file_size = dest_archive.stat().st_size
                db.save_downloaded_archive(
                    game_id=catalog.game_domain,
                    mod_uid=mod_uid,
                    file_id=str(fid),
                    file_name=target_f.file_name,
                    file_size=file_size,
                    md5_hash="",
                    status="Completed",
                )
                db.save_local_file(
                    game_id=catalog.game_domain,
                    mod_uid=mod_uid,
                    file_name=target_f.file_name,
                    status="Downloaded",
                )

                # Save mod metadata
                db.save_mod_metadata(
                    catalog.game_domain,
                    mod_uid,
                    {
                        "name": mod.name,
                        "author": rev.author or mod.author,
                        "version": rev.version,
                        "summary": rev.summary or mod.name,
                        "description": rev.description or rev.summary or mod.name,
                        "picture_url": rev.picture_url,
                    },
                )

                # Save requirements if defined
                if rev.requirements:
                    db.save_mod_requirements(
                        catalog.game_domain,
                        mod_uid,
                        [
                            {
                                "req_mod_uid": scenario_mod_uid(db, catalog.game_domain, r.mod_id),
                                "req_mod_name": r.mod_name,
                                "notes": r.notes,
                                "url": r.url,
                                "is_external": r.is_external,
                            }
                            for r in rev.requirements
                        ],
                    )

                # Save recipe if defined on mod
                mod_recipe_dict = mod.get_recipe_for_file(fid)
                recipe: StagingRecipe | None = None
                if mod_recipe_dict:
                    recipe_dict = dict(mod_recipe_dict)
                    recipe_dict.setdefault("game_id", catalog.game_domain)
                    is_multi = len(mod.install) > 1 or (bool(mod.recipes) and fid in mod.recipes)
                    recipe_dict["mod_uid"] = mod_uid
                    recipe_dict["variant_key"] = (
                        StagingRecipe.make_variant_key(mod.name, target_f.file_name)
                        if is_multi
                        else ""
                    )
                    recipe_dict.setdefault("source_archive_name", target_f.file_name)
                    recipe = StagingRecipe.from_dict(recipe_dict)
                    if hasattr(manager, "save_staging_recipe"):
                        manager.save_staging_recipe(recipe)

                # Stage mod (applies any saved staging recipe during staging)
                manager.stage_mod(
                    game_name=catalog.game_domain,
                    mod_uid=mod_uid,
                    title=mod.name,
                    file_name=target_f.file_name,
                )

                # Apply recipe customization only if the manager did not save it before staging
                if (
                    mod_recipe_dict
                    and recipe is not None
                    and not hasattr(manager, "save_staging_recipe")
                ):
                    staging_dir = get_mod_staging_dir(
                        catalog.game_domain, mod_uid, mod.name, file_name=target_f.file_name
                    )
                    if hasattr(manager, "apply_recipe_to_staging"):
                        manager.apply_recipe_to_staging(staging_dir, recipe)

                # Enable mod
                manager.enable_mod(
                    game_name=catalog.game_domain,
                    mod_uid=mod_uid,
                    title=mod.name,
                    file_name=target_f.file_name,
                )

                success_count += 1
                installed_mods.append(
                    {
                        "mod_id": mod.mod_id,
                        "mod_uid": mod_uid,
                        "name": mod.name,
                        "file_id": fid,
                        "file_name": target_f.file_name,
                    }
                )
            except Exception as e:
                err_msg = f"Failed installing mod [{mod.mod_id}] {mod.name}: {e}"
                print(f"  Error: {err_msg}")
                failed_mods.append(
                    {
                        "mod_id": mod.mod_id,
                        "mod_uid": mod_uid,
                        "name": mod.name,
                        "file_id": fid,
                        "file_name": target_f.file_name,
                        "error": str(e),
                    }
                )
                fail_count += 1
                installation_error = err_msg

    # Apply scenario hooks only if mod installations had no failures
    if catalog.hooks and fail_count == 0:
        try:
            print(f"\nApplying {len(catalog.hooks)} scenario post-seed hooks...")
            apply_scenario_hooks(db, catalog.game_domain, catalog.hooks)
        except Exception as e:
            err_msg = f"Scenario post-seed hooks failed: {e}"
            print(f"  Error: {err_msg}")
            installation_error = err_msg
            fail_count += 1

    if catalog.scenario == "stress" and fail_count == 0:
        try:
            from docker.scenarios.scenario_lib.stress_generator import (
                seed_realistic_activity_events,
            )

            act_count = max(count // 2, 50)
            print(f"Seeding {act_count} realistic upstream activity feed records...")
            seed_realistic_activity_events(
                db, count=act_count, game_domain=catalog.game_domain, catalog=catalog
            )
        except Exception as e:
            err_msg = f"Stress activity seeding failed: {e}"
            print(f"  Error: {err_msg}")
            installation_error = err_msg
            fail_count += 1

    dev_harness.set_override("fake_api", True)
    os.environ["DMM_DEV_SCENARIO_PHASE"] = target_phase

    if fail_count > 0 or installation_error:
        # Installation begun but failed: leave clearly identified, recoverable partial state
        error_summary = installation_error or f"{fail_count} mod installation(s) failed"
        set_scenario_state(
            cat_path,
            phase=target_phase,
            status="partial",
            error=error_summary,
            details={
                "installed_mods": installed_mods,
                "failed_mods": failed_mods,
                "game_domain": catalog.game_domain,
            },
        )
        print("\n" + "=" * 60)
        print(f"[FAILURE] Scenario '{catalog.scenario}' seeding failed after installation began!")
        print(f"Installed: {success_count} mods ({fail_count} failures)")
        print("Active Scenario marked as PARTIAL state.")
        print("Recovery options:")
        print("  - Reset:   python docker/scenarios/seed_modlist.py reset")
        print(
            f"  - Re-seed: python docker/scenarios/seed_modlist.py seed --scenario {args.scenario}"
        )
        print("=" * 60)
        return 1

    set_scenario_state(
        cat_path,
        phase=target_phase,
        status="ready",
        details={
            "installed_mods": installed_mods,
            "failed_mods": [],
            "game_domain": catalog.game_domain,
        },
    )

    print("\n" + "=" * 60)
    print(f"Scenario '{catalog.scenario}' successfully seeded!")
    print(f"Installed: {success_count} mods (0 failures)")
    print(f"Current Phase: {target_phase}")
    print("Scenario ready for interactive GUI or headless test execution.")
    print("=" * 60)
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    """Uninstall scenario mods and clean up test state."""
    from dunamodmanager.core.dev import dev_harness

    dev_harness.stop_scenario_runtime()

    active_path, _ = get_scenario_state()
    target_path = active_path
    if args.scenario and not (
        active_path
        and args.scenario == "stress"
        and load_scenario_catalog(active_path).scenario == "stress"
    ):
        try:
            target_path = resolve_catalog_path(args.scenario)
        except FileNotFoundError:
            pass

    if not target_path:
        print("No active scenario to reset.")
        set_scenario_state(None)
        return 0

    if target_path.parent == Path.home() / ".cache/dmm-dev/scenarios/stress":
        repair_stress_catalog(target_path)
    catalog = load_scenario_catalog(target_path)
    validate_catalog_identity(catalog)
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.models import ModSourceType, ProviderModReference

    db = DatabaseManager(config.db_path)
    manager = ModManager(db=db)

    print(f"Resetting scenario '{catalog.scenario}'...")
    download_dir = config.get_game_download_dir(catalog.game_domain)

    for mod in catalog.mods:
        identity = db.identities.get_by_provider(
            ProviderModReference(catalog.game_domain, ModSourceType.NEXUS, str(mod.mod_id))
        )
        if identity is not None:
            mod_uid = identity.mod_uid
            try:
                manager.delete_local_mod(catalog.game_domain, mod_uid, title=mod.name)
                print(f"  - Removed mod [{mod_uid}] {mod.name}")
            except Exception as e:
                logger.debug("Error cleaning up mod %s: %s", mod_uid, e)

        # Remove any left-over archives in downloads for this mod
        for rev in mod.revisions.values():
            for f in rev.files:
                dl_file = download_dir / f.file_name
                if dl_file.exists():
                    dl_file.unlink(missing_ok=True)

    # Clear scenario state
    set_scenario_state(None)
    dev_harness.stop_scenario_runtime()
    dev_harness.clear_override("fake_api")
    cache_base = Path.home() / ".cache" / "dmm-dev" / "scenarios" / catalog.scenario
    if cache_base.exists():
        shutil.rmtree(cache_base, ignore_errors=True)

    print(f"Scenario '{catalog.scenario}' reset complete.")
    return 0


def cmd_bisect(args: argparse.Namespace) -> int:
    """Run an automated bisection simulation across the bisection scenario."""
    from docker.scenarios.scenario_lib.bisect_navigator import BisectNavigator
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.models.enums import is_mod_dict_enabled
    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine

    # If bisection scenario is not seeded, seed it first
    active_path, _ = get_scenario_state()
    cat_path = resolve_catalog_path("bisection")
    if not active_path or active_path.resolve() != cat_path.resolve():
        print("Catalog 'bisection' is not active. Seeding first...")
        seed_p = argparse.Namespace(scenario="bisection", phase="installed", force=False)
        if cmd_seed(seed_p) != 0:
            print("Error: Bisection fixture seeding failed; navigation was not started.")
            return 1

    catalog = load_scenario_catalog(cat_path)
    game_domain = catalog.game_domain
    db_mgr = DatabaseManager(config.db_path)
    manager = ModManager(db_mgr)
    dep_svc = manager.dependency_service

    expected = {
        scenario_mod_uid(db_mgr, game_domain, mod.mod_id) for mod in catalog.mods if mod.install
    }
    local_mods = manager.get_local_mods(game_domain)
    enabled = {str(mod["mod_uid"]) for mod in local_mods if is_mod_dict_enabled(mod)}
    missing = expected - enabled
    print(
        f"Bisection preconditions: {len(expected & enabled)}/{len(expected)} fixtures enabled; "
        f"active game={config.active_game_id}; profile={manager.get_active_profile(game_domain)}"
    )
    if missing:
        print(
            f"Unavailable fixture IDs: {sorted(missing)}; "
            f"downloads={config.get_game_download_dir(game_domain)}; "
            f"staging={config.get_game_staging_dir(game_domain)}"
        )
    if (
        missing
        or config.active_game_id != game_domain
        or get_scenario_state_details().get("status") != "ready"
    ):
        print("Restoring the installed bisection fixture baseline through scenario seeding...")
        if cmd_seed(argparse.Namespace(scenario="bisection", phase="installed", force=False)):
            print("Error: Cannot restore bisection fixtures. Run seed --scenario bisection.")
            return 1
        local_mods = manager.get_local_mods(game_domain)
        enabled = {str(mod["mod_uid"]) for mod in local_mods if is_mod_dict_enabled(mod)}
        missing = expected - enabled
    if missing:
        print(
            "Error: Bisection requires enabled installed fixtures; "
            f"unavailable: {sorted(missing)}. "
            "Run seed --scenario bisection --force and inspect staging/deployment errors."
        )
        return 1
    print(f"Bisection fixture tags: {manager.get_all_mod_tags(game_domain, include_internal=True)}")

    initial_conflict = args.case != "no_issues"
    engine = BisectorEngine(
        manager=manager,
        dependency_service=dep_svc,
        auto_deploy=False,
        initial_conflict_check=initial_conflict,
    )
    navigator = BisectNavigator(engine, game_id=game_domain, log_callback=print)

    candidate_ids = None
    if args.case == "no_issues":
        candidate_ids = ["900301", "900302"]
    elif args.case == "culprit":
        candidate_ids = ["900303", "900304", "900305"]
    elif args.case in ("conflict", "conflict_bisection"):
        candidate_ids = ["900304", "900306", "900307"]
    elif args.case == "dependency_propagation":
        candidate_ids = ["900308", "900304", "900305"]
    elif args.case == "filtered_path":
        candidate_ids = ["900303", "900304", "900305", "900309", "900310"]
    elif args.case == "filtered_dep":
        candidate_ids = ["900301", "900304", "900305", "900308", "900309"]
    if candidate_ids is not None:
        candidate_ids = [scenario_mod_uid(db_mgr, game_domain, raw) for raw in candidate_ids]

    if args.case == "conflict_bisection":
        conflict_engine = BisectorEngine(
            manager=manager,
            dependency_service=dep_svc,
            auto_deploy=False,
            mode="conflict",
        )
        conflict_nav = BisectNavigator(conflict_engine, game_id=game_domain, log_callback=print)
        conflict_res = conflict_nav.run_conflict_bisection(
            conflict_ids={
                scenario_mod_uid(db_mgr, game_domain, raw) for raw in ("900306", "900307")
            },
            candidate_ids=candidate_ids,
        )
        return 0 if conflict_res.is_terminal else 1

    path_patterns = getattr(args, "path_pattern", None)
    raw_dependencies = getattr(args, "depends_on", None)
    depends_on = (
        [scenario_mod_uid(db_mgr, game_domain, raw) for raw in raw_dependencies]
        if raw_dependencies
        else None
    )

    result = navigator.run_scenario(
        case=args.case,
        candidate_ids=candidate_ids,
        culprit_id=scenario_mod_uid(db_mgr, game_domain, "900303"),
        conflict_ids={scenario_mod_uid(db_mgr, game_domain, raw) for raw in ("900306", "900307")},
        path_patterns=path_patterns,
        depends_on=depends_on,
    )

    if args.case == "conflict" and result.conflict_handoff:
        print(
            "\n[Handoff] Multi-mod conflict handoff package generated. "
            "Launching Conflict Resolution Mode (Delta Debugging & Confirmation)...\n"
        )
        conflict_engine = BisectorEngine(
            manager=manager,
            dependency_service=dep_svc,
            auto_deploy=False,
            mode="conflict",
        )
        conflict_nav = BisectNavigator(conflict_engine, game_id=game_domain, log_callback=print)
        conflict_res = conflict_nav.run_conflict_bisection(
            conflict_ids={
                scenario_mod_uid(db_mgr, game_domain, raw) for raw in ("900306", "900307")
            },
            candidate_ids=result.conflict_handoff.mod_uids,
        )
        return 0 if conflict_res.is_terminal else 1

    return 0 if (result.is_terminal or args.case == "save_prereq") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DMM Scenario Modlist Manager")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # list
    subparsers.add_parser("list", help="List available scenario catalogs")

    # phase
    phase_p = subparsers.add_parser("phase", help="View or toggle test phase")
    phase_p.add_argument("--set", choices=["installed", "published"], help="Switch active phase")

    # seed
    seed_p = subparsers.add_parser("seed", help="Seed a scenario into the environment")
    seed_p.add_argument("--scenario", required=True, help="Scenario name or catalog YAML path")
    seed_p.add_argument("--phase", choices=["installed", "published"], default="installed")
    seed_p.add_argument(
        "--force", action="store_true", help="Force re-seed / regenerate synthetic catalog"
    )
    seed_p.add_argument(
        "--count",
        type=int,
        default=100,
        help="Number of mods for synthetic catalogs (e.g. stress, default: 100)",
    )
    seed_p.add_argument(
        "--mod-id",
        type=int,
        nargs="+",
        dest="mod_ids",
        help="Selectively seed or rebuild only the specified mod ID(s)",
    )
    # reset
    reset_p = subparsers.add_parser("reset", help="Reset scenario state and remove mods")
    reset_p.add_argument("--scenario", help="Scenario name or catalog YAML path to reset")
    bisect_p = subparsers.add_parser("bisect", help="Run automated bisection simulation")
    bisect_p.add_argument(
        "--case",
        choices=[
            "culprit",
            "conflict",
            "conflict_bisection",
            "no_issues",
            "vanilla_damaged",
            "framework_crash",
            "save_prereq",
            "dependency_propagation",
            "filtered_path",
            "filtered_dep",
        ],
        default="culprit",
        help="Bisection case to simulate",
    )
    bisect_p.add_argument(
        "--path-pattern",
        nargs="+",
        help="Glob path pattern(s) to restrict candidate mods during bisection",
    )
    bisect_p.add_argument(
        "--depends-on",
        nargs="+",
        help="Dependency mod ID(s) to restrict candidate mods during bisection",
    )

    args = parser.parse_args(argv)
    if args.command == "list":
        return cmd_list(args)

    check_container_environment()

    if args.command == "phase":
        return cmd_phase(args)
    elif args.command == "seed":
        return cmd_seed(args)
    elif args.command == "reset":
        return cmd_reset(args)
    elif args.command == "bisect":
        return cmd_bisect(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
