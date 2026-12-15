"""Unit tests for the analytics collector, models, and color extractor."""

import os
from pathlib import Path
from uuid import uuid4

import pytest

from dunamodmanager.core.analytics.collector import AnalyticsCollector
from dunamodmanager.core.analytics.color_extractor import PaletteExtractor
from dunamodmanager.core.analytics.models import RGBA
from dunamodmanager.core.config import config
from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.schema import init_schema
from dunamodmanager.core.models.enums import ModSourceType
from tests.unit.identity_support import seed_identity


@pytest.fixture
def sample_conn_mgr(tmp_path: Path) -> ConnectionManager:
    """Creates a temporary SQLite database initialized with DMM schema."""
    db_file = tmp_path / "test_dmm.sqlite"
    mgr = ConnectionManager(db_file)
    init_schema(mgr)
    return mgr


def test_rgba_conversions_and_wcag():
    """Verify hex parsing, serialization, and WCAG contrast ratio calculations."""
    c_white = RGBA.from_hex("#ffffff")
    assert c_white.r == 1.0 and c_white.g == 1.0 and c_white.b == 1.0
    assert c_white.to_hex() == "#ffffff"

    c_black = RGBA.from_hex("#000000")
    assert c_black.r == 0.0 and c_black.g == 0.0 and c_black.b == 0.0
    assert c_black.to_hex() == "#000000"

    # Contrast ratio of black against white is 21:1
    contrast = c_white.contrast_ratio(c_black)
    assert contrast >= 20.0

    # 3-char shorthand
    c_blue = RGBA.from_hex("#00f")
    assert c_blue.b == 1.0 and c_blue.r == 0.0


def test_analytics_collector_empty_db(sample_conn_mgr: ConnectionManager):
    """Verify collector handles empty databases without crashing or division by zero."""
    collector = AnalyticsCollector(sample_conn_mgr)
    report = collector.collect_game_report("test_game")

    assert report.game_domain == "test_game"
    assert report.total_mods == 0
    assert report.enabled_mods == 0
    assert report.disabled_mods == 0
    assert len(report.categories) == 0
    assert len(report.file_bins) == 0
    assert report.storage.total_archive_bytes == 0
    assert report.superlatives.keystone_mod_uid is None


@pytest.mark.parametrize("scope", ["game", "library"])
@pytest.mark.parametrize("custom_staging", [False, True], ids=["default", "custom"])
def test_collect_report_does_not_create_missing_directories(
    sample_conn_mgr: ConnectionManager, test_plugin, tmp_path: Path, scope, custom_staging
):
    game_id = test_plugin.domain_name
    staging = config.staging_root / test_plugin.game_id
    if custom_staging:
        staging = tmp_path / "custom_staging" / game_id
        test_plugin.staging_root = staging

    downloads = config.downloaded_mods_root / test_plugin.game_id
    assert not staging.exists()
    assert not downloads.exists()
    _seed_local_files(
        sample_conn_mgr, [("47518417-6a11-505e-9fb1-86d2f3fda37c", "mod.zip", "Disabled")]
    )

    collector = AnalyticsCollector(sample_conn_mgr)
    report = (
        collector.collect_game_report(game_id)
        if scope == "game"
        else collector.collect_library_report()
    )

    assert report.total_mods == 1
    assert report.enabled_mods == 0
    assert report.disabled_mods == 1
    assert report.storage.staged_bytes == 0
    assert report.storage.total_archives == 0
    assert not staging.exists()
    assert not downloads.exists()


