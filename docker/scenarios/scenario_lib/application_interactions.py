"""Application interaction fixtures and completion checks for UI benchmarks."""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

from gi.repository import Gio, Gtk

from docker.scenarios.scenario_lib.benchmark_environment import (
    BenchmarkEnvironment,
    benchmark_plugin,
    require_complete,
)
from docker.scenarios.scenario_lib.benchmark_observer import (
    observe_operation,
    run_loop_background_task,
)
from docker.scenarios.scenario_lib.stress_generator import generate_stress_catalog
from docker.scenarios.scenario_lib.suites.deploy_order_ui import PaneOperations
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.parser import clear_game_domain_cache
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui.main_window import MainWindow
from dunamodmanager.gui.models import ModItem


def model_items(model: Gio.ListModel) -> list[ModItem]:
    items: list[ModItem] = []
    for i in range(model.get_n_items()):
        item = model.get_item(i)
        if isinstance(item, ModItem):
            items.append(item)
    return items


def seed_context(env, game_id, count, seed, extract_mode, workload_records=None):
    """Seed distinct library, categories and mixed active-profile states off-loop."""
    import time

    started = time.perf_counter()
    root = env.root / game_id
    root.mkdir()
    plugin = benchmark_plugin(root, game_id)
    plugin_registry.register(plugin)
    profile = f"{game_id}_profile"
    env.db.profiles.create_profile(game_id, profile, profile)
    env.db.profiles.set_active_profile(game_id, profile)
    fixture = BenchmarkEnvironment(env.root, plugin, env.db, env.manager, profile_id=profile)
    catalog = generate_stress_catalog(count=count, game_domain=game_id, seed=seed)
    for i, mod in enumerate(catalog.mods):
        mod.name = f"Interaction {seed} {i:06d}"
    fixture.prepare(count=count, catalog=catalog, extract_mode=extract_mode)
    staged = [item for i, item in enumerate(fixture.items) if (i + seed) % 3 != 2]
    enabled = [item for i, item in enumerate(fixture.items) if (i + seed) % 3 == 0]
    require_complete(
        env.manager.stage_mods_batch(game_id, staged, sync_profile_id=profile), len(staged)
    )
    require_complete(
        env.manager.enable_mods_batch(game_id, enabled, profile_id=profile), len(enabled)
    )
    with env.db.get_connection() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO game_categories(game_id, category_id, name) VALUES (?, ?, ?)",
            [(game_id, 1, "Interaction Included"), (game_id, 2, "Interaction Other")],
        )
        for i, (uid, title, _) in enumerate(fixture.items):
            env.db.save_mod_metadata(
                game_id,
                uid,
                {"name": title, "author": "Interaction Author", "category_id": i % 2 + 1},
            )
    expected = {
        uid: {
            "title": title,
            "categories": "Interaction Included" if i % 2 == 0 else "Interaction Other",
            "status": str(
                (ModStatus.ENABLED, ModStatus.DISABLED, ModStatus.DOWNLOADED)[(i + seed) % 3]
            ),
        }
        for i, (uid, title, _) in enumerate(fixture.items)
    }
    if workload_records is not None:
        from docker.scenarios.scenario_lib.benchmark_results import (
            describe_workload,
            stable_fingerprint,
        )

        workload = describe_workload(fixture, extract_mode, "application_context", seed)
        workload["topology_fingerprint"] = stable_fingerprint(
            [workload["topology_fingerprint"], list(expected.values())]
        )
        workload["setup_wall_s"] = time.perf_counter() - started
        workload["setup_scope"] = (
            "context archives/states/categories; application mounting excluded"
        )
        workload_records.append(workload)
    return game_id, profile, expected


