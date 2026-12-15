"""Unit tests for UI and backend benchmark suites."""

from __future__ import annotations

# ruff: noqa: E402
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from uuid import uuid4

import pytest

from docker.scenarios.benchmark_ui_stress import _run_column_sorting_ui_benchmark
from docker.scenarios.scenario_lib.stress_generator import (
    generate_realistic_activity_events,
    seed_realistic_activity_events,
)
from docker.scenarios.scenario_lib.suites.analytics_engine import run_analytics_benchmark
from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.schema import init_schema

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def test_run_column_sorting_ui_benchmark() -> None:
    """Verify _run_column_sorting_ui_benchmark tests all sorting targets."""
    from gi.repository import Gtk

    from dunamodmanager.gui.models import ModItem
    from dunamodmanager.gui.views.mod_column_view import ModColumnView

    window = Gtk.Window()
    mod_view = ModColumnView(window=window)

    # Populate a few ModItem objects
    items = [
        ModItem(mod_uid=str(uuid4()), title="Zeta Mod", status="Enabled"),
        ModItem(mod_uid=str(uuid4()), title="Alpha Mod", status="Disabled"),
    ]
    mod_view.list_store.splice(0, 0, items)

    try:
        metrics = _run_column_sorting_ui_benchmark(mod_view, len(items), None)
        assert metrics["Mod List Column Sort (Title Asc)"]["ordered_ids"] == [
            items[1].mod_uid,
            items[0].mod_uid,
        ]
        assert metrics["Mod List Column Sort (Title Desc)"]["ordered_ids"] == [
            items[0].mod_uid,
            items[1].mod_uid,
        ]
        assert len(set(metrics["Mod List Column Sort (Status)"]["ordered_statuses"])) == 2
    finally:
        window.destroy()


def test_run_analytics_benchmark() -> None:
    """Verify run_analytics_benchmark executes analytical aggregations and returns metrics."""
    metrics = run_analytics_benchmark(count=10, game_id="test_game")
    assert isinstance(metrics, dict)
    assert "Analytics Manifest Scan" in metrics
    assert "Analytics Category Aggregation" in metrics
    assert "Analytics Leaderboards Ranking" in metrics
    assert "Analytics Adaptive Histograms" in metrics
    assert "Analytics Game Report Full" in metrics

    report_metric = metrics["Analytics Game Report Full"]
    assert report_metric["count"] == 10
    assert report_metric["elapsed_s"] > 0


def test_seed_realistic_activity_events(tmp_path: Path) -> None:
    """Verify generate_realistic_activity_events and seed_realistic_activity_events."""
    db_file = tmp_path / "test_seed_activity.sqlite"
    conn_mgr = ConnectionManager(db_file)
    init_schema(conn_mgr)
    db_mgr = DatabaseManager(db_file)

    events = generate_realistic_activity_events(count=60, game_domain="test_game", seed=123)
    assert len(events) == 60

    # Ensure rich text formats are present across events
    has_bbcode = any("[b]" in str(e["description"]) for e in events)
    has_markdown = any(
        "###" in str(e["description"]) or "- **" in str(e["description"]) for e in events
    )
    has_html = any(
        "<b>" in str(e["description"]) or "<ul>" in str(e["description"]) for e in events
    )
    assert has_bbcode
    assert has_markdown
    assert has_html

    # Ensure category diversity
    categories = {e["category_name"] for e in events}
    assert "UPDATE" in categories
    assert "OPTIONAL" in categories
    assert "MAIN" in categories

    # Seed into database
    inserted = seed_realistic_activity_events(db_mgr, count=60, game_domain="test_game", seed=123)
    assert len(inserted) == 60

    feed = db_mgr.get_activity_feed("test_game")
    assert len(feed) == 60
    assert feed[0]["game_id"] == "test_game"