def test_analytics_collector_populated_db(sample_conn_mgr: ConnectionManager):
    """Verify analytical queries on populated test database."""
    with sample_conn_mgr.get_connection() as conn:
        cursor = conn.cursor()
        game_id = "test_game"

        # Insert categories
        cursor.execute(
            "INSERT INTO game_categories (game_id, category_id, name) VALUES (?, ?, ?)",
            (game_id, 1, "Script Extenders"),
        )
        cursor.execute(
            "INSERT INTO game_categories (game_id, category_id, name) VALUES (?, ?, ?)",
            (game_id, 2, "Visuals & Appearance"),
        )

        # Insert mod metadata
        meta_sql = (
            "INSERT INTO mod_metadata (game_id, mod_uid, name, version, author, category_id, "
            "updated_timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)"
        )
        seed_identity(cursor.connection, "2083affc-e827-5049-84f5-f62d6af5638d", game_id)
        cursor.execute(
            meta_sql,
            (
                game_id,
                "2083affc-e827-5049-84f5-f62d6af5638d",
                "Core Framework",
                "1.0",
                "VeteranDev",
                1,
                1500000000,
            ),
        )
        seed_identity(cursor.connection, "6edc24a9-c96f-5312-b38c-ac2ea002d118", game_id)
        cursor.execute(
            meta_sql,
            (
                game_id,
                "6edc24a9-c96f-5312-b38c-ac2ea002d118",
                "Cyber Hair",
                "2.0",
                "StylistAuthor",
                2,
                1700000000,
            ),
        )

        # Insert local files (packages)
        seed_identity(cursor.connection, "2083affc-e827-5049-84f5-f62d6af5638d", game_id)
        cursor.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            (game_id, "2083affc-e827-5049-84f5-f62d6af5638d", "framework.zip", "Enabled"),
        )
        seed_identity(cursor.connection, "6edc24a9-c96f-5312-b38c-ac2ea002d118", game_id)
        cursor.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            (game_id, "6edc24a9-c96f-5312-b38c-ac2ea002d118", "hair_pt1.zip", "Enabled"),
        )
        seed_identity(cursor.connection, "6edc24a9-c96f-5312-b38c-ac2ea002d118", game_id)
        cursor.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            (game_id, "6edc24a9-c96f-5312-b38c-ac2ea002d118", "hair_pt2.zip", "Enabled"),
        )

        # Insert archives
        arch_sql = (
            "INSERT INTO downloaded_archives (game_id, mod_uid, file_id, file_name, file_size) "
            "VALUES (?, ?, ?, ?, ?)"
        )
        seed_identity(cursor.connection, "2083affc-e827-5049-84f5-f62d6af5638d", game_id)
        cursor.execute(
            arch_sql,
            (game_id, "2083affc-e827-5049-84f5-f62d6af5638d", "f1", "framework.zip", 5000000),
        )
        seed_identity(cursor.connection, "6edc24a9-c96f-5312-b38c-ac2ea002d118", game_id)
        cursor.execute(
            arch_sql, (game_id, "6edc24a9-c96f-5312-b38c-ac2ea002d118", "f2", "hair.zip", 15000000)
        )

        # Insert requirements (mod2 requires mod1)
        req_sql = (
            "INSERT INTO mod_requirements "
            "(game_id, mod_uid, req_mod_uid, req_mod_name, is_external) "
            "VALUES (?, ?, ?, ?, ?)"
        )
        seed_identity(cursor.connection, "6edc24a9-c96f-5312-b38c-ac2ea002d118", game_id)
        seed_identity(cursor.connection, "2083affc-e827-5049-84f5-f62d6af5638d", game_id)
        cursor.execute(
            req_sql,
            (
                game_id,
                "6edc24a9-c96f-5312-b38c-ac2ea002d118",
                "2083affc-e827-5049-84f5-f62d6af5638d",
                "Core Framework",
                0,
            ),
        )
        conn.commit()

    collector = AnalyticsCollector(sample_conn_mgr)
    report = collector.collect_game_report(game_id)

    assert report.total_mods == 2
    assert report.enabled_mods == 2
    assert report.disabled_mods == 0

    # Categories
    assert len(report.categories) == 2
    cat_names = {c.category_name for c in report.categories}
    assert "Script Extenders" in cat_names
    assert "Visuals & Appearance" in cat_names

    # Storage
    assert report.storage.total_archives == 2
    assert report.storage.total_archive_bytes == 20000000
    assert report.storage.largest_archive_bytes == 15000000

    assert sorted(report.raw_file_counts) == [1, 2]
    assert sum(bin.frequency for bin in report.file_bins) == 2
    assert report.superlatives.keystone_mod_uid == "2083affc-e827-5049-84f5-f62d6af5638d"

    lbs = report.leaderboards
    assert len(lbs.top_disk_footprint) == 2
    assert lbs.top_disk_footprint[0].mod_uid == "6edc24a9-c96f-5312-b38c-ac2ea002d118"
    assert lbs.top_disk_footprint[0].rank == 1
    assert len(lbs.top_depended_upon) == 1
    assert lbs.top_depended_upon[0].mod_uid == "2083affc-e827-5049-84f5-f62d6af5638d"
    assert len(lbs.top_dependencies) == 1
    assert lbs.top_dependencies[0].mod_uid == "6edc24a9-c96f-5312-b38c-ac2ea002d118"


def test_palette_extractor_fallback():
    """Verify palette extractor returns safe themes when file does not exist."""
    theme = PaletteExtractor.generate_theme_from_palette([])
    assert theme.name == "Default Dark"
    assert theme.text_primary.luminance > 0.8


