"""Application actions must complete and change their own seeded library."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from docker.scenarios.scenario_lib.benchmark_process import run_isolated

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def _interaction_probe(action="switch", fault="", extract_mode="mock"):
    from gi.repository import GLib

    from docker.scenarios.scenario_lib.application_interactions import (
        application_session,
        assert_context,
        model_items,
    )
    from docker.scenarios.scenario_lib.application_search import run_application_search
    from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
    from docker.scenarios.scenario_lib.benchmark_observer import (
        observe_operation,
        run_loop_background_task,
    )
    from docker.scenarios.scenario_lib.suites.game_switch_ui import select_context
    from dunamodmanager.core.config import config
    from dunamodmanager.core.manager import ModManager

    settings_before = config.settings_path.read_bytes() if config.settings_path.is_file() else None
    staging_before = str(config.staging_root)
    download_before = str(config.downloaded_mods_root)
    context = benchmark_environment("test_game")
    env, _ = run_loop_background_task(context.__enter__)
    try:
        if action == "search":
            return run_application_search(env, None, 6, extract_mode)
        if action == "sort":
            from gi.repository import Gtk

            from docker.scenarios.benchmark_ui_stress import _run_column_sorting_ui_benchmark
            from dunamodmanager.gui.models import ModItem
            from dunamodmanager.gui.views.mod_column_view import ModColumnView

            window = Gtk.Window()
            try:
                view = ModColumnView(window=window)
                window.set_child(view)
                view.list_store.splice(
                    0,
                    0,
                    [
                        ModItem(mod_uid=str(i), title=title)
                        for i, title in enumerate(("Zeta", "Alpha", "Delta"))
                    ],
                )
                return _run_column_sorting_ui_benchmark(view, 3, None)
            finally:
                window.destroy()
        with application_session(env, None, 6, extract_mode) as (window, operations, contexts):
            source, target = contexts
            original = ModManager.get_local_mods
            entered = threading.Event()
            release = threading.Event()
            completed = threading.Event()

            def load(manager, game, *args, **kwargs):
                if game == (source[0] if fault == "stale" else target[0]):
                    entered.set()
                    if fault == "failed":
                        raise OSError("target load failed")
                    if fault in ("delayed", "stale"):
                        assert release.wait(10), "release not delivered"
                result = original(manager, game, *args, **kwargs)
                if game == source[0]:
                    completed.set()
                return result

            with patch.object(ModManager, "get_local_mods", load):
                if fault == "stale":
                    # Start a source scan and hold it across target selection.
                    observe_operation(
                        lambda ok, err: window.load_mods_from_db(immediate=True),
                        is_complete=entered.is_set,
                    )
                    completed.clear()
                timer_fired = False
                held_ids = None
                held_load_pending = False
                if fault in ("delayed", "stale"):

                    def release_load():
                        nonlocal timer_fired, held_ids, held_load_pending
                        if not entered.is_set():
                            return True
                        # The old source model must still be present while target is held.
                        if fault == "delayed":
                            held_ids = {item.mod_uid for item in model_items(window.list_store)}
                            held_load_pending = window.mod_sync.is_load_pending
                        timer_fired = True
                        release.set()
                        return False

                    timer = GLib.timeout_add(100, release_load)
                else:
                    timer = 0
                try:
                    window.viewed_profile_id = source[1]
                    observation = select_context(window, operations, target)
                    if fault == "delayed":
                        assert timer_fired
                        assert held_ids == set(source[2])
                        assert held_load_pending
                    assert_context(window, target)
                    if fault == "stale":
                        assert completed.is_set()
                    profile, _ = run_loop_background_task(
                        lambda: env.db.profiles.get_active_profile(target[0])
                    )
                    assert profile["profile_id"] == target[1]
                    return {
                        "observation": observation.as_metrics(),
                        "network_check_calls": (
                            window.update_checker.check_for_dmm_updates_async.call_count
                        ),
                        "source_count": len(source[2]),
                        "target_count": len(target[2]),
                        "active": config.active_game_id,
                    }
                finally:
                    release.set()
                    # Removed automatically when the callback fires.
                    if timer and not timer_fired:
                        GLib.source_remove(timer)
    finally:
        run_loop_background_task(lambda: context.__exit__(None, None, None))
        assert not env.root.exists()
        settings_after = (
            config.settings_path.read_bytes() if config.settings_path.is_file() else None
        )
        assert settings_after == settings_before
        assert str(config.staging_root) == staging_before
        assert str(config.downloaded_mods_root) == download_before


@pytest.mark.parametrize("fault", ["", "delayed", "stale"])
def test_switch_completes_target_context_and_ignores_stale_source(fault):
    result = run_isolated(__name__, "_interaction_probe", {"fault": fault})
    assert result["source_count"] == 6
    assert result["target_count"] == 7
    assert result["observation"]["status"] == "completed"
    assert result["network_check_calls"] == 1
    if fault == "delayed":
        assert result["observation"]["action_s"] >= 0.08


def test_failed_target_load_is_not_a_successful_switch():
    with pytest.raises(RuntimeError, match="target load failed"):
        run_isolated(__name__, "_interaction_probe", {"fault": "failed"})


def test_search_and_category_have_exact_nonvacuous_membership():
    result = run_isolated(__name__, "_interaction_probe", {"action": "search"})
    match = result["Application Search (Match)"]
    no_match = result["Application Search (No Match)"]
    cleared = result["Application Search (Clear)"]
    facet = result["Application Category Facet"]

    assert len(match["result_ids"]) == 1
    assert no_match["result_ids"] == []
    assert len(cleared["result_ids"]) == 6
    assert len(facet["result_ids"]) == 3
    assert set(match["result_ids"]) <= set(facet["result_ids"]) < set(cleared["result_ids"])
    for search in (match, no_match, cleared):
        assert search["status"] == "completed"
        assert search["action_s"] >= 0.15
    assert facet["status"] == "completed"


def test_sort_changes_actual_order_and_contains_mixed_statuses():
    result = run_isolated(__name__, "_interaction_probe", {"action": "sort"})
    assert result["Mod List Column Sort (Title Asc)"]["ordered_ids"] == ["1", "2", "0"]
    assert result["Mod List Column Sort (Title Desc)"]["ordered_ids"] == ["0", "2", "1"]
    statuses = result["Mod List Column Sort (Status)"]["ordered_statuses"]
    assert len(set(statuses)) == 3
    assert (
        result["Mod List Column Sort (Status)"]["ordered_ids"]
        != result["Mod List Column Sort (Title Desc)"]["ordered_ids"]
    )


def test_real_payload_application_actions_use_the_same_completion_paths():
    switched = run_isolated(__name__, "_interaction_probe", {"extract_mode": "real"})
    assert switched["target_count"] == 7
    searched = run_isolated(
        __name__, "_interaction_probe", {"action": "search", "extract_mode": "real"}
    )
    assert searched["Application Category Facet"]["fixture_mode"] == "real"
    assert len(searched["Application Category Facet"]["result_ids"]) == 3


def _settings_lifecycle_probe(probe_type: str = "switch_success", custom_payload: str = ""):
    from docker.scenarios.scenario_lib.application_interactions import application_session
    from docker.scenarios.scenario_lib.application_search import run_application_search
    from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
    from docker.scenarios.scenario_lib.benchmark_observer import run_loop_background_task
    from docker.scenarios.scenario_lib.suites.game_switch_ui import select_context
    from dunamodmanager.core.config import config
    from dunamodmanager.core.manager import ModManager

    if custom_payload:
        config.settings_path.parent.mkdir(parents=True, exist_ok=True)
        config.settings_path.write_bytes(custom_payload.encode("utf-8"))

    settings_before = config.settings_path.read_bytes() if config.settings_path.is_file() else None
    staging_before = str(config.staging_root)
    download_before = str(config.downloaded_mods_root)

    if probe_type == "lifecycle_sequence":
        steps = ("filter_success", "filter_failed", "switch_success", "switch_failed")
        for step in steps:
            context = benchmark_environment("test_game")
            env, _ = run_loop_background_task(context.__enter__)
            try:
                if step == "filter_success":
                    run_application_search(env, None, 3, "mock")
                elif step == "filter_failed":
                    try:
                        with application_session(env, None, 3, "mock"):
                            raise RuntimeError("Injected filter failure")
                    except RuntimeError:
                        pass
                elif step == "switch_success":
                    with application_session(env, None, 3, "mock") as (
                        window,
                        operations,
                        contexts,
                    ):
                        select_context(window, operations, contexts[1])
                elif step == "switch_failed":
                    try:
                        with application_session(env, None, 3, "mock") as (
                            window,
                            operations,
                            contexts,
                        ):
                            with patch.object(
                                ModManager, "get_local_mods", side_effect=OSError("load failed")
                            ):
                                select_context(window, operations, contexts[1])
                    except OSError:
                        pass
            finally:
                run_loop_background_task(lambda: context.__exit__(None, None, None))
            step_after = (
                config.settings_path.read_bytes() if config.settings_path.is_file() else None
            )
            assert step_after == settings_before, f"settings mutated during {step}"

    elif probe_type == "warmup_and_trials":
        from docker.scenarios.scenario_lib.benchmark_trials import run_repeated_benchmark

        def single_trial():
            ctx = benchmark_environment("test_game")
            e, _ = run_loop_background_task(ctx.__enter__)
            try:
                with application_session(e, None, 3, "mock") as (w, ops, ctxs):
                    select_context(w, ops, ctxs[1])
                return {"status": "completed", "trials": 1}
            finally:
                run_loop_background_task(lambda: ctx.__exit__(None, None, None))

        run_repeated_benchmark(
            single_trial,
            trials=2,
            warmup=1,
            failure_context={"driver": "probe"},
        )

    settings_after = config.settings_path.read_bytes() if config.settings_path.is_file() else None
    assert settings_after == settings_before
    return {
        "settings_before": settings_before.decode("utf-8") if settings_before else None,
        "settings_after": settings_after.decode("utf-8") if settings_after else None,
        "staging_before": staging_before,
        "staging_root": str(config.staging_root),
        "download_before": download_before,
        "download_root": str(config.downloaded_mods_root),
    }


@pytest.mark.parametrize(
    "probe_type",
    ["lifecycle_sequence", "warmup_and_trials"],
)
@pytest.mark.parametrize(
    "custom_payload",
    ["", '{\n    "custom_steam_libraries": ["/custom/steam"],\n    "locale": "en-US"\n}'],
)
def test_persistent_settings_byte_for_byte_unchanged_across_lifecycle(probe_type, custom_payload):
    result = run_isolated(
        __name__,
        "_settings_lifecycle_probe",
        {"probe_type": probe_type, "custom_payload": custom_payload},
    )
    assert result["settings_before"] == result["settings_after"]
    assert result["staging_root"] == result["staging_before"]
    assert result["download_root"] == result["download_before"]
