"""Completed application game selection through MainWindow and ModSync."""

from __future__ import annotations

from docker.scenarios.scenario_lib.application_interactions import (
    application_session,
    assert_context,
)
from docker.scenarios.scenario_lib.suites.deploy_order_ui import phase
from dunamodmanager.core.events import ModListUpdated, event_bus


def select_context(window, operations, context):
    """Require a fresh completed load event and all owned worker callbacks."""
    completed = []
    game = context[0]

    def loaded(event):
        if event.game_id == game:
            completed.append(event)

    unsubscribe = event_bus.subscribe(ModListUpdated, loaded)
    try:
        observation = operations.measure(
            lambda: window.on_game_selected(game),
            lambda: bool(completed),
            worker=True,
        )
        assert_context(window, context)
        return observation
    finally:
        unsubscribe()


def run_game_switch_ui_benchmark(env, watchdog, count_per_game=50, extract_mode="mock"):
    """Select two real games with distinct libraries and active profile contents."""
    metrics = {}
    workloads = []
    with application_session(env, watchdog, count_per_game, extract_mode, workloads) as (
        window,
        operations,
        contexts,
    ):
        for source, target, name in (
            (contexts[0], contexts[1], "Game Switch UI (A->B)"),
            (contexts[1], contexts[0], "Game Switch UI (B->A)"),
        ):
            assert_context(window, source)
            observation = select_context(window, operations, target)
            metrics[name] = {
                **phase(observation, len(target[2]), "mods loaded (1 game selection)"),
                "context_transitions": 1,
                "fixture_mode": extract_mode,
                "source_game": source[0],
                "target_game": target[0],
                "active_profile": target[1],
            }
    from docker.scenarios.scenario_lib.benchmark_results import combine_workloads

    metrics["_meta"] = combine_workloads(workloads, "application_game_selection")
    metrics["_meta"]["dimensions"]["context_transitions"] = 2
    return metrics
