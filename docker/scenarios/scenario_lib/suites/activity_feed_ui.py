"""Activity feed workloads through real persistence and pane callbacks."""

from __future__ import annotations

# ruff: noqa: E402
from typing import TYPE_CHECKING, Any, cast

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from docker.scenarios.scenario_lib.benchmark_environment import BenchmarkEnvironment
from docker.scenarios.scenario_lib.benchmark_observer import (
    OperationObservation,
    run_loop_background_task,
)
from docker.scenarios.scenario_lib.stress_generator import seed_realistic_activity_events
from docker.scenarios.scenario_lib.suites.deploy_order_ui import (
    BenchmarkUIWindow,
    PaneOperations,
    phase,
    require_context,
)
from dunamodmanager.gui.activity_feed import pane as feed_module
from dunamodmanager.gui.activity_feed.pane import ActivityFeedPane

if TYPE_CHECKING:
    from dunamodmanager.gui.main_window import MainWindow


class FeedPresentation:
    """Observe complete page content after allocation and a fresh GTK paint."""

    def __init__(self, pane: ActivityFeedPane, expected: tuple[str, ...]):
        self.pane = pane
        self.expected = expected
        self.epoch = 0
        self.painted = None

    def arm(self):
        self.epoch += 1
        self.pane.queue_draw()

    def cards(self):
        cards = []
        child = self.pane.cards_box.get_first_child()
        while child is not None:
            cards.append(child)
            child = child.get_next_sibling()
        return cards

    def snapshot(self):
        pane = self.pane
        return (
            self.epoch,
            id(pane._raw_items),
            pane._current_filter,
            pane._current_page,
            tuple((id(card), card.get_width(), card.get_height()) for card in self.cards()),
            pane.scrolled.get_width(),
            pane.scrolled.get_height(),
            pane.scrolled.get_vadjustment().get_value(),
        )

    def after_paint(self, _clock):
        self.painted = self.snapshot()

    def ready(self):
        pane = self.pane
        filtered = [
            event
            for event in pane._raw_items
            if pane._current_filter == "ALL"
            or feed_module.get_activity_category_key(event) == pane._current_filter
        ]
        start = (pane._current_page - 1) * pane.PAGE_SIZE
        expected = filtered[start : start + pane.PAGE_SIZE]
        cards = self.cards()
        return (
            tuple(str(event["activity_uid"]) for event in pane._raw_items) == self.expected
            and pane._filtered_items == filtered
            and [card.activity for card in cards] == expected
            and getattr(pane, "_pending_render_state", None) is None
            and not getattr(pane, "_render_idle_id", 0)
            and not getattr(pane, "_scroll_restore_idle_id", 0)
            and self.painted == self.snapshot()
            and pane.scrolled.get_width() > 1
            and pane.scrolled.get_height() > 0
            and all(
                card.get_mapped() and card.get_width() > 1 and card.get_height() > 0
                for card in cards
            )
            and pane.stack.get_visible_child_name() == ("feed" if expected else "empty")
        )


