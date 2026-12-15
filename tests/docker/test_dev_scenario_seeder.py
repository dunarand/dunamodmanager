"""Unit tests for scenario hooks and seeder CLI components."""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest

from docker.scenarios.scenario_lib.hooks import apply_scenario_hooks
from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from docker.scenarios.seed_modlist import (
    cmd_list,
    cmd_phase,
    resolve_catalog_path,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.dev.archive_builder import build_catalog_archives
from dunamodmanager.core.dev.catalog import (
    get_scenario_state,
    load_scenario_catalog,
    set_scenario_state,
)
from dunamodmanager.core.fomod import parse_fomod


def test_apply_scenario_hooks(tmp_path: Path) -> None:
    """Verify apply_scenario_hooks correctly records aliases and overrides in DB."""
    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    game_domain = "test_game"

    hooks = [
        {
            "type": "dependency_alias",
            "source_mod_id": 900913,
            "target_mod_id": 900914,
            "target_mod_name": "Target Fork Mod",
            "is_global": True,
        },
        {
            "type": "optional_override",
            "mod_id": 900203,
            "req_mod_id": 900912,
        },
        {
            "type": "ignore_override",
            "mod_id": 900204,
            "req_mod_id": 900915,
        },
    ]

    apply_scenario_hooks(db, game_domain, hooks)

    # Verify alias
    aliases = db.requirements.get_dependency_aliases(game_domain)
    assert len(aliases) >= 1
    found_alias = next(
        (
            a
            for a in aliases
            if str(a["source_mod_uid"]) == scenario_mod_uid(db, game_domain, "900913")
        ),
        None,
    )
    assert found_alias is not None
    assert str(found_alias["target_mod_uid"]) == scenario_mod_uid(db, game_domain, "900914")

    # Verify overrides
    overrides_203 = db.requirements.get_requirement_overrides(
        game_domain, scenario_mod_uid(db, game_domain, "900203")
    )
    assert any(
        str(o["req_mod_uid"]) == scenario_mod_uid(db, game_domain, "900912")
        and bool(o["is_optional"])
        for o in overrides_203
    )

    overrides_204 = db.requirements.get_requirement_overrides(
        game_domain, scenario_mod_uid(db, game_domain, "900204")
    )
    assert any(
        str(o["req_mod_uid"]) == scenario_mod_uid(db, game_domain, "900915")
        and bool(o["is_ignored"])
        for o in overrides_204
    )


def test_cmd_phase_toggle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify cmd_phase correctly checks and switches active scenario phases."""
    monkeypatch.setenv("HOME", str(tmp_path))
    cat_file = tmp_path / "sample_scenario.yaml"
    cat_file.write_text("scenario: test\ngame_domain: test_game\nmods: []\n", encoding="utf-8")

    set_scenario_state(cat_file, "installed")
    assert get_scenario_state() == (cat_file, "installed")

    # View phase
    view_args = argparse.Namespace(set=None)
    assert cmd_phase(view_args) == 0

    # Switch to published
    set_pub_args = argparse.Namespace(set="published")
    assert cmd_phase(set_pub_args) == 0
    assert get_scenario_state() == (cat_file, "published")

    # Switch back to installed
    set_inst_args = argparse.Namespace(set="installed")
    assert cmd_phase(set_inst_args) == 0
    assert get_scenario_state() == (cat_file, "installed")


def test_scenario_state_atomic_write_failure_preserves_valid_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Injected write failure during set_scenario_state preserves previous valid JSON."""
    import errno
    import json

    monkeypatch.setenv("HOME", str(tmp_path))
    cat_file = tmp_path / "scenario_sample.yaml"
    cat_file.write_text("scenario: test\ngame_domain: test_game\nmods: []\n", encoding="utf-8")

    set_scenario_state(cat_file, "installed")
    assert get_scenario_state() == (cat_file, "installed")

    def failing_dump(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(json, "dump", failing_dump)

    with pytest.raises(OSError, match="No space left on device"):
        set_scenario_state(cat_file, "published")

    # The previous state is preserved and readable
    assert get_scenario_state() == (cat_file, "installed")


def test_scenario_state_respects_xdg_state_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_scenario_state_path respects XDG_STATE_HOME override."""
    from dunamodmanager.core.dev.catalog import get_scenario_state_path

    state_home = tmp_path / "custom_state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))

    path = get_scenario_state_path()
    assert path == state_home / "dmm-dev" / "scenario.json"


def test_update_chains_catalog_integrity(tmp_path: Path) -> None:
    """Verify update_chains.yaml catalog builds valid archives, FOMODs, and structures."""
    catalog_path = Path("docker/scenarios/catalogs/update_chains.yaml")
    assert catalog_path.is_file()

    catalog = load_scenario_catalog(catalog_path)
    assert catalog.scenario == "update_chains"
    assert len(catalog.mods) == 14

    # Build all archives in a temporary directory
    cache_dir = tmp_path / "archives"
    built = build_catalog_archives(catalog, base_cache_dir=cache_dir)
    assert len(built) >= 14

    # Verify FOMOD same structure generates a valid parseable FOMOD
    r03_v1_archive = built[(900110, 1023)]
    assert r03_v1_archive.is_file()
    r03_extract = tmp_path / "r03_v1"
    with zipfile.ZipFile(r03_v1_archive, "r") as zf:
        zf.extractall(r03_extract)
    fomod_cfg_1 = parse_fomod(r03_extract)
    assert fomod_cfg_1 is not None
    assert fomod_cfg_1.module_name == "R03 Cyberware Variants"
    assert len(fomod_cfg_1.steps) == 1

    # Verify FOMOD changed structure generates valid parseable FOMOD for both v1 and v2
    r04_v1_archive = built[(900111, 1025)]
    r04_v2_archive = built[(900111, 1026)]
    assert r04_v1_archive.is_file()
    assert r04_v2_archive.is_file()

    r04_v1_extract = tmp_path / "r04_v1"
    r04_v2_extract = tmp_path / "r04_v2"
    with zipfile.ZipFile(r04_v1_archive, "r") as zf:
        zf.extractall(r04_v1_extract)
    with zipfile.ZipFile(r04_v2_archive, "r") as zf:
        zf.extractall(r04_v2_extract)

    fomod_r4_v1 = parse_fomod(r04_v1_extract)
    fomod_r4_v2 = parse_fomod(r04_v2_extract)
    assert fomod_r4_v1 is not None and fomod_r4_v2 is not None
    assert fomod_r4_v1.module_name == "R04 Weapon Skins"
    assert fomod_r4_v2.module_name == "R04 Weapon Skins Redux"
    # Option name changed in v2 (Variant A (Silver) -> Variant A (Platinum))
    assert fomod_r4_v1.steps[0].groups[0].plugins[0].name == "Variant A (Silver)"
    assert fomod_r4_v2.steps[0].groups[0].plugins[0].name == "Variant A (Platinum)"

    # Verify updated archive contains the extra tweak file in v1.1
    r02_v2_archive = built[(900109, 1022)]
    with zipfile.ZipFile(r02_v2_archive, "r") as zf:
        names = zf.namelist()
        assert "archive/pc/mod/r02_crowds.archive" in names
        assert "r6/tweaks/r02_crowds.yaml" in names


def test_dependencies_catalog_integrity(tmp_path: Path) -> None:
    """Verify dependencies.yaml catalog builds valid archives and applies hooks."""
    catalog_path = Path("docker/scenarios/catalogs/dependencies.yaml")
    assert catalog_path.is_file()

    catalog = load_scenario_catalog(catalog_path)
    assert catalog.scenario == "dependencies"
    assert len(catalog.mods) == 12
    assert len(catalog.hooks) == 2

    # Check circular dependency definition
    d4a = catalog.get_mod(900204)
    d4b = catalog.get_mod(900205)
    assert d4a is not None and d4b is not None
    assert d4a.revisions["installed"].requirements[0].mod_id == 900205
    assert d4b.revisions["installed"].requirements[0].mod_id == 900204

    # Build archives
    cache_dir = tmp_path / "archives"
    built = build_catalog_archives(catalog, base_cache_dir=cache_dir)
    assert len(built) >= 12

    # Verify hooks execution against a test database
    game_domain = catalog.game_domain
    db_path = tmp_path / "test_deps.db"
    db = DatabaseManager(db_path)
    apply_scenario_hooks(db, catalog.game_domain, catalog.hooks)

    # Alias check
    aliases = db.requirements.get_dependency_aliases(catalog.game_domain)
    assert any(
        str(a["source_mod_uid"]) == scenario_mod_uid(db, game_domain, "900915")
        and str(a["target_mod_uid"]) == scenario_mod_uid(db, game_domain, "900916")
        for a in aliases
    )

    # Optional override check
    overrides = db.requirements.get_requirement_overrides(
        catalog.game_domain, scenario_mod_uid(db, catalog.game_domain, "900203")
    )
    assert any(
        str(o["req_mod_uid"]) == scenario_mod_uid(db, game_domain, "900914")
        and bool(o["is_optional"])
        for o in overrides
    )


def test_bisection_catalog_integrity(tmp_path: Path) -> None:
    """Verify bisection.yaml catalog builds valid archives and covers all 3 cases."""
    catalog_path = Path("docker/scenarios/catalogs/bisection.yaml")
    assert catalog_path.is_file()

    catalog = load_scenario_catalog(catalog_path)
    assert catalog.scenario == "bisection"
    assert len(catalog.mods) == 11

    # Verify mod IDs for the distinct cases
    mod_ids = {m.mod_id for m in catalog.mods}
    assert {900301, 900302}.issubset(mod_ids)  # Case 1: False negative innocent mods
    assert {900303, 900304, 900305}.issubset(mod_ids)  # Case 2: Culprit and peers
    assert {900306, 900307}.issubset(mod_ids)  # Case 3: Deep conflict mods
    assert 900308 in mod_ids  # Case 4: Dependent mod
    assert {900309, 900310}.issubset(mod_ids)  # Case 5: Filtered script and texture peers
    assert 900901 in mod_ids  # Core framework

    # Build archives
    cache_dir = tmp_path / "bisection_archives"
    built = build_catalog_archives(catalog, base_cache_dir=cache_dir)
    assert len(built) == 11


def test_deploy_order_catalog_integrity(tmp_path: Path) -> None:
    """Verify deploy_order.yaml catalog builds valid archives for load order testing."""
    catalog_path = Path("docker/scenarios/catalogs/deploy_order.yaml")
    assert catalog_path.is_file()

    catalog = load_scenario_catalog(catalog_path)
    assert catalog.scenario == "deploy_order"
    assert len(catalog.mods) == 4

    cache_dir = tmp_path / "deploy_order_archives"
    built = build_catalog_archives(catalog, base_cache_dir=cache_dir)
    assert len(built) == 4


def test_bisect_navigator_scenarios(tmp_path) -> None:
    """Verify BisectNavigator drives headless bisection across all requested cases."""
    from docker.scenarios.scenario_lib.bisect_navigator import BisectNavigator
    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine

    db = DatabaseManager(tmp_path / "bisect.sqlite")
    parents = {str(raw): scenario_mod_uid(db, "test_game", raw) for raw in range(900301, 900311)}
    parents["900901"] = scenario_mod_uid(db, "test_game", "900901")

    def _make_manager(mod_list: list[dict[str, Any]]) -> MagicMock:
        mgr = MagicMock()
        mgr.db = db
        mgr.get_local_mods.return_value = mod_list
        mgr.disable_mods_batch.return_value = ([], 0)
        mgr.enable_mods_batch.return_value = ([], 0)
        return mgr

    dep_svc = MagicMock()
    dep_svc.get_core_mod_uids.return_value = {parents["900901"]}
    dep_svc.get_mod_requirements.return_value = []
    dep_svc.get_dependency_statuses_batch.return_value = {}
    dep_svc.is_notes_matching_optional.return_value = False

    # 1. Culprit Mod Case
    mods_culprit = [
        {
            "mod_uid": parents["900901"],
            "title": "TestFramework",
            "is_enabled": True,
            "file_name": "z.zip",
        },
        {
            "mod_uid": parents["900303"],
            "title": "B03 Culprit",
            "is_enabled": True,
            "file_name": "b3.zip",
        },
        {
            "mod_uid": parents["900304"],
            "title": "B04 Weapon",
            "is_enabled": True,
            "file_name": "b4.zip",
        },
        {
            "mod_uid": parents["900305"],
            "title": "B05 Clothes",
            "is_enabled": True,
            "file_name": "b5.zip",
        },
    ]
    mgr1 = _make_manager(mods_culprit)
    engine1 = BisectorEngine(manager=mgr1, dependency_service=dep_svc, auto_deploy=False)
    nav1 = BisectNavigator(engine1, game_id="test_game")
    res1 = nav1.run_scenario(case="culprit", culprit_id=parents["900303"])
    assert res1.is_terminal is True
    assert res1.culprit_mod_uid == parents["900303"]
    assert "Culprit" in (res1.resolution_title or "")

    # 2. Deep Conflict Mod Case
    mods_conflict = [
        {
            "mod_uid": parents["900901"],
            "title": "TestFramework",
            "is_enabled": True,
            "file_name": "z.zip",
        },
        {
            "mod_uid": parents["900306"],
            "title": "B06 Core",
            "is_enabled": True,
            "file_name": "b6.zip",
        },
        {
            "mod_uid": parents["900307"],
            "title": "B07 Override",
            "is_enabled": True,
            "file_name": "b7.zip",
        },
    ]
    mgr2 = _make_manager(mods_conflict)
    engine2 = BisectorEngine(manager=mgr2, dependency_service=dep_svc, auto_deploy=False)
    nav2 = BisectNavigator(engine2, game_id="test_game")
    res2 = nav2.run_scenario(case="conflict", conflict_ids={parents["900306"], parents["900307"]})
    assert res2.is_terminal is True
    assert "Multi-Mod Conflict" in (res2.resolution_title or "")
    assert res2.conflict_handoff is not None

    # 2b. Direct Conflict Resolution Mode (Delta Debugging + Confirmation Sequence)
    mods_conflict_ddmin = [
        {
            "mod_uid": parents["900901"],
            "title": "TestFramework",
            "is_enabled": True,
            "file_name": "z.zip",
        },
        {
            "mod_uid": parents["900304"],
            "title": "B04 Weapon",
            "is_enabled": True,
            "file_name": "b4.zip",
        },
        {
            "mod_uid": parents["900306"],
            "title": "B06 Core",
            "is_enabled": True,
            "file_name": "b6.zip",
        },
        {
            "mod_uid": parents["900307"],
            "title": "B07 Override",
            "is_enabled": True,
            "file_name": "b7.zip",
        },
    ]
    mgr2b = _make_manager(mods_conflict_ddmin)
    engine2b = BisectorEngine(
        manager=mgr2b, dependency_service=dep_svc, auto_deploy=False, mode="conflict"
    )
    nav2b = BisectNavigator(engine2b, game_id="test_game")
    res2b = nav2b.run_conflict_bisection(
        conflict_ids={parents["900306"], parents["900307"]},
        candidate_ids=[parents["900304"], parents["900306"], parents["900307"]],
    )
    assert res2b.is_terminal is True
    assert set(res2b.conflicting_mod_uids) == {parents["900306"], parents["900307"]}
    assert res2b.bisection_mode == "conflict"
    assert "Deep Mod Conflict" in (res2b.resolution_title or "")

    # 3. No Issues / False Negative Case
    mods_clean = [
        {
            "mod_uid": parents["900901"],
            "title": "TestFramework",
            "is_enabled": True,
            "file_name": "z.zip",
        },
        {
            "mod_uid": parents["900301"],
            "title": "B01 Vehicle",
            "is_enabled": True,
            "file_name": "b1.zip",
        },
        {
            "mod_uid": parents["900302"],
            "title": "B02 Weather",
            "is_enabled": True,
            "file_name": "b2.zip",
        },
    ]
    mgr3 = _make_manager(mods_clean)
    engine3 = BisectorEngine(
        manager=mgr3, dependency_service=dep_svc, auto_deploy=False, initial_conflict_check=False
    )
    nav3 = BisectNavigator(engine3, game_id="test_game")
    res3 = nav3.run_scenario(case="no_issues", candidate_ids=[parents["900301"], parents["900302"]])
    assert res3.is_terminal is True
    assert res3.resolution_title == "No Mod Issues Detected"
    assert "clean game install" in (res3.resolution_description or "")

    # 4. Vanilla Baseline Damaged Case
    mgr4 = _make_manager(mods_clean)
    engine4 = BisectorEngine(manager=mgr4, dependency_service=dep_svc, auto_deploy=False)
    nav4 = BisectNavigator(engine4, game_id="test_game")
    res4 = nav4.run_scenario(case="vanilla_damaged")
    assert res4.is_terminal is True
    assert res4.resolution_title == "Base Game Installation Damaged"

    # 5. Core Framework Incompatible / Crash Case
    mgr5 = _make_manager(mods_clean)
    engine5 = BisectorEngine(manager=mgr5, dependency_service=dep_svc, auto_deploy=False)
    nav5 = BisectNavigator(engine5, game_id="test_game")
    res5 = nav5.run_scenario(case="framework_crash")
    assert res5.is_terminal is True
    assert "Core Framework" in (res5.resolution_title or "")

    # 6. Save Prerequisite Triage Case
    mgr6 = _make_manager(mods_clean)
    engine6 = BisectorEngine(manager=mgr6, dependency_service=dep_svc, auto_deploy=False)
    nav6 = BisectNavigator(engine6, game_id="test_game")
    res6 = nav6.run_scenario(case="save_prereq")
    assert res6.is_terminal is False
    assert res6.triage_data.get("save_dependent_confirmed") is True

    # 7. Transitive Dependency Propagation Case
    mods_dep = [
        {
            "mod_uid": parents["900901"],
            "title": "TestFramework",
            "is_enabled": True,
            "file_name": "z.zip",
        },
        {
            "mod_uid": parents["900301"],
            "title": "B01 Lib",
            "is_enabled": True,
            "file_name": "b1.zip",
        },
        {
            "mod_uid": parents["900308"],
            "title": "B08 Dependent",
            "is_enabled": True,
            "file_name": "b8.zip",
        },
        {
            "mod_uid": parents["900304"],
            "title": "B04 Weapon",
            "is_enabled": True,
            "file_name": "b4.zip",
        },
    ]
    mgr7 = _make_manager(mods_dep)
    dep_svc_propagation = MagicMock()
    dep_svc_propagation.get_core_mod_uids.return_value = {parents["900901"]}
    dep_svc_propagation.get_dependency_status.side_effect = lambda gid, mid: (
        [
            {
                "effective_req_uid": parents["900301"],
                "is_optional": False,
                "is_ignored": False,
                "is_external": False,
            }
        ]
        if str(mid) == parents["900308"]
        else []
    )
    dep_svc_propagation.get_dependency_statuses_batch.side_effect = lambda gid, mids: {
        mid: dep_svc_propagation.get_dependency_status(gid, mid) for mid in mids
    }
    dep_svc_propagation.get_mod_requirements.side_effect = lambda gid, mid: (
        [{"req_mod_uid": parents["900301"]}] if str(mid) == parents["900308"] else []
    )
    dep_svc_propagation.is_notes_matching_optional.return_value = False

    engine7 = BisectorEngine(
        manager=mgr7,
        dependency_service=dep_svc_propagation,
        auto_deploy=False,
        initial_conflict_check=False,
    )
    nav7 = BisectNavigator(engine7, game_id="test_game")
    res7 = nav7.run_scenario(
        case="dependency_propagation",
        candidate_ids=[parents["900308"], parents["900304"]],
    )
    assert res7.is_terminal is True

    # 8. Declarative Path Patterns Filtering Case
    mods_filtered = [
        {
            "mod_uid": parents["900901"],
            "title": "TestFramework",
            "is_enabled": True,
            "file_name": "z.zip",
            "files_list": ["mods/plugins/framework.dll"],
        },
        {
            "mod_uid": parents["900303"],
            "title": "B03 Culprit",
            "is_enabled": True,
            "file_name": "b3.zip",
            "files_list": ["mods/scripts/b03/crash.lua"],
        },
        {
            "mod_uid": parents["900304"],
            "title": "B04 Weapon",
            "is_enabled": True,
            "file_name": "b4.zip",
            "files_list": ["archive/pc/mod/b4.archive"],
        },
        {
            "mod_uid": parents["900309"],
            "title": "B09 Script Peer",
            "is_enabled": True,
            "file_name": "b9.zip",
            "files_list": ["mods/scripts/b09/peer.lua"],
        },
        {
            "mod_uid": parents["900310"],
            "title": "B10 Texture",
            "is_enabled": True,
            "file_name": "b10.zip",
            "files_list": ["archive/pc/mod/b10.archive"],
        },
    ]
    mgr8 = _make_manager(mods_filtered)
    engine8 = BisectorEngine(
        manager=mgr8,
        dependency_service=dep_svc,
        auto_deploy=False,
        initial_conflict_check=False,
    )
    nav8 = BisectNavigator(engine8, game_id="test_game")
    res8 = nav8.run_scenario(
        case="filtered_path",
        candidate_ids=[parents["900303"], parents["900304"], parents["900309"], parents["900310"]],
        culprit_id=parents["900303"],
        path_patterns=["mods/scripts/*"],
    )
    assert res8.is_terminal is True
    assert res8.culprit_mod_uid == parents["900303"]

    # 9. Declarative Dependency Filtering Case
    dep_svc_dep_filter = MagicMock()
    dep_svc_dep_filter.get_core_mod_uids.return_value = {parents["900901"]}
    dep_svc_dep_filter.get_dependency_status.side_effect = lambda gid, mid: (
        [
            {
                "effective_req_uid": parents["900301"],
                "is_optional": False,
                "is_ignored": False,
                "is_external": False,
            }
        ]
        if str(mid) == parents["900308"]
        else []
    )
    dep_svc_dep_filter.get_dependency_statuses_batch.side_effect = lambda gid, mids: {
        mid: dep_svc_dep_filter.get_dependency_status(gid, mid) for mid in mids
    }
    dep_svc_dep_filter.get_mod_requirements.side_effect = lambda gid, mid: (
        [{"req_mod_uid": parents["900301"]}] if str(mid) == parents["900308"] else []
    )
    dep_svc_dep_filter.is_notes_matching_optional.return_value = False

    mgr9 = _make_manager(mods_dep)
    engine9 = BisectorEngine(
        manager=mgr9,
        dependency_service=dep_svc_dep_filter,
        auto_deploy=False,
        initial_conflict_check=False,
    )
    nav9 = BisectNavigator(engine9, game_id="test_game")
    res9 = nav9.run_scenario(
        case="filtered_dep",
        candidate_ids=[parents["900301"], parents["900304"], parents["900308"]],
        depends_on=[parents["900301"]],
    )
    assert res9.is_terminal is True


def test_check_container_environment_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    from docker.scenarios.seed_modlist import check_container_environment as modlist_guard
    from docker.scenarios.seed_steam import check_container_environment as steam_guard

    monkeypatch.delenv("DMM_DEV_CONTAINER", raising=False)
    monkeypatch.delenv("DMM_DEV_ALLOW_HOST", raising=False)

    with pytest.raises(SystemExit):
        modlist_guard()

    with pytest.raises(SystemExit):
        steam_guard()

    # Allowed if DMM_DEV_CONTAINER=1
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    modlist_guard()
    steam_guard()

    # Allowed if DMM_DEV_ALLOW_HOST=1
    monkeypatch.delenv("DMM_DEV_CONTAINER", raising=False)
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")
    modlist_guard()
    steam_guard()


def test_resolve_stress_catalog_configurable_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify resolve_catalog_path generates stress catalogs with configurable count and caching."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")

    p10 = resolve_catalog_path("stress", count=10)
    assert p10.is_file()
    assert "stress_10.json" in p10.name
    cat10 = load_scenario_catalog(p10)
    assert len(cat10.mods) == 10

    p25 = resolve_catalog_path("stress", count=25)
    assert p25.is_file()
    assert "stress_25.json" in p25.name
    cat25 = load_scenario_catalog(p25)
    assert len(cat25.mods) == 25


def test_cmd_list_execution(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify cmd_list prints procedural scenarios and available catalogs."""
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")
    args = argparse.Namespace()
    ret = cmd_list(args)
    assert ret == 0

    captured = capsys.readouterr().out
    assert "DMM Scenario Modlists" in captured
    assert "stress" in captured
    assert "security" in captured
    assert "update_chains" in captured