def test_palette_extractor_pixbuf_downsampling_and_vibrancy():
    """Verify downscaled pixbuf extraction speed and vibrant accent generation."""
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    # Create a 200x200 sample pixbuf
    pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 200, 200)
    palette = PaletteExtractor.extract_from_pixbuf(pixbuf)
    assert len(palette) > 0

    # Test vibrancy boosting on muted palette
    muted_palette = [
        RGBA(0.3, 0.35, 0.45),
        RGBA(0.1, 0.12, 0.15),
        RGBA(0.2, 0.4, 0.35),
    ]
    derived = PaletteExtractor.generate_theme_from_palette(muted_palette)
    assert derived.name == "Artwork Derived"
    # Primary accent should be saturated and contrast well against card surface
    assert derived.primary_accent.contrast_ratio(derived.card_surface) >= 2.0


def test_stat_descriptors_and_resolution():
    """Verify statistical descriptor generation and priority resolution."""
    from dunamodmanager.core.analytics.models import (
        CategoryStat,
        HistogramBin,
        ModlistAnalyticsReport,
        StorageStats,
        Superlatives,
    )
    from dunamodmanager.core.analytics.stats import (
        DEFAULT_STAT_KEYS,
        compute_all_stat_descriptors,
        resolve_stat_descriptors,
    )

    test_report = ModlistAnalyticsReport(
        game_domain="test_game",
        game_display_name="Test Game",
        total_mods=50,
        enabled_mods=45,
        disabled_mods=5,
        categories=[CategoryStat("Visuals", 30, 28, 60.0)],
        file_bins=[HistogramBin("1 archive", 1, 30)],
        storage=StorageStats(
            total_archive_bytes=1000000,
            total_archives=20,
            largest_archive_bytes=200000,
            staged_bytes=3000000,
            dedup_saved_bytes=500000,
        ),
        superlatives=Superlatives(
            keystone_mod_uid="k_mod",
            keystone_mod_name="Keystone",
            keystone_dependent_count=12,
            veteran_mod_uid="v_mod",
            veteran_mod_name="Veteran",
            veteran_updated_timestamp=1000,
            top_creator_name="AuthorX",
            top_creator_mod_count=8,
        ),
    )

    descriptors = compute_all_stat_descriptors(test_report)
    assert "favorite_category" in descriptors
    assert "keystone_mod" in descriptors
    assert descriptors["keystone_mod"].value == "Keystone"

    default_stats = resolve_stat_descriptors(test_report, max_stats=6)
    assert [s.key for s in default_stats] == list(DEFAULT_STAT_KEYS)
    assert "deployment_health" not in descriptors

    custom_stats = resolve_stat_descriptors(
        test_report, max_stats=4, user_selected_keys=["keystone_mod", "top_creator"]
    )
    assert [s.key for s in custom_stats] == ["keystone_mod", "top_creator"]
    assert resolve_stat_descriptors(test_report, user_selected_keys=[]) == []


def test_library_analytics_defaults_rank_enabled_games_and_handle_missing_stats():
    from dunamodmanager.core.analytics.models import GameSummaryMetric, ModlistAnalyticsReport
    from dunamodmanager.core.analytics.stats import leading_games, resolve_stat_descriptors

    games = [
        GameSummaryMetric("first_game", "First Game", 40, 3, 7, 0, 0, 0, 0),
        GameSummaryMetric("second_game", "Second Game", 15, 12, 1, 0, 0, 0, 0),
        GameSummaryMetric("third_game", "Third Game", 2, 0, 2, 0, 0, 0, 0),
    ]
    library = ModlistAnalyticsReport(
        "all_games", "All Managed Games", 57, 15, 10, library_summaries=games
    )
    assert [g.game_id for g in leading_games(library)] == ["second_game", "first_game"]
    assert [(stat.key, stat.value) for stat in resolve_stat_descriptors(library)] == [
        ("active_ratio", "15"),
        ("managed_games", "3"),
        ("leading_games", games[1].display_name),
    ]
    assert resolve_stat_descriptors(library, user_selected_keys=["staged_assets"]) == []

    library.library_summaries = games[:1]
    assert [stat.key for stat in resolve_stat_descriptors(library)] == [
        "active_ratio",
        "managed_games",
    ]