def run_activity_feed_ui_benchmark(
    window: BenchmarkUIWindow,
    mod_view: Gtk.Widget,
    env: BenchmarkEnvironment,
    watchdog: Any,
    fps: int = 60,
    count: int = 100,
    include_dismissal: bool = True,
) -> dict[str, dict[str, Any]]:
    require_context(env)
    window.current_game = env.game_id
    previous_manager = getattr(window, "manager", None)
    feed_workload = {}

    def prepare():
        seed_realistic_activity_events(
            db_mgr=env.db, count=count, game_domain=env.game_id, catalog=env.catalog, seed=42
        )
        events = env.manager.get_activity_feed(env.game_id)
        from docker.scenarios.scenario_lib.benchmark_results import stable_fingerprint

        topology = [
            {
                key: event.get(key)
                for key in (
                    "file_id",
                    "provider_mod_id",
                    "file_name",
                    "version",
                    "category_id",
                    "category_name",
                    "description",
                    "file_size",
                )
            }
            for event in sorted(events, key=lambda event: str(event["file_id"]))
        ]
        feed_workload["topology_fingerprint"] = stable_fingerprint(topology)
        return tuple(str(a["activity_uid"]) for a in events)

    expected, setup_elapsed = run_loop_background_task(prepare)
    metrics = {}
    pane = None
    frame_clock = None
    paint_handler = None
    try:
        window.manager = env.manager
        with PaneOperations(watchdog, feed_module) as operations:
            try:
                pane = ActivityFeedPane(window=cast("MainWindow", window))
                presentation = FeedPresentation(pane, expected)
                frame_clock = window.get_frame_clock()
                if frame_clock is None:
                    raise ValueError("Activity feed benchmark requires a frame clock")
                paint_handler = frame_clock.connect_after("after-paint", presentation.after_paint)
                frame_clock.begin_updating()
                previous = pane._raw_items

                def load():
                    presentation.arm()
                    window.set_child(pane)
                    pane.reload_feed()

                observation = operations.measure(
                    load,
                    lambda: (
                        pane._raw_items is not previous
                        and tuple(str(a["activity_uid"]) for a in pane._raw_items) == expected
                        and presentation.ready()
                    ),
                    worker=True,
                )
                metrics["Activity Feed Load & Cards"] = phase(observation, len(expected), "events")
                for key in ("UPDATE", "OPTIONAL", "ALL"):
                    presentation.arm()
                    if key not in pane._filter_buttons:
                        observation = OperationObservation.inapplicable("No events for category")
                    else:
                        observation = operations.measure(
                            lambda key=key: pane._filter_buttons[key].set_active(True),
                            lambda key=key: pane._current_filter == key and presentation.ready(),
                        )
                    metrics[f"Activity Feed Category Filter ({key})"] = phase(
                        observation, 1, "switch"
                    )
                pages = (len(pane._filtered_items) + pane.PAGE_SIZE - 1) // pane.PAGE_SIZE
                if pages > 1:
                    for page in (2, 1):
                        presentation.arm()
                        observation = operations.measure(
                            lambda page=page: pane._on_page_changed(page),
                            lambda page=page: pane._current_page == page and presentation.ready(),
                        )
                        metrics[f"Activity Feed Pagination (page {page})"] = phase(
                            observation, 1, "page"
                        )
                else:
                    metrics["Activity Feed Pagination (25/Page)"] = phase(
                        OperationObservation.inapplicable("Only one page of events"), 0, "pages"
                    )
                if include_dismissal:
                    presentation.arm()
                    observation = operations.measure(
                        lambda: pane.scrolled.get_vadjustment().set_value(240.0),
                        presentation.ready,
                    )
                    metrics["Activity Feed Scroll Before Dismissal"] = phase(
                        observation, 1, "scroll"
                    )
                    saved_scroll = pane.scrolled.get_vadjustment().get_value()
                    if saved_scroll <= 0:
                        raise ValueError("Dismissal must exercise a scrolled page")
                    target = str(pane._raw_items[0]["activity_uid"])
                    presentation.expected = tuple(uid for uid in expected if uid != target)
                    verified = False
                    verifying = False

                    def check_persistence():
                        if target in {
                            str(a["activity_uid"])
                            for a in env.manager.get_activity_feed(env.game_id)
                        }:
                            raise ValueError("Dismissed activity remains in persistence")

                    def checked(_value):
                        nonlocal verified
                        verified = True

                    def dismissed():
                        nonlocal verifying
                        model_removed = all(
                            str(a["activity_uid"]) != target
                            for a in pane._raw_items + pane._filtered_items
                        )
                        if model_removed and operations.pending == 0 and not verifying:
                            verifying = True
                            operations.launch(check_persistence, checked)
                        adj = pane.scrolled.get_vadjustment()
                        return (
                            model_removed
                            and verified
                            and presentation.ready()
                            and abs(
                                adj.get_value()
                                - min(saved_scroll, max(0.0, adj.get_upper() - adj.get_page_size()))
                            )
                            < 1.0
                        )

                    presentation.arm()
                    observation = operations.measure(
                        lambda: pane._on_dismiss_single(target), dismissed, worker=True
                    )
                    metrics["Activity Feed In-Place Dismissal"] = phase(observation, 1, "card")
            finally:
                if frame_clock is not None and paint_handler is not None:
                    frame_clock.disconnect(paint_handler)
                    frame_clock.end_updating()
                if pane is not None:
                    pane._on_destroy()
                window.set_child(mod_view)
    finally:
        if previous_manager is not None:
            window.manager = previous_manager
        elif hasattr(window, "manager"):
            delattr(window, "manager")
    metrics["_meta"] = {
        "scope": "activity_feed_persistence_and_pane",
        "readiness_contract": "complete-page-identities-allocation-paint-scroll-v1",
        "effective_payload_mode": "not-applicable",
        "seed": 42,
        "dimensions": {"events_requested": count, "events": len(expected)},
        "setup_wall_s": setup_elapsed.observation.action_s,
        **feed_workload,
    }
    return metrics
