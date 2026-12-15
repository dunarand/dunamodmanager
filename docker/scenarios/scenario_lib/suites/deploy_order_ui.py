"""Deploy-order pane workloads over the disposable production manager."""

from __future__ import annotations

# ruff: noqa: E402
import json
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from unittest.mock import patch

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from docker.scenarios.scenario_lib.benchmark_environment import BenchmarkEnvironment
from docker.scenarios.scenario_lib.benchmark_observer import (
    OperationObservation,
    observe_operation,
    run_loop_background_task,
)
from docker.scenarios.scenario_lib.benchmark_process import is_owned_process
from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import DeployOrderTier
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.views import deploy_order_view
from dunamodmanager.gui.views.deploy_order_view import DeployOrderPane

if TYPE_CHECKING:
    from dunamodmanager.core.manager import ModManager


class BenchmarkUIWindow(Gtk.Window):
    """Headless window shell hosting benchmark views and panes with explicit context."""

    current_game: str = ""
    manager: ModManager | None = None


class PaneOperations:
    """Observe real pane worker callbacks without substituting service behavior.

    The launch seam is scoped to the mounted pane modules. Callback delivery,
    including callbacks which schedule more workers, is part of completion.
    Non-cancellable work requires the benchmark's external process supervisor.
    """

    def __init__(self, watchdog: Any, *modules: Any) -> None:
        self.watchdog = watchdog
        self.modules = modules
        self.pending = 0
        self.launched = 0
        self.errors: list[Exception] = []
        self.closed = False
        self.stack = ExitStack()

    def __enter__(self):
        if not is_owned_process():
            raise RuntimeError("Pane workloads require an owned benchmark process")
        for module in self.modules:
            self.stack.enter_context(patch.object(module, "run_in_background", self.launch))
        return self

    def launch(self, task, on_success=None, on_error=None, *args, **kwargs):
        self.pending += 1
        self.launched += 1

        def success(value):
            try:
                if not self.closed and on_success:
                    on_success(value)
            except Exception as exc:
                self.errors.append(exc)
            finally:
                self.pending -= 1

        def error(exc):
            self.errors.append(exc)
            try:
                if not self.closed and on_error:
                    on_error(exc)
            finally:
                self.pending -= 1

        run_in_background(task, success, error, *args, **kwargs)

    def measure(self, action, complete=lambda: True, *, worker=False, timeout_s=30):
        before = self.launched

        def start(_success, _error):
            action()

        return observe_operation(
            start,
            is_complete=lambda: (
                (not worker or self.launched > before) and self.pending == 0 and complete()
            ),
            get_error=lambda: self.errors[0] if self.errors else None,
            watchdog=self.watchdog,
            timeout_s=timeout_s,
        )

    def __exit__(self, *_exc):
        # A failed phase must not leave workers accessing a removed DB/environment.
        self.closed = True
        try:
            if self.pending:
                observe_operation(
                    lambda _ok, _err: None,
                    is_complete=lambda: self.pending == 0,
                    watchdog=self.watchdog,
                )
        finally:
            self.stack.close()


def phase(observation: OperationObservation, count: int, unit: str) -> dict[str, Any]:
    """Retain observer timing/status without inventing resource attribution."""
    return {
        "count": count,
        "unit": unit,
        "fs_s": None,
        "db_s": None,
        "throughput": count / observation.action_s if observation.action_s else None,
        **observation.as_metrics(),
    }


def require_context(env: BenchmarkEnvironment) -> None:
    if config.get_active_game_id() != env.game_id:
        raise ValueError("Pane context differs from seeded benchmark game")