def test_adaptive_file_bins_calculation():
    """Verify adaptive dynamic binning with empty, small, uniform, and log-scale distributions."""
    # 1. Empty distribution
    assert AnalyticsCollector.calculate_adaptive_file_bins([]) == []

    # 2. Single value / uniform count
    uniform_bins = AnalyticsCollector.calculate_adaptive_file_bins([1, 1, 1, 1])
    assert len(uniform_bins) == 1
    assert uniform_bins[0].bin_name == "1 file"
    assert uniform_bins[0].frequency == 4

    uniform_multi = AnalyticsCollector.calculate_adaptive_file_bins([5, 5])
    assert len(uniform_multi) == 1
    assert uniform_multi[0].bin_name == "5 files"
    assert uniform_multi[0].frequency == 2

    # 3. Small discrete set (<= 4 unique values)
    discrete_bins = AnalyticsCollector.calculate_adaptive_file_bins([1, 1, 2, 3])
    assert len(discrete_bins) == 3
    assert discrete_bins[0].bin_name == "1 file"
    assert discrete_bins[0].frequency == 2
    assert discrete_bins[1].bin_name == "2 files"
    assert discrete_bins[1].frequency == 1
    assert discrete_bins[2].bin_name == "3 files"
    assert discrete_bins[2].frequency == 1

    # 4. Wide log-scale distribution
    wide_counts = [1, 1, 2, 5, 8, 12, 15, 25, 40, 120, 450]
    wide_bins = AnalyticsCollector.calculate_adaptive_file_bins(wide_counts)
    assert 3 <= len(wide_bins) <= 7
    # Frequency sum must equal total number of items
    assert sum(b.frequency for b in wide_bins) == len(wide_counts)
    # Sort orders must be sequential starting at 1

    # 5. Sparse high-end distribution with gaps: zero-frequency bins must be pruned/merged
    sparse_gaps = [1] * 751 + [2] * 73 + [3] * 10 + [4] * 8 + [5] * 4 + [7] * 1 + [10] * 2
    sparse_bins = AnalyticsCollector.calculate_adaptive_file_bins(sparse_gaps)
    assert len(sparse_bins) == 4
    # Ensure zero empty bins
    assert all(b.frequency > 0 for b in sparse_bins)
    assert sparse_bins[0].bin_name == "1 file"
    assert sparse_bins[0].frequency == 751
    assert sparse_bins[1].bin_name == "2-4 files"
    assert sparse_bins[1].frequency == 91
    assert sparse_bins[2].bin_name == "5-6 files"
    assert sparse_bins[2].frequency == 4
    assert sparse_bins[3].bin_name == "7-10 files"
    assert sparse_bins[3].frequency == 3
    assert [b.sort_order for b in wide_bins] == list(range(1, len(wide_bins) + 1))


def test_storage_stats_with_hardlinks(tmp_path: Path, sample_conn_mgr):
    """Verify storage calculation measures staging folder and hardlink deduplication."""
    collector = AnalyticsCollector(sample_conn_mgr)

    # Create dummy staging folder with files
    staging_dir = config.get_game_staging_dir("test_game")
    mod_a = staging_dir / "2df141d1-4517-5148-8259-ba73a581f972"
    mod_a.mkdir()
    f1 = mod_a / "file1.bin"
    f1.write_bytes(b"A" * 1024)  # 1 KB

    # Create hardlink in another directory
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    f1_link = game_dir / "file1_deployed.bin"
    os.link(f1, f1_link)

    # Normal standalone file (nlink == 1)
    f2 = mod_a / "file2.bin"
    f2.write_bytes(b"B" * 2048)  # 2 KB

    stats = collector.collect_game_report("test_game").storage
    assert stats.staged_bytes == 3072  # 1 KB + 2 KB
    assert stats.dedup_saved_bytes == 1024  # f1 has nlink == 2


def _write_manifest(staging_dir: Path, folder: str, mod_uid: str, rel_paths: list[str]) -> None:
    import json

    mod_dir = staging_dir / folder
    mod_dir.mkdir(parents=True, exist_ok=True)
    payload = {"mod_uid": mod_uid, "deployed_files": [{"rel_path": p} for p in rel_paths]}
    (mod_dir / ".dmm_manifest.json").write_text(json.dumps(payload), encoding="utf-8")


def _seed_local_files(conn_mgr: ConnectionManager, rows: list[tuple[str, str, str]]) -> None:
    with conn_mgr.get_connection() as conn:
        for mid, _, _ in rows:
            seed_identity(conn, mid, "test_game")
        conn.executemany(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            [("test_game", mid, fname, status) for mid, fname, status in rows],
        )
        conn.commit()