@contextmanager
def application_session(env, watchdog, count, extract_mode="mock", workload_records=None):
    """Mount the real MainWindow with a separate connection to the fixture DB.

    Only the manager construction dependency and unsolicited network update check
    are replaced. Selection, scanning, model loading, search and facets are real.
    """
    from dunamodmanager.gui import main_window
    from dunamodmanager.gui.controllers.update_checker import UpdateCheckController

    old_active = config.active_game_id
    prefix = f"interaction_{uuid4().hex[:8]}"
    window = None
    try:
        contexts, _ = run_loop_background_task(
            lambda: (
                seed_context(
                    env, f"{prefix}_a", max(3, count), 303, extract_mode, workload_records
                ),
                seed_context(
                    env, f"{prefix}_b", max(3, count) + 1, 404, extract_mode, workload_records
                ),
            )
        )
        from dunamodmanager.gui.components import framework_onboarding_card
        from dunamodmanager.gui.controllers import game_launcher, mod_sync
        from dunamodmanager.gui.downloads import pane as downloads_pane
        from dunamodmanager.gui.library_pane import filter_panel, games_section

        modules = (
            main_window,
            mod_sync,
            filter_panel,
            games_section,
            game_launcher,
            downloads_pane,
            framework_onboarding_card,
        )
        with (
            patch.object(
                main_window,
                "ModManager",
                lambda *, defer_nexus_download_info=False: ModManager(
                    DatabaseManager(env.root / "benchmark.sqlite"),
                    defer_nexus_download_info=defer_nexus_download_info,
                ),
            ),
            patch.object(UpdateCheckController, "check_for_dmm_updates_async", return_value=None),
            PaneOperations(watchdog, *modules) as operations,
        ):
            try:
                # Ensure initialization loads the source context through ModSync.
                run_loop_background_task(lambda: setattr(config, "active_game_id", contexts[0][0]))
                window = MainWindow()
                window.present()
                loaded = []
                operations.measure(
                    lambda: window.load_mods_from_db(
                        immediate=True, on_loaded=lambda: loaded.append(True)
                    ),
                    lambda: bool(loaded),
                    worker=True,
                )
                assert_context(window, contexts[0])
                yield window, operations, contexts
            finally:
                if window is not None:
                    window.mod_sync._search_debounce_timer.cancel()
                    window._cleanup_sources()
                    operations.closed = True
                    if operations.pending:
                        observe_operation(
                            lambda _ok, _error: None,
                            is_complete=lambda: operations.pending == 0,
                            watchdog=watchdog,
                        )
                    window.destroy()
    finally:

        def _cleanup_ephemeral_state() -> None:
            setattr(config, "active_game_id", old_active)
            for game_id in (f"{prefix}_a", f"{prefix}_b"):
                try:
                    mods = env.manager.get_local_mods(game_id)
                    if mods:
                        env.manager.unstage_mods_batch(game_id, mods)
                except Exception:
                    pass
                try:
                    staging_dir = config.get_game_staging_dir(game_id)
                    if staging_dir.exists():
                        shutil.rmtree(staging_dir, ignore_errors=True)
                except Exception:
                    pass
                try:
                    game_dir = env.root / game_id
                    if game_dir.exists():
                        shutil.rmtree(game_dir, ignore_errors=True)
                except Exception:
                    pass
                try:
                    download_dir = config.get_game_download_dir(game_id)
                    if download_dir.exists():
                        shutil.rmtree(download_dir, ignore_errors=True)
                except Exception:
                    pass
                try:
                    plugin_registry._plugins.pop(game_id.lower(), None)
                    clear_game_domain_cache()
                except Exception:
                    pass
                try:
                    with env.db.get_connection() as conn:
                        for table in (
                            "mod_deploy_order",
                            "plugin_load_order",
                            "mod_overwrites",
                            "mod_staging_recipes",
                            "mod_profile_states",
                            "mod_profiles",
                            "mod_tags",
                            "user_tags",
                            "game_categories",
                            "cleanup_queue",
                            "registered_tools",
                            "mod_activity_feed",
                            "mod_ignored_repairs",
                            "mod_requirements_sync",
                            "mod_ignored_updates",
                            "mod_framework_overrides",
                            "custom_mod_requirements",
                            "mod_requirement_overrides",
                            "mod_dependency_aliases",
                            "mod_dlc_requirements",
                            "mod_requirements",
                            "downloaded_archives",
                            "local_files",
                            "mod_user_options",
                            "mod_file_updates",
                            "mod_files",
                            "mod_metadata",
                        ):
                            conn.execute(f"DELETE FROM {table} WHERE game_id = ?", (game_id,))
                        conn.execute(
                            "DELETE FROM mod_reference_bindings WHERE game_domain = ?", (game_id,)
                        )
                        conn.execute("DELETE FROM mod_identities WHERE game_domain = ?", (game_id,))
                except Exception:
                    pass

        run_loop_background_task(_cleanup_ephemeral_state)


def assert_context(window, context):
    game, profile, expected = context
    actual = {item.mod_uid: item for item in model_items(window.list_store)}
    if config.active_game_id != game or window.current_game != game:
        raise AssertionError("Application active context does not match selected game")
    if window.viewed_profile_id is not None:
        raise AssertionError("Game selection retained a viewed profile override")
    if set(actual) != set(expected):
        raise AssertionError(f"Loaded library differs from selected game: {game}")
    for uid, data in expected.items():
        item = actual[uid]
        if (item.title, item.categories, item.active_status) != (
            data["title"],
            data["categories"],
            data["status"],
        ):
            raise AssertionError(f"Loaded item differs from active profile {profile}: {uid}")


def category_check(window, category):
    """Find the actual lazy category facet checkbox by its bound label."""
    panel = window.filter_panel
    observe_operation(
        lambda _ok, _err: window.filter_toggle_btn.set_active(True),
        is_complete=panel.get_mapped,
    )
    for expander in list(panel._deferred_filter_populators):
        expander.set_expanded(True)
    for row, _label, _expander in panel._filter_item_rows:
        child = row.get_first_child()
        if isinstance(child, Gtk.CheckButton):
            label = child.get_child()
            if isinstance(label, Gtk.Label) and label.get_text() == category:
                return child
    raise RuntimeError(f"Application category facet missing: {category}")
