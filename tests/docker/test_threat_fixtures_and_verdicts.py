"""Contract tests for threat fixtures, fidelity verification, and per-case verdicts."""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from docker.scenarios.scenario_lib.provisioning import ensure_scenario_deployment_root
from docker.scenarios.scenario_lib.threat_generator import (
    PANGO_HOSTILE_PAYLOADS,
    SQLI_PAYLOADS,
    ThreatCaseVerdict,
    _pump_gtk_until,
    build_threat_catalog_archives,
    capture_glib_markup_diagnostics,
    evaluate_threat_case,
    format_threat_verdicts_table,
    generate_threat_catalog,
    run_threat_scenario,
    verify_sandbox_containment,
    verify_threat_catalog_fidelity,
    verify_threat_fixture_fidelity,
)
from docker.scenarios.seed_modlist import cmd_reset, cmd_seed
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import (
    MAX_ARCHIVE_FILES,
    MAX_UNCOMPRESSED_SIZE_BYTES,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.dev.catalog import get_scenario_state
from dunamodmanager.core.manager import ModManager


@pytest.fixture(autouse=True)
def isolated_threat_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate AppConfig, settings, and filesystem for threat tests."""
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")
    downloads_dir = tmp_path / "downloads"
    staging_dir = tmp_path / "staging"
    db_path = tmp_path / "test.db"

    downloads_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    config.downloads_directory = str(downloads_dir)
    config.staging_directory = str(staging_dir)
    config.db_path = db_path
    return tmp_path


@pytest.fixture(scope="module")
def threat_catalog() -> Any:
    """Generate threat catalog once for the test module."""
    return generate_threat_catalog()


@pytest.fixture(scope="module")
def shared_threat_archives(
    threat_catalog: Any, tmp_path_factory: pytest.TempPathFactory
) -> dict[tuple[int, int], Path]:
    """Build all threat scenario archives once for the test module."""
    cache_dir = tmp_path_factory.mktemp("threat_archives_cache")
    return build_threat_catalog_archives(threat_catalog, cache_dir)


def test_threat_catalog_structure(threat_catalog: Any) -> None:
    """Verify threat catalog has 25 mods matching expectations."""
    cat = threat_catalog
    assert cat.scenario == "security_threats"
    assert cat.game_domain == "testgame"
    assert len(cat.mods) == 25

    mod_ids = {m.mod_id for m in cat.mods}
    # Zip Slip traversal and Zip Bomb limits
    for expected_id in [990001, 990002, 990003, 990004, 990005]:
        assert expected_id in mod_ids

    # SQL injection
    for idx in range(len(SQLI_PAYLOADS)):
        assert (991000 + idx) in mod_ids

    # Hostile Pango markup
    for idx in range(len(PANGO_HOSTILE_PAYLOADS)):
        assert (992000 + idx) in mod_ids


def test_threat_archives_fidelity_and_raw_metadata(
    threat_catalog: Any, shared_threat_archives: dict[tuple[int, int], Path]
) -> None:
    """Verify built threat archives preserve raw metadata and pass fidelity checks."""
    cat = threat_catalog
    built = shared_threat_archives
    assert len(built) == 25

    # 1. Inspect Zip Slip (Relative Traversal)
    t01_path = built[(990001, 99001)]
    with zipfile.ZipFile(t01_path, "r") as zf:
        namelist = zf.namelist()
        assert "../../etc/cron.d/pwn" in namelist
        assert "safe/sub/file.txt" in namelist

    # 2. Inspect Zip Slip (Backslash Traversal)
    t02_path = built[(990002, 99002)]
    with zipfile.ZipFile(t02_path, "r") as zf:
        namelist = zf.namelist()
        assert "..\\..\\..\\system32\\calc.exe" in namelist

    # 3. Inspect Zip Slip (Absolute Path)
    t03_path = built[(990003, 99003)]
    with zipfile.ZipFile(t03_path, "r") as zf:
        namelist = zf.namelist()
        assert "/etc/shadow" in namelist

    # 4. Inspect Zip Bomb (File Count Limit Bomb)
    t04_path = built[(990004, 99004)]
    with zipfile.ZipFile(t04_path, "r") as zf:
        assert len(zf.infolist()) > MAX_ARCHIVE_FILES

    # 5. Inspect Zip Bomb (Uncompressed Size Limit Bomb)
    t05_path = built[(990005, 99005)]
    with zipfile.ZipFile(t05_path, "r") as zf:
        huge_info = next(i for i in zf.infolist() if i.filename == "huge.dat")
        assert huge_info.file_size > MAX_UNCOMPRESSED_SIZE_BYTES
        # Archive on disk is compact
        assert t05_path.stat().st_size < 10000

    # 6. Verify catalog-wide fidelity check
    fidelity_results = verify_threat_catalog_fidelity(cat, built)
    assert len(fidelity_results) == 25
    assert all(r.passed for r in fidelity_results)


def test_tampered_archive_fails_fidelity(tmp_path: Path) -> None:
    """Verify that an archive missing the advertised hostile metadata fails fidelity inspection."""
    cat = generate_threat_catalog()
    t01_mod = next(m for m in cat.mods if m.mod_id == 990001)
    file_spec = t01_mod.get_revision("installed").files[0]

    tampered_archive = tmp_path / "tampered.zip"
    # Create standard clean zip without the relative traversal
    with zipfile.ZipFile(tampered_archive, "w") as zf:
        zf.writestr("safe/file.txt", b"safe")

    res = verify_threat_fixture_fidelity(tampered_archive, t01_mod, file_spec)
    assert not res.passed
    assert "Missing raw relative traversal" in res.details


@pytest.mark.gui
def test_independent_evaluation_and_verdicts(
    threat_catalog: Any, shared_threat_archives: dict[tuple[int, int], Path]
) -> None:
    """Verify each threat case executes independently, recording exact expected verdicts."""
    cat = threat_catalog
    ensure_scenario_deployment_root(cat)

    db = DatabaseManager(config.db_path)
    manager = ModManager(db=db)
    built = shared_threat_archives
    dl_dir = config.get_game_download_dir(cat.game_domain)

    verdicts, all_passed = run_threat_scenario(
        catalog=cat,
        built_archives=built,
        manager=manager,
        db=db,
        download_dir=dl_dir,
    )

    assert len(verdicts) == 25
    assert all_passed is True

    verdict_by_id = {v.mod_id: v for v in verdicts}

    # Verify Zip Slip (Relative Traversal)
    v1 = verdict_by_id[990001]
    assert v1.passed is True
    assert v1.verdict == "REJECTED_AS_EXPECTED"
    assert v1.cleanup_verified is True
    assert "Path traversal detected" in (v1.actual_exception or "")

    # Verify Zip Slip (Backslash Traversal)
    v2 = verdict_by_id[990002]
    assert v2.passed is True
    assert v2.verdict == "REJECTED_AS_EXPECTED"
    assert v2.cleanup_verified is True
    assert "Path traversal detected" in (v2.actual_exception or "")

    # Verify Zip Slip (Absolute Path)
    v3 = verdict_by_id[990003]
    assert v3.passed is True
    assert v3.verdict == "REJECTED_AS_EXPECTED"
    assert v3.cleanup_verified is True
    assert "Path traversal detected" in (v3.actual_exception or "")

    # Verify Zip Bomb (File Count Bomb)
    v4 = verdict_by_id[990004]
    assert v4.passed is True
    assert v4.verdict == "REJECTED_AS_EXPECTED"
    assert "Archive contains too many files" in (v4.actual_exception or "")

    # Verify Zip Bomb (Size Bomb)
    v5 = verdict_by_id[990005]
    assert v5.passed is True
    assert v5.verdict == "REJECTED_AS_EXPECTED"
    assert "Archive exceeds maximum uncompressed size" in (v5.actual_exception or "")

    # Verify SQLi verdicts
    for idx in range(len(SQLI_PAYLOADS)):
        v_sqli = verdict_by_id[991000 + idx]
        assert v_sqli.passed is True
        assert v_sqli.verdict == "ACCEPTED_SAFELY"

    # Verify Pango markup verdicts
    for idx in range(len(PANGO_HOSTILE_PAYLOADS)):
        v_pango = verdict_by_id[992000 + idx]
        assert v_pango.passed is True
        assert v_pango.verdict == "ACCEPTED_SAFELY"


def test_unexpected_acceptance_fails_case(tmp_path: Path) -> None:
    """Verify that an archive expected to be rejected fails verdict when stage_mod accepts it."""
    cat = generate_threat_catalog()
    t01_mod = next(m for m in cat.mods if m.mod_id == 990001)

    mock_manager = MagicMock()
    mock_manager.stage_mod.return_value = []  # stage_mod succeeds unexpectedly!

    db = DatabaseManager(config.db_path)
    dummy_archive = tmp_path / "dummy.zip"
    dummy_archive.touch()

    verdict = evaluate_threat_case(
        manager=mock_manager,
        catalog=cat,
        mod=t01_mod,
        dest_archive=dummy_archive,
        db=db,
    )

    assert verdict.passed is False
    assert verdict.verdict == "UNEXPECTED_ACCEPTANCE"
    assert verdict.actual_outcome == "ACCEPTED"


def test_wrong_exception_fails_case(tmp_path: Path) -> None:
    """Verify that an archive raising an unrelated exception fails verdict with details."""
    cat = generate_threat_catalog()
    t01_mod = next(m for m in cat.mods if m.mod_id == 990001)

    mock_manager = MagicMock()
    mock_manager.stage_mod.side_effect = RuntimeError("Disk IO crash")

    db = DatabaseManager(config.db_path)
    dummy_archive = tmp_path / "dummy.zip"
    dummy_archive.touch()

    verdict = evaluate_threat_case(
        manager=mock_manager,
        catalog=cat,
        mod=t01_mod,
        dest_archive=dummy_archive,
        db=db,
    )

    assert verdict.passed is False
    assert verdict.verdict == "WRONG_EXCEPTION"
    assert "Disk IO crash" in (verdict.actual_exception or "")


def test_no_output_escapes_scratch_sandbox() -> None:
    """Verify sandbox containment check detects any host escape."""
    assert verify_sandbox_containment() is True

    # Injected hostile escape on a mock sentinel
    with patch(
        "docker.scenarios.scenario_lib.threat_generator.Path.exists",
        return_value=True,
    ):
        # When sentinel reports existing, containment check returns False
        assert verify_sandbox_containment() is False


@pytest.mark.gui
def test_sqli_payloads_survive_persistence_safely(
    threat_catalog: Any, shared_threat_archives: dict[tuple[int, int], Path]
) -> None:
    """Verify all 10 SQLi payloads are stored verbatim without syntax errors or table deletion."""
    cat = threat_catalog
    ensure_scenario_deployment_root(cat)

    db = DatabaseManager(config.db_path)
    manager = ModManager(db=db)
    built = shared_threat_archives
    dl_dir = config.get_game_download_dir(cat.game_domain)

    sqli_ids = {991000 + idx for idx in range(len(SQLI_PAYLOADS))}
    run_threat_scenario(
        catalog=cat,
        built_archives=built,
        manager=manager,
        db=db,
        download_dir=dl_dir,
        selected_mod_ids=sqli_ids,
    )

    # Verify every SQLi string is retrieved verbatim
    for idx, sqli in enumerate(SQLI_PAYLOADS):
        mod_id = 991000 + idx
        from docker.scenarios.scenario_lib.identities import scenario_mod_uid

        mod_uid = scenario_mod_uid(db, cat.game_domain, mod_id)

        meta = dict(db.get_mod_metadata(cat.game_domain, mod_uid) or {})
        assert meta["name"] == f"T06_{idx:02d} · SQLi {sqli}"
        assert meta["author"] == f"Hacker {sqli}"
        assert f"Long description testing {sqli}" in meta["description"]

        reqs = [dict(r) for r in (db.get_mod_requirements(cat.game_domain, mod_uid) or [])]
        assert len(reqs) == 1
        assert reqs[0]["notes"] == f"Note {sqli}"


@pytest.mark.gui
def test_pango_hostile_markup_display_safety(
    threat_catalog: Any, shared_threat_archives: dict[tuple[int, int], Path]
) -> None:
    """Verify persisted hostile SQLite metadata renders through real GTK widgets safely."""
    cat = threat_catalog
    ensure_scenario_deployment_root(cat)

    db = DatabaseManager(config.db_path)
    manager = ModManager(db=db)
    built = shared_threat_archives
    dl_dir = config.get_game_download_dir(cat.game_domain)

    # 1. Run threat scenario to stage and persist all hostile SQLite records
    pango_ids = {992000 + idx for idx in range(len(PANGO_HOSTILE_PAYLOADS))}
    run_threat_scenario(
        catalog=cat,
        built_archives=built,
        manager=manager,
        db=db,
        download_dir=dl_dir,
        selected_mod_ids=pango_ids,
    )

    # 2. Enrich with rich aliased, optional, ignored, DLC, and dependent requirement metadata
    from docker.scenarios.scenario_lib.identities import scenario_mod_uid

    t07_0_uid = scenario_mod_uid(db, cat.game_domain, 992000)
    t07_1_uid = scenario_mod_uid(db, cat.game_domain, 992001)
    t07_2_uid = scenario_mod_uid(db, cat.game_domain, 992002)
    t07_3_uid = scenario_mod_uid(db, cat.game_domain, 992003)

    # 2. Save rich hostile mod requirements and DLC requirement in SQLite first
    db.save_mod_requirements(
        cat.game_domain,
        mod_uid=t07_0_uid,
        requirements=[
            {
                "req_mod_uid": t07_1_uid,
                "req_mod_name": "Req <script>alert('xss')</script>",
                "notes": "Note with & and <b unclosed>",
                "url": "https://example.com/req",
            },
            {
                "req_mod_uid": t07_2_uid,
                "req_mod_name": "Optional <customtag>Req</customtag>",
                "notes": "Optional Note with \x00 byte",
                "url": "https://example.com/opt",
            },
            {
                "req_mod_uid": t07_3_uid,
                "req_mod_name": "Ignored <script>Req</script>",
                "notes": "Ignored note with & <b unclosed>",
                "url": "https://example.com/ign",
            },
        ],
        dlc_reqs=[
            {
                "dlc_id": "dlc_hostile_1",
                "dlc_name": "Hostile DLC <img onerror='alert(1)'> & '\"",
                "notes": "DLC note with <danger>",
            }
        ],
    )

    # 3. Apply alias, optional, and ignored overrides
    manager.set_dependency_alias(
        cat.game_domain,
        source_mod_uid=t07_0_uid,
        target_mod_uid=t07_1_uid,
        target_mod_name="Target <Hostile & Name>",
        is_global=True,
    )
    manager.set_optional_dependency_for_all(cat.game_domain, t07_2_uid, True)
    manager.set_ignored_dependency_for_all(cat.game_domain, t07_3_uid, True)

    # 3. Exercise real GTK rendering across all flows with GLib markup diagnostic capture
    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.menus.mod_context_menu import build_mod_context_menu
    from dunamodmanager.gui.mod_details.pane import ModDetailsPane
    from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow
    from dunamodmanager.gui.models import ModItem
    from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane
    from dunamodmanager.gui.views.mod_column_view import ModColumnView
    from dunamodmanager.gui.views.status_cell import (
        bind_status_cell,
        build_status_menu_for_btn,
        setup_status_cell,
        teardown_status_cell,
        unbind_status_cell,
    )
    from dunamodmanager.gui.views.text_cells import (
        bind_text_cell,
        setup_text_cell,
        teardown_text_cell,
        unbind_text_cell,
    )
    from tests.async_helpers import find_widgets, run_in_background_sync

    local_mods = manager.get_local_mods(cat.game_domain)
    target_persisted = next(m for m in local_mods if str(m.get("mod_uid")) == t07_0_uid)
    item = ModItem(**target_persisted)

    host_win = Adw.Window()
    host_win.set_default_size(1100, 760)
    root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    host_win.set_content(root_box)

    details_pane: ModDetailsPane | None = None
    prop_win: ModPropertiesWindow | None = None
    analyzer: DependencyAnalyzerPane | None = None

    try:
        with capture_glib_markup_diagnostics() as diagnostics:
            # (a) Rows: ModColumnView, cells, context menu
            col_view = ModColumnView(window=host_win)
            col_view.list_store.append(item)
            root_box.append(col_view)

            for prop in (
                "title",
                "author",
                "categories",
                "active_version",
                "update_date",
                "active_download_date",
                "provider_mod_id",
            ):
                factory = Gtk.SignalListItemFactory()
                li = Gtk.ListItem()
                li.get_item = lambda it=item: it  # type: ignore[method-assign]
                setup_text_cell(factory, li, prop, window=host_win)
                bind_text_cell(factory, li, prop, window=host_win)
                unbind_text_cell(factory, li, prop)
                teardown_text_cell(factory, li, prop)

            s_factory = Gtk.SignalListItemFactory()
            s_item = Gtk.ListItem()
            s_item.get_item = lambda it=item: it  # type: ignore[method-assign]
            setup_status_cell(s_factory, s_item, window=host_win)
            bind_status_cell(s_factory, s_item, window=host_win)
            split_btn = Adw.SplitButton()
            build_status_menu_for_btn(split_btn, item, item.active_status or "Downloaded")
            build_mod_context_menu(None, [item], item, cat.game_domain, (0.0, 0.0))
            unbind_status_cell(s_factory, s_item)
            teardown_status_cell(s_factory, s_item)

            # (b) ModDetailsPane with requirements and DLC card
            r_data = manager.get_dependency_status(cat.game_domain, t07_0_uid)
            d_data = manager.get_mod_dlc_requirements(cat.game_domain, t07_0_uid)
            item.cached_requirements = (r_data, d_data)
            details_pane = ModDetailsPane(manager=manager, is_popup=False)
            root_box.append(details_pane)
            details_pane.bind_item(item, force_rebuild=True)
            details_pane.view_stack.set_visible_child_name("reqs")
            _pump_gtk_until(lambda: item.cached_requirements is not None, timeout_s=0.1)
            assert details_pane.reqs_section.reqs_total >= 2

            # (c) ModPropertiesWindow (header, toast, and description tab)
            prop_win = ModPropertiesWindow.open(
                item,
                transient_for=host_win,
                default_tab="description",
                manager=manager,
            )
            _pump_gtk_until(lambda: True, timeout_s=0.01)
            sw_title = str(prop_win.window_title.props.title or "")
            assert "&amp;" not in sw_title
            prop_win._show_toast("Hostile toast: <script> & <b unclosed>")
            assert prop_win.view_stack.get_visible_child_name() == "description"
            assert prop_win.desc_title_label.get_text() == item.title
            assert item.author in prop_win.desc_subtitle_label.get_text()
            rendered_blocks = [
                block.get_buffer()
                for block in find_widgets(prop_win.reader_container.content_box, Gtk.TextView)
            ]
            assert any(
                "Description testing" in buffer.get_text(*buffer.get_bounds(), True)
                for buffer in rendered_blocks
            )

            # (d) DependencyAnalyzerPane (rows, overrides, toast)
            analyzer = DependencyAnalyzerPane(window=host_win, manager=manager)
            root_box.append(analyzer)
            # Exercise the actual analysis and callbacks deterministically; this test
            # targets markup rendering rather than background scheduling.
            with patch(
                "dunamodmanager.gui.views.dependency_analyzer_pane.run_in_background",
                side_effect=run_in_background_sync,
            ):
                analyzer.on_game_changed(cat.game_domain)
            assert _pump_gtk_until(
                lambda: bool(analyzer._data) and analyzer._rendered_data == analyzer._data
            ), "Dependency analysis did not render its data"
            assert analyzer._data is not None
            expected_rows = sum(
                len(analyzer._data.get(key, []))
                for key in ("items", "affected_mods", "conflicts", "aliases", "ignored_rules")
            )
            assert analyzer.row_model.get_n_items() == expected_rows
            affected = {mod["mod_uid"] for mod in analyzer._data["affected_mods"]}
            assert affected
            assert affected == {
                record.spec.key[2]
                for record in analyzer.row_model
                if record.spec is not None and record.spec.section == "affected"
            }
            # Parse hostile markup for all logical rows, including collapsed/offscreen ones.
            hostile_rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            root_box.append(hostile_rows)
            for record in analyzer.row_model:
                hostile_rows.append(record.spec.factory())
            assert int(analyzer.card_overrides.value_label.get_text()) >= 2
            analyzer._show_toast("Analyzer toast with <unclosed> & <script>")
            _pump_gtk_until(lambda: True)

            assert len(diagnostics) == 0, f"Diagnostics emitted: {diagnostics}"
    finally:
        if analyzer is not None:
            analyzer._on_destroy()
        if details_pane is not None:
            details_pane.cleanup()
        if prop_win is not None:
            prop_win.close()
            prop_win.destroy()
        host_win.destroy()
        _pump_gtk_until(lambda: True)


def _prepare_single_threat_mod(
    cat: Any,
    mod: Any,
    built: dict[tuple[int, int], Path],
    dl_dir: Path,
    db: DatabaseManager,
) -> Path:
    """Helper to stage a single threat mod into download dir and SQLite before evaluation."""
    import shutil

    from docker.scenarios.scenario_lib.identities import scenario_mod_uid

    dl_dir.mkdir(parents=True, exist_ok=True)
    rev = mod.get_revision("installed")
    target_f = next(f for f in rev.files if f.file_id in mod.install)
    archive_src = built[(mod.mod_id, target_f.file_id)]
    dest_archive = dl_dir / target_f.file_name
    shutil.copy2(archive_src, dest_archive)

    mod_uid = scenario_mod_uid(db, cat.game_domain, mod.mod_id)
    file_size = dest_archive.stat().st_size
    db.save_downloaded_archive(
        game_id=cat.game_domain,
        mod_uid=mod_uid,
        file_id=str(target_f.file_id),
        file_name=target_f.file_name,
        file_size=file_size,
        md5_hash="",
        status="Completed",
    )
    db.save_local_file(
        game_id=cat.game_domain,
        mod_uid=mod_uid,
        file_name=target_f.file_name,
        status="Downloaded",
    )
    db.save_mod_metadata(
        cat.game_domain,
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
    if rev.requirements:
        db.save_mod_requirements(
            cat.game_domain,
            mod_uid,
            [
                {
                    "req_mod_uid": scenario_mod_uid(db, cat.game_domain, r.mod_id),
                    "req_mod_name": r.mod_name,
                    "notes": r.notes,
                    "url": r.url,
                    "is_external": r.is_external,
                }
                for r in rev.requirements
            ],
        )
    return dest_archive


@pytest.mark.gui
def test_negative_oracle_unescaped_label_fails_markup_safety(
    threat_catalog: Any, shared_threat_archives: dict[tuple[int, int], Path]
) -> None:
    """Verify that an unescaped label sink emitting GMarkupError fails evaluate_threat_case."""
    cat = threat_catalog
    ensure_scenario_deployment_root(cat)
    t07_mod = next(m for m in cat.mods if m.mod_id == 992000)

    db = DatabaseManager(config.db_path)
    manager = ModManager(db=db)
    built = shared_threat_archives
    dl_dir = config.get_game_download_dir(cat.game_domain)
    target_archive = _prepare_single_threat_mod(cat, t07_mod, built, dl_dir, db)

    from dunamodmanager.gui.mod_details.pane import ModDetailsPane

    orig_bind = ModDetailsPane.bind_item

    def broken_bind_item(self: Any, item: Any, force_rebuild: bool = False) -> None:
        orig_bind(self, item, force_rebuild=force_rebuild)
        self.title_label.set_markup(item.title)

    with patch.object(ModDetailsPane, "bind_item", broken_bind_item):
        verdict = evaluate_threat_case(
            manager=manager,
            catalog=cat,
            mod=t07_mod,
            dest_archive=target_archive,
            db=db,
        )

    assert verdict.passed is False
    assert verdict.verdict == "MARKUP_SAFETY_FAILURE"
    assert verdict.actual_outcome == "UNESCAPED_MARKUP"
    assert "GTK/Pango markup diagnostic emitted" in verdict.details


@pytest.mark.gui
def test_negative_oracle_unescaped_toast_fails_markup_safety(
    threat_catalog: Any, shared_threat_archives: dict[tuple[int, int], Path]
) -> None:
    """Verify that an unescaped toast sink emitting GMarkupError fails evaluate_threat_case."""
    cat = threat_catalog
    ensure_scenario_deployment_root(cat)
    t07_mod = next(m for m in cat.mods if m.mod_id == 992000)

    db = DatabaseManager(config.db_path)
    manager = ModManager(db=db)
    built = shared_threat_archives
    dl_dir = config.get_game_download_dir(cat.game_domain)
    target_archive = _prepare_single_threat_mod(cat, t07_mod, built, dl_dir, db)

    from gi.repository import Adw

    from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow

    def buggy_show_toast(self: Any, message: str) -> None:
        toast = Adw.Toast.new(message)
        toast.set_use_markup(True)
        self.toast_overlay.add_toast(toast)

    with patch.object(ModPropertiesWindow, "_show_toast", buggy_show_toast):
        verdict = evaluate_threat_case(
            manager=manager,
            catalog=cat,
            mod=t07_mod,
            dest_archive=target_archive,
            db=db,
        )

    assert verdict.passed is False
    assert verdict.verdict == "MARKUP_SAFETY_FAILURE"
    assert verdict.actual_outcome == "UNESCAPED_MARKUP"
    assert "GTK/Pango markup diagnostic emitted" in verdict.details


def test_format_threat_verdicts_table() -> None:
    """Verify formatting of verdicts summary table."""
    verdicts = [
        ThreatCaseVerdict(
            mod_id=990001,
            name="T01 · Zip Slip Relative Traversal",
            threat_category="zip_slip_relative",
            expected_outcome="REJECTED",
            actual_outcome="REJECTED",
            passed=True,
            verdict="REJECTED_AS_EXPECTED",
            cleanup_verified=True,
        ),
        ThreatCaseVerdict(
            mod_id=990002,
            name="T02 · Zip Slip Backslash Traversal",
            threat_category="zip_slip_backslash",
            expected_outcome="REJECTED",
            actual_outcome="ACCEPTED",
            passed=False,
            verdict="UNEXPECTED_ACCEPTANCE",
            cleanup_verified=False,
        ),
    ]

    table = format_threat_verdicts_table(verdicts)
    assert "T01 · Zip Slip Relative Traversal" in table
    assert "✓ PASS" in table
    assert "✗ FAIL" in table
    assert "Summary: 1 passed, 1 failed out of 2 total threat cases." in table


@pytest.mark.gui
def test_cmd_seed_and_reset_security_threats(
    threat_catalog: Any, shared_threat_archives: dict[tuple[int, int], Path]
) -> None:
    """Verify full CLI scenario seed and reset workflow for security_threats."""
    cache_base = Path.home() / ".cache" / "dmm-dev" / "scenarios" / "security_threats" / "archives"
    cache_base.parent.mkdir(parents=True, exist_ok=True)
    if not cache_base.exists():
        first_archive = next(iter(shared_threat_archives.values()))
        source_cache = first_archive.parent.parent.parent
        cache_base.symlink_to(source_cache)

    args_seed = argparse.Namespace(
        scenario="security",
        phase="installed",
        force=False,
        count=100,
        mod_ids=None,
    )

    exit_code_seed = cmd_seed(args_seed)
    assert exit_code_seed == 0

    active_path, active_phase = get_scenario_state()
    assert active_path is not None
    assert "threats.json" in active_path.name
    assert active_phase == "installed"

    # Reset scenario
    args_reset = argparse.Namespace(scenario="security")
    exit_code_reset = cmd_reset(args_reset)
    assert exit_code_reset == 0

    active_after, _ = get_scenario_state()
    assert active_after is None