def test_file_type_distribution_from_manifests(sample_conn_mgr):
    """Deployed extensions are counted from manifests, sorted by frequency, with no-ext label."""
    staging = config.get_game_staging_dir("test_game")
    _write_manifest(
        staging,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "fb7fbba6-1b79-56d8-98b1-bad664a5b460",
        ["archive/pc/mod/a.archive", "r6/scripts/x.reds"],
    )
    _write_manifest(
        staging,
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "96917f49-1c44-5103-a54f-0f163df478bb",
        ["archive/pc/mod/b.ARCHIVE", "bin/README"],
    )

    dist = AnalyticsCollector(sample_conn_mgr).collect_game_report("test_game").file_types
    assert len(dist) == 3
    assert dist[0].extension == ".archive"
    assert dist[0].file_count == 2
    assert dist[0].percentage == 50.0
    assert {d.extension for d in dist[1:]} == {".reds", "(no ext)"}


def test_file_type_distribution_groups_tail_into_other(sample_conn_mgr):
    """More than 7 extensions collapse the long tail into a single 'Other' bucket."""
    staging = config.get_game_staging_dir("test_game")
    _write_manifest(
        staging,
        "2df141d1-4517-5148-8259-ba73a581f972",
        "fb7fbba6-1b79-56d8-98b1-bad664a5b460",
        [f"f{i}.e{i}" for i in range(10)],
    )

    dist = AnalyticsCollector(sample_conn_mgr).collect_game_report("test_game").file_types
    assert len(dist) == 8
    assert dist[-1].file_count == 3
    assert sum(d.file_count for d in dist) == 10


def test_file_type_distribution_skips_malformed_and_falls_back(sample_conn_mgr):
    """Corrupt manifests are ignored; with no usable manifests the local_files table is used."""
    staging = config.get_game_staging_dir("test_game")
    bad = staging / "broken"
    bad.mkdir(parents=True)
    (bad / ".dmm_manifest.json").write_text("{not json", encoding="utf-8")
    _seed_local_files(
        sample_conn_mgr,
        [
            ("aa28c91d-6eaa-5f16-9034-419d9585236d", "pack.zip", "Enabled"),
            ("45688498-368f-55af-bbdd-d7725b902bfc", "x.7z", "Enabled"),
        ],
    )

    dist = AnalyticsCollector(sample_conn_mgr).collect_game_report("test_game").file_types
    assert {d.extension for d in dist} == {".zip", ".7z"}


def test_file_type_distribution_empty(sample_conn_mgr):
    """No manifests and no DB rows yields an empty distribution."""
    dist = AnalyticsCollector(sample_conn_mgr).collect_game_report("test_game").file_types
    assert dist == []