def run_deploy_order_ui_benchmark(
    window: BenchmarkUIWindow,
    mod_view: Gtk.Widget,
    env: BenchmarkEnvironment,
    watchdog: Any,
    simulate_smooth_scroll_fn: Callable[..., OperationObservation],
    fps: int = 60,
    include_mutations: bool = True,
    simulate_wheel_scroll_fn: Callable[..., OperationObservation] | None = None,
) -> dict[str, dict[str, Any]]:
    require_context(env)
    metrics = {}
    window.current_game = env.game_id

    def prepare():
        items = env.manager.get_deploy_order(env.game_id)
        orders = [
            (str(item["mod_uid"]), DeployOrderTier.HEAD, i + 1, 100 + i * 10)
            for i, item in enumerate(items)
        ]
        if orders:
            env.manager.apply_deploy_orders(env.game_id, orders, profile_id=env.profile_id)
        return tuple(str(item["mod_uid"]) for item in items)

    expected, setup_elapsed = run_loop_background_task(prepare)
    if not expected:
        return {
            "Deploy Order Load & Chunking": phase(
                OperationObservation.inapplicable("Seeded workload has no orderable files"),
                0,
                "rows",
            )
        }
    pane = None
    frame_clock = None
    paint_handler = None
    with PaneOperations(watchdog, deploy_order_view) as operations:
        try:
            pane = DeployOrderPane(window=window, manager=env.manager)
            window.set_child(pane)
            painted_records = ()

            def after_paint(_clock):
                nonlocal painted_records
                painted_records = tuple(pane.visible_model)

            frame_clock = window.get_frame_clock()
            if frame_clock is None:
                raise ValueError("Deploy-order benchmark requires a realized window frame clock")
            paint_handler = frame_clock.connect_after("after-paint", after_paint)

            def rows_ready(expected_order=None):
                ordered = tuple(str(item["mod_uid"]) for item in pane._items)
                model_order = tuple(str(record.item["mod_uid"]) for record in pane.order_model)
                visible = tuple(pane.visible_model)
                mods = [record.item for record in visible if record.item is not None]
                visible_ids = {id(item) for item in mods}
                # _bound_item validates context and scans the full item dataset.
                # Evaluate it once per bound row, never inside the model scan.
                bound_items = [pane._bound_item(row) for row in pane._row_widgets]
                allocated = []
                for row in pane._row_widgets:
                    ok, bounds = row.compute_bounds(pane.scrolled)
                    if (
                        ok
                        and row.get_height() > 0
                        and bounds.get_y() < pane.scrolled.get_height()
                        and bounds.get_y() + bounds.get_height() > 0
                    ):
                        allocated.append(row)
                return (
                    ordered == model_order
                    and (expected_order is None or ordered == expected_order)
                    and set(ordered) == set(expected)
                    and visible == painted_records
                    and pane.order_list.get_height() > 0
                    and (not mods or bool(allocated))
                    and all(item is not None and id(item) in visible_ids for item in bound_items)
                )

            observation = operations.measure(
                pane.load_orders, lambda: rows_ready(expected), worker=True
            )
            metrics["Deploy Order Load & Chunking"] = phase(observation, len(expected), "rows")
            metrics["Deploy Order Drag Scroll"] = phase(
                simulate_smooth_scroll_fn(pane.scrolled, 1.5, fps), len(expected), "rows"
            )
            if simulate_wheel_scroll_fn:
                metrics["Deploy Order Wheel Scroll"] = phase(
                    simulate_wheel_scroll_fn(pane.scrolled, notch_count=20, interval_s=0.025),
                    len(expected),
                    "rows",
                )
            if include_mutations:
                if len(expected) > 1:
                    first = pane._items[0]["mod_uid"]
                    observation = operations.measure(
                        lambda: pane._reorder_drag(0, len(pane._items) - 1),
                        lambda: pane._items[-1]["mod_uid"] == first and pane._is_dirty,
                    )
                else:
                    observation = OperationObservation.inapplicable("Requires two orderable mods")
                metrics["Deploy Order Reorder Drag"] = phase(observation, len(expected), "rows")
                observation = operations.measure(
                    pane._on_apply_changes,
                    lambda: not pane._applying_in_progress and not pane._is_dirty,
                    worker=True,
                )
                apply_phase = phase(observation, len(expected), "rows")
                observation = operations.measure(pane._on_relink_all, worker=True)
                relink_phase = phase(observation, len(expected), "rows")
                desired = {
                    str(i["mod_uid"]): (str(i["tier"]), i["order_index"]) for i in pane._items
                }
                observation = operations.measure(
                    pane._reset_orders_confirmed,
                    lambda: (
                        rows_ready()
                        and all(item["tier"] == DeployOrderTier.UNORDERED for item in pane._items)
                        and pane._is_dirty
                    ),
                )
                metrics["Deploy Order Reset Order"] = phase(observation, len(expected), "rows")
                metrics["Deploy Order Apply Changes"] = apply_phase
                metrics["Deploy Order Relink All"] = relink_phase

                def validate():
                    actual = env.db.deploy_order.get_ordered_mods(env.game_id, env.profile_id)
                    persisted = {
                        str(i["mod_uid"]): (str(i["tier"]), i["order_index"]) for i in actual
                    }
                    if any(
                        (
                            uid in persisted
                            if order[0] == DeployOrderTier.UNORDERED
                            else persisted.get(uid) != order
                        )
                        for uid, order in desired.items()
                    ):
                        raise ValueError("Applied pane orders differ from persisted profile orders")
                    checked = 0
                    for directory in env.staged_dirs.values():
                        manifest = json.loads((directory / ".dmm_manifest.json").read_text())
                        for record in manifest["deployed_files"]:
                            if record["strategy"] != "symlink" or record.get("overridden_by"):
                                continue
                            src_rel = Path(record.get("source_rel_path") or record["rel_path"])
                            if not env.plugin.deploy_order.is_orderable_path(src_rel):
                                continue
                            target = env.plugin.deployment_root / record["rel_path"]
                            source = directory / src_rel
                            if not target.is_symlink() or target.resolve() != source.resolve():
                                raise ValueError(
                                    "Relinked game files differ from deployment manifests"
                                )
                            checked += 1
                    if not checked:
                        raise ValueError("Relink produced no verifiable deployment links")

                run_loop_background_task(validate)
        finally:
            try:
                if frame_clock is not None and paint_handler is not None:
                    frame_clock.disconnect(paint_handler)
            finally:
                try:
                    if pane is not None:
                        pane._on_destroy()
                finally:
                    window.set_child(mod_view)
    from docker.scenarios.scenario_lib.benchmark_results import stable_fingerprint

    metrics["_meta"] = {
        "scope": "deploy_order_pane",
        "dimensions": {"orderable_mods": len(expected)},
        "setup_wall_s": setup_elapsed.observation.action_s,
        "setup_scope": "prepare head-tier orders before pane load; primary fixture excluded",
        "topology_fingerprint": stable_fingerprint(
            {"head_mods": len(expected), "index_start": 100, "step": 10}
        ),
    }
    return metrics
