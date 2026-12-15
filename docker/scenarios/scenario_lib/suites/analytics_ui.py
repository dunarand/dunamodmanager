"""Analytics pane ingestion and direct Cairo export over seeded engine data."""

from __future__ import annotations

# ruff: noqa: E402
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from docker.scenarios.scenario_lib.benchmark_environment import BenchmarkEnvironment
from docker.scenarios.scenario_lib.benchmark_observer import (
    OperationObservation,
    run_loop_background_task,
)
from docker.scenarios.scenario_lib.suites.deploy_order_ui import (
    BenchmarkUIWindow,
    PaneOperations,
    phase,
    require_context,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.gui.drawing.card_renderer import CardRenderer
from dunamodmanager.gui.views.analytics import analytics_view, card_studio_view
from dunamodmanager.gui.views.analytics.analytics_view import ModAnalyticsPane

if TYPE_CHECKING:
    from dunamodmanager.core.analytics.models import ModlistAnalyticsReport


def validate_report(
    report: ModlistAnalyticsReport | None, env: BenchmarkEnvironment, dimensions: dict[str, Any]
) -> ModlistAnalyticsReport:
    if report is None:
        raise ValueError("Analytics report does not describe the seeded game and mod count")
    categories = dimensions["categories"]
    if report.game_domain != env.game_id or report.total_mods != len(env.items):
        raise ValueError("Analytics report does not describe the seeded game and mod count")
    if {c.category_name: c.mod_count for c in report.categories} != categories:
        raise ValueError("Analytics categories differ from fixture dimensions")
    if {b.bin_name: b.frequency for b in report.timeline_bins} != dimensions["timeline"]:
        raise ValueError("Analytics timeline does not cover fixture mods")
    if {s.source_type: s.mod_count for s in report.source_composition if s.mod_count} != {
        ModSourceType.NEXUS: len(env.items)
    }:
        raise ValueError("Analytics source composition does not cover fixture mods")
    if not report.file_types or not report.raw_file_counts:
        raise ValueError("Analytics file charts have no staged fixture data")
    if sum(b.frequency for b in report.file_bins) != len(report.raw_file_counts):
        raise ValueError("Analytics file histogram differs from staged file population")
    remaining = dict(dimensions["extensions"])
    known_types = 0
    other_count = 0
    for item in report.file_types:
        if item.extension in remaining:
            known_types += 1
            if remaining.pop(item.extension) != item.file_count:
                raise ValueError("Analytics file types differ from deployed manifest records")
        elif item.extension == translate("ui.analytics.tech.file_type_other"):
            other_count += item.file_count
        else:
            raise ValueError("Analytics file types differ from deployed manifest records")
    if known_types != min(7, len(dimensions["extensions"])) or other_count != sum(
        remaining.values()
    ):
        raise ValueError("Analytics file-type chart omits deployed manifest records")
    if sorted(report.raw_file_counts) != dimensions["file_counts"]:
        raise ValueError("Analytics file counts differ from deployed manifest records")
    if report.storage.total_archives != dimensions["download_files"]:
        raise ValueError("Analytics storage differs from fixture archive count")
    return report


def run_analytics_ui_benchmark(
    window: BenchmarkUIWindow,
    mod_view: Gtk.Widget,
    env: BenchmarkEnvironment,
    watchdog: Any,
    fps: int = 60,
    include_canvas_export: bool = True,
) -> dict[str, dict[str, Any]]:
    require_context(env)

    def prepare():
        categories = Counter()
        env.db.save_categories(
            env.game_id, [{"category_id": i, "name": f"Fixture category {i}"} for i in range(1, 5)]
        )
        with env.db.get_connection() as conn:
            for i, (uid, _title, _file) in enumerate(env.items):
                category = i % 4 + 1
                categories[f"Fixture category {category}"] += 1
                conn.execute(
                    "UPDATE mod_metadata SET category_id=?, updated_timestamp=? "
                    "WHERE game_id=? AND mod_uid=?",
                    (category, 1600000000 + i * 86400, env.game_id, uid),
                )
        extensions = Counter()
        file_counts = []
        for directory in env.staged_dirs.values():
            manifest = json.loads((directory / ".dmm_manifest.json").read_text())
            records = manifest["deployed_files"]
            if records:
                file_counts.append(len(records))
            for record in records:
                extensions[Path(record["rel_path"]).suffix.lower() or "(no ext)"] += 1
        downloads = list(config.get_game_download_dir(env.game_id).iterdir())
        return {
            "categories": dict(categories),
            "timeline": dict(
                Counter(
                    str(datetime.fromtimestamp(1600000000 + i * 86400, timezone.utc).year)
                    for i in range(len(env.items))
                )
            ),
            "extensions": dict(extensions),
            "file_counts": sorted(file_counts),
            "download_files": sum(
                p.is_file() and not p.name.endswith((".part", ".tmp", ".crdownload"))
                for p in downloads
            ),
        }

    categories, setup_elapsed = run_loop_background_task(prepare)
    metrics = {}
    pane = None
    with PaneOperations(watchdog, analytics_view, card_studio_view) as operations:
        try:
            pane = ModAnalyticsPane(window=window, manager=env.manager)
            previous = pane._current_report

            def load():
                window.set_child(pane)
                pane.load_analytics(force_refresh=True)

            observation = operations.measure(
                load,
                lambda: (
                    pane._current_report is not None
                    and pane._current_report is not previous
                    and pane._loading_generation is None
                ),
                worker=True,
            )
            report = validate_report(pane._current_report, env, categories)
            metrics["Analytics View Load & Ingestion"] = phase(
                observation, report.total_mods, "mods"
            )
            for button, mode in ((pane.btn_mode_tech, "tech"), (pane.btn_mode_studio, "studio")):
                observation = operations.measure(
                    lambda button=button: button.set_active(True),
                    lambda mode=mode: pane.view_stack.get_visible_child_name() == mode,
                )
                metrics[f"Analytics Mode Switch ({mode})"] = phase(observation, 1, "switch")
            metrics["Analytics Cairo Charts Redraw"] = phase(
                OperationObservation.inapplicable(
                    "On-screen chart draw/presentation completion is not observed"
                ),
                7,
                "charts",
            )
            cover = pane.card_studio.get_active_cover_pixbuf()
            if include_canvas_export:

                def render():
                    surface = CardRenderer.render_to_surface(report, pane.card_studio.config, cover)
                    if surface.get_width() <= 0 or surface.get_height() <= 0:
                        raise ValueError("Cairo export produced an empty surface")

                observation = operations.measure(render)
                metrics["Analytics Card Studio Cairo Render"] = phase(observation, 1, "surface")
                metrics["Analytics Cover Artwork"] = phase(
                    OperationObservation.inapplicable(
                        "Synthetic plugin has no cover artwork"
                        if cover is None
                        else "Cover loaded before direct surface export; presentation unmeasured"
                    ),
                    0,
                    "covers",
                )
        finally:
            if pane is not None:
                pane._on_destroy()
            window.set_child(mod_view)
    from docker.scenarios.scenario_lib.benchmark_results import stable_fingerprint

    metrics["_meta"] = {
        "scope": "analytics_pane_and_cairo_surface_export",
        "dimensions": {"analytics_inputs": categories},
        "setup_wall_s": setup_elapsed.observation.action_s,
        "setup_scope": "category/timeline enrichment and manifest census; pane mounting excluded",
        "topology_fingerprint": stable_fingerprint(categories),
    }
    return metrics