def test_collect_library_report_cross_game_aggregation(
    sample_conn_mgr: ConnectionManager, monkeypatch: pytest.MonkeyPatch
):
    """Verify library report properly aggregates superlatives and leaderboards."""
    from unittest.mock import MagicMock

    from dunamodmanager.core.plugins.registry import plugin_registry

    p1 = MagicMock()
    p1.game_id = "test_game_1"
    p1.domain_name = "test_game_1"
    p1.display_name = "Test Game 1"
    p1.is_configured = True
    p2 = MagicMock()
    p2.game_id = "test_game_2"
    p2.domain_name = "test_game_2"
    p2.display_name = "Test Game 2"
    p2.is_configured = True
    monkeypatch.setattr(plugin_registry, "get_all_plugins", lambda: [p1, p2])

    with sample_conn_mgr.get_connection() as conn:
        cursor = conn.cursor()
        # Seed test_game_1
        seed_identity(cursor.connection, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "test_game_1")
        cursor.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, author, updated_timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "test_game_1",
                "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
                "Game1 Keystone",
                "CreatorA",
                1500,
            ),
        )
        seed_identity(cursor.connection, "9843189b-edb8-51dc-be40-602089fb1754", "test_game_1")
        cursor.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, author, updated_timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "test_game_1",
                "9843189b-edb8-51dc-be40-602089fb1754",
                "Game1 Veteran",
                "CreatorA",
                500,
            ),
        )
        seed_identity(cursor.connection, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "test_game_1")
        cursor.execute(
            "INSERT INTO downloaded_archives (game_id, mod_uid, file_id, file_name, file_size) "
            "VALUES (?, ?, ?, ?, ?)",
            ("test_game_1", "8d5699c8-8534-5c29-9f9f-17eb2662aae8", 1001, "arch1.zip", 500000000),
        )
        seed_identity(cursor.connection, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "test_game_1")
        cursor.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            ("test_game_1", "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "data.pak", "Enabled"),
        )
        seed_identity(cursor.connection, "9843189b-edb8-51dc-be40-602089fb1754", "test_game_1")
        seed_identity(cursor.connection, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "test_game_1")
        cursor.execute(
            "INSERT INTO mod_requirements (game_id, mod_uid, req_mod_uid, is_external) "
            "VALUES (?, ?, ?, ?)",
            (
                "test_game_1",
                "9843189b-edb8-51dc-be40-602089fb1754",
                "8d5699c8-8534-5c29-9f9f-17eb2662aae8",
                0,
            ),
        )

        # Seed test_game_2 (larger archive, more dependents, more mods by CreatorB)
        seed_identity(cursor.connection, "15d1ed71-0276-5632-8a50-73447bf8d6fb", "test_game_2")
        cursor.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, author, updated_timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "test_game_2",
                "15d1ed71-0276-5632-8a50-73447bf8d6fb",
                "Game2 Keystone",
                "CreatorB",
                2000,
            ),
        )
        seed_identity(cursor.connection, "31b31562-6b59-5acc-bb3f-89c86a2a9dae", "test_game_2")
        cursor.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, author, updated_timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "test_game_2",
                "31b31562-6b59-5acc-bb3f-89c86a2a9dae",
                "Game2 Other",
                "CreatorB",
                2500,
            ),
        )
        seed_identity(cursor.connection, "16f9c2ab-bc2d-58a2-9b29-41ae8ce22571", "test_game_2")
        cursor.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, author, updated_timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "test_game_2",
                "16f9c2ab-bc2d-58a2-9b29-41ae8ce22571",
                "Game2 Third",
                "CreatorB",
                3000,
            ),
        )
        seed_identity(cursor.connection, "15d1ed71-0276-5632-8a50-73447bf8d6fb", "test_game_2")
        cursor.execute(
            "INSERT INTO downloaded_archives (game_id, mod_uid, file_id, file_name, file_size) "
            "VALUES (?, ?, ?, ?, ?)",
            ("test_game_2", "15d1ed71-0276-5632-8a50-73447bf8d6fb", 2001, "arch2.zip", 900000000),
        )
        seed_identity(cursor.connection, "15d1ed71-0276-5632-8a50-73447bf8d6fb", "test_game_2")
        cursor.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            ("test_game_2", "15d1ed71-0276-5632-8a50-73447bf8d6fb", "model.mesh", "Enabled"),
        )
        seed_identity(cursor.connection, "31b31562-6b59-5acc-bb3f-89c86a2a9dae", "test_game_2")
        seed_identity(cursor.connection, "15d1ed71-0276-5632-8a50-73447bf8d6fb", "test_game_2")
        cursor.execute(
            "INSERT INTO mod_requirements (game_id, mod_uid, req_mod_uid, is_external) "
            "VALUES (?, ?, ?, ?)",
            (
                "test_game_2",
                "31b31562-6b59-5acc-bb3f-89c86a2a9dae",
                "15d1ed71-0276-5632-8a50-73447bf8d6fb",
                0,
            ),
        )
        seed_identity(cursor.connection, "16f9c2ab-bc2d-58a2-9b29-41ae8ce22571", "test_game_2")
        seed_identity(cursor.connection, "15d1ed71-0276-5632-8a50-73447bf8d6fb", "test_game_2")
        cursor.execute(
            "INSERT INTO mod_requirements (game_id, mod_uid, req_mod_uid, is_external) "
            "VALUES (?, ?, ?, ?)",
            (
                "test_game_2",
                "16f9c2ab-bc2d-58a2-9b29-41ae8ce22571",
                "15d1ed71-0276-5632-8a50-73447bf8d6fb",
                0,
            ),
        )

    collector = AnalyticsCollector(sample_conn_mgr)
    report = collector.collect_library_report()

    assert report.game_domain == "all_games"
    assert [
        (row.game_id, row.total_mods, row.archive_bytes) for row in report.library_summaries
    ] == [
        (p1.game_id, 1, 500000000),
        (p2.game_id, 1, 900000000),
    ]
    # Largest archive across games
    assert report.superlatives.largest_mod_bytes == 900000000
    assert report.superlatives.largest_mod_name == "Game2 Keystone"
    # Oldest timestamp across games
    assert report.superlatives.veteran_updated_timestamp == 500
    assert report.superlatives.veteran_mod_name == "Game1 Veteran"
    # Top creator across games (CreatorB has 3 mods)
    assert report.superlatives.top_creator_name == "CreatorB"
    assert report.superlatives.top_creator_mod_count == 3
    # Keystone across games (mod 201 has 2 dependents)
    assert report.superlatives.keystone_mod_uid == "15d1ed71-0276-5632-8a50-73447bf8d6fb"
    assert report.superlatives.keystone_dependent_count == 2
    # Leaderboards populated
    assert len(report.leaderboards.top_disk_footprint) > 0
    assert (
        report.leaderboards.top_disk_footprint[0].mod_uid == "15d1ed71-0276-5632-8a50-73447bf8d6fb"
    )
    # File types populated
    assert len(report.file_types) > 0


