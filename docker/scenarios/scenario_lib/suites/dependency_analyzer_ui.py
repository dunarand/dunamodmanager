"""Dependency pane workloads using real dependency services and seeded requirements."""

from __future__ import annotations

# ruff: noqa: E402
import shutil
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from docker.scenarios.scenario_lib.benchmark_environment import BenchmarkEnvironment
from docker.scenarios.scenario_lib.benchmark_observer import (
    OperationObservation,
    run_loop_background_task,
)
from docker.scenarios.scenario_lib.benchmark_phases import phase as record_phase
from docker.scenarios.scenario_lib.benchmark_results import stable_fingerprint
from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from docker.scenarios.scenario_lib.suites.deploy_order_ui import (
    BenchmarkUIWindow,
    PaneOperations,
    phase,
    require_context,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.gui.views import dependency_analyzer_pane
from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane, _RowSpec


class DependencyPresentation:
    """Require complete logical content and a painted, allocated visible viewport."""

    def __init__(self, pane):
        self.pane = pane
        self.data = None
        self.expected = ()
        self.painted = None
        self.painted_token = None
        self.completed = False
        self.revision = 0
        self.handlers = [
            (model, model.connect("items-changed", self._model_changed))
            for model in (pane.row_model, pane.visible_model)
        ]

    def _model_changed(self, *_args):
        self.revision += 1

    def close(self):
        for model, handler in self.handlers:
            model.disconnect(handler)
        self.handlers.clear()

    def token(self):
        pane = self.pane
        return (
            id(pane._data),
            self.revision,
            pane._current_filter,
            pane._search_text,
            pane._show_all_optional,
            tuple(group.is_expanded for group in pane._sections_by_key().values()),
            pane.scrolled.get_width(),
            pane.scrolled.get_height(),
            pane.scrolled.get_vadjustment().get_value(),
        )

    @staticmethod
    def spec_state(spec: _RowSpec):
        return (spec.key, spec.section, spec.tokens)

    def logical_rows(self):
        return tuple(self.spec_state(record.spec) for record in self.pane.row_model)

    def displayed_rows(self):
        return tuple(
            self.spec_state(record.spec)
            for record in self.pane.visible_model
            if record.spec is not None
        )

    def allocated_widgets(self):
        pane = self.pane
        allocated = []
        for record in pane.visible_model:
            widget = record.widget
            if widget is None or not widget.get_mapped():
                continue
            ok, bounds = widget.compute_bounds(pane.scrolled)
            if (
                ok
                and widget.get_width() > 0
                and widget.get_height() > 0
                and bounds.get_y() < pane.scrolled.get_height()
                and bounds.get_y() + bounds.get_height() > 0
            ):
                allocated.append(
                    (id(widget), bounds.get_y(), bounds.get_width(), bounds.get_height())
                )
        return tuple(allocated)

    def snapshot(self):
        pane = self.pane
        return (
            id(pane._data),
            tuple(
                record.spec.key if record.spec is not None else id(record.widget)
                for record in pane.visible_model
            ),
            self.allocated_widgets(),
            pane.stack.get_visible_child_name(),
        )

    def after_paint(self, _clock):
        self.painted = self.snapshot()
        self.completed = self._validate()
        self.painted_token = self.token()

    def ready(self):
        # Polling must stay cheaper than the observer's timer cadence; full scans
        # here can starve GTK's lower-priority frame-clock source indefinitely.
        return (
            not self.pane._loading
            and not self.pane._destroyed
            and self.completed
            and self.painted_token == self.token()
        )

    def viewport_complete(self):
        """Reject an allocated list cell whose content failed to bind."""
        pane = self.pane
        widgets = {
            record.widget.get_parent() if record.spec is not None else record.widget
            for record in pane.visible_model
            if record.widget is not None
        }
        child = pane.row_list.get_first_child()
        while child is not None:
            ok, bounds = child.compute_bounds(pane.scrolled)
            if (
                child.get_accessible_role() == Gtk.AccessibleRole.LIST_ITEM
                and child.get_mapped()
                and ok
                and bounds.get_y() < pane.scrolled.get_height()
                and bounds.get_y() + bounds.get_height() > 0
                and (child.get_first_child() is None or child.get_first_child() not in widgets)
            ):
                return False
            child = child.get_next_sibling()
        return True

    def _validate(self):
        pane = self.pane
        if pane._loading or pane._destroyed or pane._rendered_data != pane._data:
            return False
        if self.data is not pane._data:
            specs, _optional_count = pane._build_row_specs()
            self.expected = tuple(self.spec_state(spec) for spec in specs)
            self.data = pane._data
        if self.logical_rows() != self.expected:
            return False
        matching = [
            state
            for state in self.expected
            if (pane._current_filter in ("all", state[1]))
            and (not pane._search_text or pane._search_text in state[2])
        ]
        sections = pane._sections_by_key()
        rows_by_section = {
            key: [state for state in matching if state[1] == key] for key in sections
        }
        if not pane._show_all_optional:
            rows_by_section["optional"] = rows_by_section["optional"][:25]
        displayed = tuple(
            state
            for key, group in sections.items()
            if group.is_expanded
            for state in rows_by_section[key]
        )
        if self.displayed_rows() != displayed:
            return False
        if any(
            group.get_visible() != bool(rows_by_section[key]) for key, group in sections.items()
        ):
            return False
        structure = []
        for key, group in sections.items():
            rows = rows_by_section[key]
            if not rows:
                continue
            structure.append(id(group))
            if group.is_expanded:
                structure.extend(state[0] for state in rows)
                if (
                    key == "optional"
                    and pane._opt_toggle_btn is not None
                    and pane._opt_toggle_btn.get_visible()
                ):
                    structure.append(id(pane._opt_toggle_btn))
        snapshot = self.snapshot()
        if snapshot[1] != tuple(structure):
            return False
        if snapshot != self.painted:
            return False
        if matching:
            return (
                pane.stack.get_visible_child_name() == "content"
                and pane.scrolled.get_height() > 0
                and bool(snapshot[2])
                and self.viewport_complete()
            )
        return pane.stack.get_visible_child_name() == (
            "empty_search" if pane._search_text or pane._current_filter != "all" else "empty"
        )


def seed_dependency_rows(env, owned):
    """Seed missing/optional/downloaded/ignored/aliased cases via real services."""
    parent = env.items[0][0]
    count = max(32, len(env.items))
    with record_phase("dependency.fixture_setup"):
        for index in range(count + 3):
            uid = scenario_mod_uid(env.db, env.game_id, 9000000 + index, deterministic=True)
            owned.append(uid)
            env.db.requirements.add_custom_mod_requirement(
                env.game_id,
                parent,
                uid,
                req_mod_name=f"Dependency fixture {index}",
                is_optional=index % 3 == 1,
            )
        downloaded, ignored, aliased = owned[-3:]
        env.db.requirements.set_requirement_override(env.game_id, parent, ignored, is_ignored=True)
        env.db.requirements.set_dependency_alias(env.game_id, aliased, parent, env.items[0][1])
        path = config.get_game_download_dir(env.game_id) / "dependency_fixture.zip"
        shutil.copyfile(next(iter(env.archives.values())), path)
        env.db.save_mod_metadata(env.game_id, downloaded, {"name": "Downloaded dependency fixture"})
        env.db.save_downloaded_archive(
            env.game_id, downloaded, "fixture", path.name, path.stat().st_size, ""
        )
        env.db.save_local_file(env.game_id, downloaded, path.name, str(ModStatus.DOWNLOADED))
        if len(env.items) > 1:
            other = env.items[1][0]
            env.db.requirements.add_custom_mod_requirement(env.game_id, parent, other)
            env.db.requirements.add_custom_mod_requirement(env.game_id, other, parent)


def remove_dependency_rows(env, owned):
    with record_phase("dependency.fixture_cleanup"):
        if len(env.items) > 1:
            parent, other = env.items[0][0], env.items[1][0]
            env.db.requirements.remove_custom_mod_requirement(env.game_id, parent, other)
            env.db.requirements.remove_custom_mod_requirement(env.game_id, other, parent)
        for uid in owned:
            env.db.requirements.delete_requirement(env.game_id, env.items[0][0], uid)
            env.db.requirements.remove_dependency_alias(env.game_id, uid)
            env.db.delete_mod(env.game_id, uid)
        (config.get_game_download_dir(env.game_id) / "dependency_fixture.zip").unlink(
            missing_ok=True
        )


def run_dependency_analyzer_ui_benchmark(
    window: BenchmarkUIWindow,
    mod_view: Gtk.Widget,
    env: BenchmarkEnvironment,
    watchdog: Any,
    simulate_smooth_scroll_fn: Callable[..., OperationObservation],
    fps: int = 60,
    include_actions: bool = True,
    simulate_wheel_scroll_fn: Callable[..., OperationObservation] | None = None,
    fixture_kind: str = "nonempty",
) -> dict[str, dict[str, Any]]:
    require_context(env)
    if fixture_kind not in ("empty", "nonempty"):
        raise ValueError(f"Unknown dependency fixture: {fixture_kind}")
    window.current_game = env.game_id
    owned = []
    try:
        _, setup = run_loop_background_task(
            lambda: seed_dependency_rows(env, owned) if fixture_kind == "nonempty" else None
        )
        return _run_populated_pane(
            window,
            mod_view,
            env,
            watchdog,
            simulate_smooth_scroll_fn,
            fps,
            include_actions,
            simulate_wheel_scroll_fn,
            setup,
            fixture_kind,
        )
    finally:
        if owned:
            run_loop_background_task(lambda: remove_dependency_rows(env, owned))


def _run_populated_pane(
    window,
    mod_view,
    env,
    watchdog,
    simulate_smooth_scroll_fn,
    fps,
    include_actions,
    simulate_wheel_scroll_fn,
    setup,
    fixture_kind,
):
    metrics = {}
    pane = None
    presentation = None
    frame_clock = None
    paint_handler = None
    updating = False
    with PaneOperations(watchdog, dependency_analyzer_pane) as operations:
        try:
            pane = DependencyAnalyzerPane(window=window, manager=env.manager)
            window.set_child(pane)
            presentation = DependencyPresentation(pane)

            frame_clock = window.get_frame_clock()
            if frame_clock is None:
                raise ValueError("Dependency benchmark requires a realized frame clock")
            paint_handler = frame_clock.connect_after("after-paint", presentation.after_paint)
            frame_clock.begin_updating()
            updating = True

            def refresh(action):
                previous = pane._data
                observation = operations.measure(
                    action,
                    lambda: pane._data is not previous and presentation.ready(),
                    worker=True,
                )
                data = pane._data
                if data is None or "items" not in data:
                    raise ValueError("Dependency overview is incomplete")
                if fixture_kind == "nonempty" and not data["items"]:
                    raise ValueError("Nonempty dependency fixture produced no overview rows")
                return observation, data

            observation, data = refresh(pane.refresh_data)
            items = data["items"]
            extra_rows = {key: len(data[key]) for key in ("conflicts", "aliases", "ignored_rules")}
            rows = len(items) + sum(extra_rows.values())
            expected_sections = {
                "required": sum(not i["is_optional"] and not i["is_downloaded"] for i in items),
                "optional": sum(i["is_optional"] and not i["is_downloaded"] for i in items),
                "downloaded": sum(i["is_downloaded"] for i in items),
            }
            if fixture_kind == "nonempty" and (
                not all(expected_sections.values())
                or not data["aliases"]
                or not data["ignored_rules"]
                or (len(env.items) > 1 and not data["conflicts"])
            ):
                raise ValueError("Dependency fixture did not exercise its required sections")
            metrics["Dependency Analyzer Load & Render"] = phase(observation, rows, "overview rows")
            metrics["Dependency Analyzer Drag Scroll"] = phase(
                simulate_smooth_scroll_fn(pane.scrolled, 1.5, fps), rows, "overview rows"
            )
            if simulate_wheel_scroll_fn:
                metrics["Dependency Analyzer Wheel Scroll"] = phase(
                    simulate_wheel_scroll_fn(pane.scrolled, notch_count=20, interval_s=0.025),
                    rows,
                    "overview rows",
                )
            if include_actions:
                for filter_key in ("required", "downloaded", "optional", "all"):
                    observation = operations.measure(
                        lambda key=filter_key: pane.set_filter(key),
                        lambda key=filter_key: pane._current_filter == key and presentation.ready(),
                    )
                    metrics[f"Dependency Analyzer Filter ({filter_key})"] = phase(
                        observation, 1, "filter"
                    )
                    visible = presentation.displayed_rows()
                    if (
                        rows
                        and filter_key != "all"
                        and (not visible or any(entry[1] != filter_key for entry in visible))
                    ):
                        raise ValueError("Dependency filter displayed the wrong section")
                observation = operations.measure(
                    lambda: pane._apply_search("dependency"),
                    lambda: pane._search_text == "dependency" and presentation.ready(),
                )
                metrics["Dependency Analyzer Search"] = phase(observation, 1, "query")
                matching = presentation.displayed_rows()
                if rows and (
                    not matching or any("dependency" not in entry[2] for entry in matching)
                ):
                    raise ValueError("Dependency search did not display matching fixture rows")
                operations.measure(pane._reset_search_and_filter, presentation.ready)
                if rows:
                    # A search must reach a dependency that started beyond the viewport.
                    target = next(
                        item
                        for item in reversed(items)
                        if not item["is_optional"] and not item["is_downloaded"]
                    )
                    query = str(target["req_mod_uid"]).lower()

                    def target_ready():
                        matching = presentation.displayed_rows()
                        allocated = {item[0] for item in presentation.allocated_widgets()}
                        return (
                            presentation.ready()
                            and len(matching) == 1
                            and query in matching[0][2]
                            and any(
                                record.spec is not None
                                and record.spec.key == matching[0][0]
                                and record.widget is not None
                                and id(record.widget) in allocated
                                for record in pane.visible_model
                            )
                        )

                    observation = operations.measure(
                        lambda: pane._apply_search(query), target_ready
                    )
                    metrics["Dependency Analyzer Offscreen Search"] = phase(observation, 1, "query")
                    operations.measure(pane._reset_search_and_filter, presentation.ready)
                observation, _ = refresh(lambda: pane.refresh_btn.emit("clicked"))
                metrics["Dependency Analyzer Reanalyze"] = phase(observation, rows, "overview rows")
        finally:
            if frame_clock is not None and paint_handler is not None:
                frame_clock.disconnect(paint_handler)
            if frame_clock is not None and updating:
                frame_clock.end_updating()
            if presentation is not None:
                presentation.close()
            if pane is not None:
                pane._on_destroy()
            window.set_child(mod_view)
    metrics["_meta"] = {
        "scope": f"{fixture_kind}_dependency_overview",
        "fixture_kind": fixture_kind,
        "readiness_contract": "logical-sections-painted-viewport-navigation-v1",
        "setup_wall_s": float(setup),
        "setup_scope": "additional dependency rows only; primary fixture excluded",
        "dimensions": {"overview_rows": rows, **expected_sections, **extra_rows},
        "topology_fingerprint": stable_fingerprint({**expected_sections, **extra_rows}),
    }
    return metrics