def test_analytics_collector_source_composition(sample_conn_mgr: ConnectionManager):
    """Verify source composition aggregates across Nexus, Thunderstore, GitHub, and Offsite."""
    game_id = "test_game"
    with sample_conn_mgr.get_connection() as conn:
        cursor = conn.cursor()
        nexus, thunderstore, github, offsite, local = (str(uuid4()) for _ in range(5))
        for uid, source, raw in (
            (nexus, "nexus", "9999"),
            (thunderstore, "thunderstore", "author/pkg"),
            (github, "github", "author/project"),
            (offsite, "offsite", None),
            (local, "offsite", None),
        ):
            seed_identity(conn, uid, game_id, source=source, raw=raw)
        files = [
            (game_id, nexus, "nexus_file.zip", "Enabled"),
            (game_id, thunderstore, "ts_file.zip", "Enabled"),
            (game_id, github, "gh_file.zip", "Enabled"),
            (game_id, offsite, "offsite_file.zip", "Enabled"),
            (game_id, local, "local_file_a.zip", "Enabled"),
            (game_id, local, "local_file_b.zip", "Enabled"),
        ]
        cursor.executemany(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            files,
        )
        conn.commit()

    collector = AnalyticsCollector(sample_conn_mgr)
    report = collector.collect_game_report(game_id)

    by_type = {s.source_type: s for s in report.source_composition}
    assert len(report.source_composition) == 4
    assert [row.source_type for row in report.source_composition[:2]] == [
        ModSourceType.NEXUS,
        ModSourceType.THUNDERSTORE,
    ]
    assert by_type[ModSourceType.NEXUS].mod_count == 1
    assert by_type[ModSourceType.NEXUS].percentage == 20.0
    assert by_type[ModSourceType.THUNDERSTORE].mod_count == 1
    assert by_type[ModSourceType.THUNDERSTORE].percentage == 20.0
    assert by_type[ModSourceType.GITHUB].mod_count == 1
    assert by_type[ModSourceType.GITHUB].percentage == 20.0
    assert by_type[ModSourceType.OFFSITE].mod_count == 2
    assert by_type[ModSourceType.OFFSITE].percentage == 40.0


def test_analytics_collector_disk_footprint_from_physical_archives(
    sample_conn_mgr: ConnectionManager,
):
    """Verify leaderboards and superlatives calculate disk footprint from physical archives."""
    game_id = "test_game"
    dl_dir = config.get_game_download_dir(game_id)

    file_a = dl_dir / "mod_a_package.zip"
    file_a.write_bytes(b"X" * 1000)

    file_b1 = dl_dir / "mod_b_part1.zip"
    file_b1.write_bytes(b"Y" * 800)
    file_b2 = dl_dir / "mod_b_part2.zip"
    file_b2.write_bytes(b"Z" * 800)

    with sample_conn_mgr.get_connection() as conn:
        cursor = conn.cursor()
        seed_identity(cursor.connection, "2df141d1-4517-5148-8259-ba73a581f972", game_id)
        cursor.execute(
            (
                "INSERT INTO mod_metadata (game_id, mod_uid, name, updated_timestamp) "
                "VALUES (?, ?, ?, ?)"
            ),
            (game_id, "2df141d1-4517-5148-8259-ba73a581f972", "Alpha MegaMod", 1000),
        )
        seed_identity(cursor.connection, "c2408a40-9ab7-5be3-a727-eee836d96fe0", game_id)
        cursor.execute(
            (
                "INSERT INTO mod_metadata (game_id, mod_uid, name, updated_timestamp) "
                "VALUES (?, ?, ?, ?)"
            ),
            (game_id, "c2408a40-9ab7-5be3-a727-eee836d96fe0", "Beta Modular", 1000),
        )
        cursor.executemany(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            [
                (game_id, "2df141d1-4517-5148-8259-ba73a581f972", file_a.name, "Enabled"),
                (game_id, "c2408a40-9ab7-5be3-a727-eee836d96fe0", file_b1.name, "Enabled"),
                (game_id, "c2408a40-9ab7-5be3-a727-eee836d96fe0", file_b2.name, "Enabled"),
            ],
        )
        conn.commit()

    collector = AnalyticsCollector(sample_conn_mgr)
    report = collector.collect_game_report(game_id)

    assert len(report.leaderboards.top_disk_footprint) == 2
    top1 = report.leaderboards.top_disk_footprint[0]
    top2 = report.leaderboards.top_disk_footprint[1]
    assert top1.mod_uid == "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    assert top1.mod_name == "Beta Modular"
    assert top1.metric_value == 1600
    assert top2.mod_uid == "2df141d1-4517-5148-8259-ba73a581f972"
    assert top2.mod_name == "Alpha MegaMod"
    assert top2.metric_value == 1000

    assert report.superlatives.largest_mod_name == "Alpha MegaMod"
    assert report.superlatives.largest_mod_bytes == 1000


def test_analytics_report_mod_totals_non_overlapping(sample_conn_mgr: ConnectionManager):
    """Multi-file mods contribute to a single status total."""
    game_id = "test_game"
    with sample_conn_mgr.get_connection() as conn:
        cursor = conn.cursor()
        seed_identity(cursor.connection, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", game_id)
        cursor.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            (game_id, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", "main.zip", "Enabled"),
        )
        seed_identity(cursor.connection, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", game_id)
        cursor.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            (game_id, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", "opt.zip", "Downloaded"),
        )
        cursor.execute(
            "INSERT INTO mod_user_options (game_id, mod_uid, title, active_file_name) "
            "VALUES (?, ?, ?, ?)",
            (game_id, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", "Mod Ten", "main.zip"),
        )
        seed_identity(cursor.connection, "fb13a247-cf42-5d50-ab49-290c947d9e1d", game_id)
        cursor.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
            (game_id, "fb13a247-cf42-5d50-ab49-290c947d9e1d", "dis.zip", "Disabled"),
        )
        cursor.execute(
            "INSERT INTO mod_user_options (game_id, mod_uid, title, active_file_name) "
            "VALUES (?, ?, ?, ?)",
            (game_id, "fb13a247-cf42-5d50-ab49-290c947d9e1d", "Mod Twenty", "dis.zip"),
        )
        conn.commit()

    collector = AnalyticsCollector(sample_conn_mgr)
    report = collector.collect_game_report(game_id)
    assert report.total_mods == 2
    assert report.enabled_mods == 1
    assert report.disabled_mods == 1


def test_theme_presets_wcag_contrast_and_coverage():
    """Every bundled theme preset satisfies WCAG AA primary text contrast on its card surface."""
    from dunamodmanager.core.analytics.color_extractor import THEME_PRESETS

    expected = {
        "Adwaita Dark",
        "Adwaita Light",
        "Catppuccin Mocha",
        "Catppuccin Latte",
        "Dracula",
        "Everforest Dark",
        "Gruvbox Dark",
        "Kanagawa",
        "Nord",
        "One Dark",
        "Rosé Pine",
        "Solarized Dark",
        "Solarized Light",
        "Tokyo Night",
        "Cyberpunk Neon",
    }
    assert expected.issubset(THEME_PRESETS.keys())

    def _srgb_lum(c):
        def _lin(v: float) -> float:
            return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

        return 0.2126 * _lin(c.r) + 0.7152 * _lin(c.g) + 0.0722 * _lin(c.b)

    for name, theme in THEME_PRESETS.items():
        assert theme.name == name
        l1 = _srgb_lum(theme.card_surface)
        l2 = _srgb_lum(theme.text_primary)
        ratio = (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)
        assert ratio >= 4.5, f"{name}: {ratio:.2f}"


def test_leaderboards_include_top_creators_and_oldest_mods(sample_conn_mgr: ConnectionManager):
    """Verify the game report ranks creators and veteran mods."""
    game_id = "test_game"
    with sample_conn_mgr.get_connection() as conn:
        cursor = conn.cursor()
        rows = [
            ("00000000-0000-4000-8000-000000000001", "Ancient Framework", "AuthorA", 1609459200),
            ("00000000-0000-4000-8000-000000000002", "Second Tool", "AuthorA", 1672531200),
            ("00000000-0000-4000-8000-000000000003", "Newer Overhaul", "AuthorB", 1704067200),
        ]
        for uid, name, author, ts in rows:
            seed_identity(cursor.connection, uid, game_id)
            cursor.execute(
                "INSERT INTO mod_metadata (game_id, mod_uid, name, author, updated_timestamp) "
                "VALUES (?, ?, ?, ?, ?)",
                (game_id, uid, name, author, ts),
            )
        conn.commit()

    collector = AnalyticsCollector(sample_conn_mgr)
    boards = collector.collect_game_report(game_id).leaderboards

    assert [e.mod_name for e in boards.top_creators] == ["AuthorA", "AuthorB"]
    assert [e.metric_value for e in boards.top_creators] == [2, 1]
    assert [e.mod_name for e in boards.oldest_mods] == [
        "Ancient Framework",
        "Second Tool",
        "Newer Overhaul",
    ]
    assert boards.oldest_mods[0].formatted_value == "Jan 2021"
