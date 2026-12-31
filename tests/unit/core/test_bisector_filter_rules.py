"""Unit tests for declarative bisection filter rules in troubleshooting engine."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.core.troubleshooting.bisector import BisectorEngine
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import (
    TroubleshootConfig,
    TroubleshootNodeType,
    TroubleshootStep,
)
from dunamodmanager.core.troubleshooting.state import BisectorState
from tests.bisector_helpers import dependency_service_mock


def _create_mock_manager(mods: list[dict[str, str | bool]]) -> MagicMock:
    """Helper to configure mock ModManager for bisection tests."""
    mgr = MagicMock()
    mgr.get_local_mods.return_value = mods
    mgr.enable_mods_batch.return_value = BatchResult([], [])
    mgr.disable_mods_batch.return_value = BatchResult([], [])
    return mgr


def test_troubleshoot_step_filter_rules_parsing():
    """Verify TroubleshootStep parses declarative filter_rules from various schema shapes."""
    # Top-level depends_on and path_patterns
    step1 = TroubleshootStep.from_dict(
        "step_1",
        {
            "type": "bisector",
            "depends_on": ["107", "compiler_tool"],
            "path_patterns": ["r6/scripts/*", "*.reds"],
        },
    )
    assert step1.depends_on == ["107", "compiler_tool"]
    assert step1.path_patterns == ["r6/scripts/*", "*.reds"]
    assert step1.filter_rules.get("depends_on") == ["107", "compiler_tool"]
    assert step1.filter_rules.get("path_patterns") == ["r6/scripts/*", "*.reds"]

    # Nested filter_rules mapping
    step2 = TroubleshootStep.from_dict(
        "step_2",
        {
            "type": "bisector",
            "filter_rules": {
                "depends_on": ["framework_mod"],
                "path_patterns": ["*.asi"],
            },
        },
    )
    assert step2.depends_on == ["framework_mod"]
    assert step2.path_patterns == ["*.asi"]

    # Serialization roundtrip
    d = step1.to_dict()
    assert d["depends_on"] == ["107", "compiler_tool"]
    assert d["path_patterns"] == ["r6/scripts/*", "*.reds"]


def test_bisector_state_filter_rules_serialization():
    """Verify BisectorState serializes and restores filter_rules cleanly."""
    state = BisectorState(
        game_id="test_game",
        filter_rules={"depends_on": ["107"], "path_patterns": ["*.dll"]},
    )
    serialized = state.to_dict()
    assert serialized["filter_rules"] == {"depends_on": ["107"], "path_patterns": ["*.dll"]}

    restored = BisectorState.from_dict(serialized)
    assert restored.filter_rules == {"depends_on": ["107"], "path_patterns": ["*.dll"]}


def test_bisection_scope_filtering_by_dependencies():
    """Verify bisection scope restricts candidates by mod dependencies (direct and transitive)."""
    mods = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "Script Mod",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc",
            "title": "Texture Mod",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
        {
            "mod_uid": "6ae1a438-b5b3-527a-8400-328f64e81c07",
            "title": "Sub-Script Mod",
            "is_enabled": True,
            "file_name": "m3.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    # m1 directly depends on 107 (compiler_tool)
    # m2 has no dependencies
    # m3 depends on m1 (transitive dependency on 107)
    def _mock_reqs(game_name: str, mod_uid: str):
        if str(mod_uid) == "aa28c91d-6eaa-5f16-9034-419d9585236d":
            return [{"effective_req_uid": "107", "req_mod_name": "compiler_tool"}]
        if str(mod_uid) == "6ae1a438-b5b3-527a-8400-328f64e81c07":
            return [
                {
                    "effective_req_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
                    "req_mod_name": "Script Mod",
                }
            ]
        return []

    dep_svc.get_dependency_status.side_effect = _mock_reqs

    engine = BisectorEngine(
        manager=mgr,
        dependency_service=dep_svc,
        depends_on=["107"],
    )
    step_info = engine.start_bisection("test_game")

    # Only m1 and m3 depend on 107 (directly or transitively); m2 is excluded
    assert "aa28c91d-6eaa-5f16-9034-419d9585236d" in engine.candidates
    assert "6ae1a438-b5b3-527a-8400-328f64e81c07" in engine.candidates
    assert "45688498-368f-55af-bbdd-d7725b902bfc" not in engine.candidates
    assert step_info.candidate_pool_size == 2


def test_bisection_scope_filtering_by_path_patterns(tmp_path: Path):
    """Verify bisection scope restricts candidates by staged file path patterns."""
    mods = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "ScriptMod",
            "is_enabled": True,
            "file_name": "m1.zip",
            "staged_files": ["r6/scripts/MyMod/script.reds"],
        },
        {
            "mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc",
            "title": "TextureMod",
            "is_enabled": True,
            "file_name": "m2.zip",
            "staged_files": ["archive/pc/mod/texture.archive"],
        },
        {
            "mod_uid": "6ae1a438-b5b3-527a-8400-328f64e81c07",
            "title": "PluginMod",
            "is_enabled": True,
            "file_name": "m3.zip",
            "staged_files": ["bin/x64/plugins/hook.asi"],
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    engine = BisectorEngine(
        manager=mgr,
        dependency_service=dep_svc,
        path_patterns=["r6/scripts/*", "*.asi"],
    )
    step_info = engine.start_bisection("test_game")

    # m1 has r6/scripts/..., m3 has .asi; m2 only has .archive
    assert "aa28c91d-6eaa-5f16-9034-419d9585236d" in engine.candidates
    assert "6ae1a438-b5b3-527a-8400-328f64e81c07" in engine.candidates
    assert "45688498-368f-55af-bbdd-d7725b902bfc" not in engine.candidates
    assert step_info.candidate_pool_size == 2


def test_bisection_scope_filtering_combined():
    """Verify combining depends_on and path_patterns restricts to candidates matching both."""
    mods = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "ScriptMod",
            "is_enabled": True,
            "file_name": "m1.zip",
            "staged_files": ["r6/scripts/MyMod/script.reds"],
        },
        {
            "mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc",
            "title": "OtherScript",
            "is_enabled": True,
            "file_name": "m2.zip",
            "staged_files": ["r6/scripts/Other/other.reds"],
        },
        {
            "mod_uid": "6ae1a438-b5b3-527a-8400-328f64e81c07",
            "title": "MeshMod",
            "is_enabled": True,
            "file_name": "m3.zip",
            "staged_files": ["archive/pc/mod/mesh.archive"],
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    # m1 depends on framework ("framework_id") and has r6/scripts
    # m2 has r6/scripts but has no framework dependency
    # m3 depends on framework but only has .archive
    def _mock_reqs(game_name: str, mod_uid: str):
        if str(mod_uid) in (
            "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "6ae1a438-b5b3-527a-8400-328f64e81c07",
        ):
            return [{"effective_req_uid": "framework_id", "req_mod_name": "Core Framework"}]
        return []

    dep_svc.get_dependency_status.side_effect = _mock_reqs

    engine = BisectorEngine(
        manager=mgr,
        dependency_service=dep_svc,
        filter_rules={
            "depends_on": ["framework_id"],
            "path_patterns": ["r6/scripts/*"],
        },
    )
    step_info = engine.start_bisection("test_game")

    # Only m1 satisfies BOTH depends_on=framework_id AND path_patterns=r6/scripts/*
    assert engine.candidates == ["aa28c91d-6eaa-5f16-9034-419d9585236d"]
    assert step_info.candidate_pool_size == 1


def test_troubleshooting_engine_execution_with_filter_rules():
    """Verify TroubleshootingEngine passes declarative filter rules from step to result data."""
    step = TroubleshootStep(
        id="bisect_test",
        type=TroubleshootNodeType.BISECTOR,
        depends_on=["107"],
        path_patterns=["*.reds"],
        filter_rules={"depends_on": ["107"], "path_patterns": ["*.reds"]},
    )
    cfg = TroubleshootConfig(steps={"bisect_test": step})
    ctx = MagicMock()
    ctx.manager = MagicMock()
    ctx.dependencies = MagicMock()

    engine = TroubleshootingEngine()
    result = engine.execute_step(cfg, "bisect_test", ctx)

    assert result.data["type"] == "bisector"
    assert result.data["depends_on"] == ["107"]
    assert result.data["path_patterns"] == ["*.reds"]
    assert result.data["filter_rules"] == {"depends_on": ["107"], "path_patterns": ["*.reds"]}

    bisector = engine.create_bisector(
        ctx,
        filter_rules=result.data["filter_rules"],
        depends_on=result.data["depends_on"],
        path_patterns=result.data["path_patterns"],
    )
    assert bisector.state.filter_rules.get("depends_on") == ["107"]
    assert bisector.state.filter_rules.get("path_patterns") == ["*.reds"]


def test_bisection_scope_filtering_operator_any():
    """Verify operator='any' matches candidates with EITHER dependency OR pattern."""
    mods = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "ScriptMod",
            "is_enabled": True,
            "file_name": "m1.zip",
            "staged_files": ["r6/scripts/MyMod/script.reds"],
        },
        {
            "mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc",
            "title": "TextureMod",
            "is_enabled": True,
            "file_name": "m2.zip",
            "staged_files": ["archive/pc/mod/texture.archive"],
        },
        {
            "mod_uid": "6ae1a438-b5b3-527a-8400-328f64e81c07",
            "title": "CETMod",
            "is_enabled": True,
            "file_name": "m3.zip",
            "staged_files": ["archive/pc/mod/cet_asset.archive"],
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    def _mock_reqs(game_name: str, mod_uid: str):
        if str(mod_uid) == "6ae1a438-b5b3-527a-8400-328f64e81c07":
            return [{"effective_req_uid": "107", "req_mod_name": "Core Framework"}]
        return []

    dep_svc.get_dependency_status.side_effect = _mock_reqs

    engine = BisectorEngine(
        manager=mgr,
        dependency_service=dep_svc,
        filter_rules={
            "operator": "any",
            "depends_on": ["107"],
            "path_patterns": ["r6/scripts/*"],
        },
    )
    step_info = engine.start_bisection("test_game")

    # m1 matches path_pattern, m3 matches depends_on; m2 matches neither
    assert set(engine.candidates) == {
        "aa28c91d-6eaa-5f16-9034-419d9585236d",
        "6ae1a438-b5b3-527a-8400-328f64e81c07",
    }
    assert step_info.candidate_pool_size == 2


def test_refresh_scope_tags_preserves_filter_rules():
    """Verify refresh_scope_tags preserves bisection filter_rules."""
    mods = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "Script Mod",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc",
            "title": "Texture Mod",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    mgr.get_all_mod_tags.return_value = {}
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    def _mock_reqs(game_name: str, mod_uid: str):
        if str(mod_uid) == "aa28c91d-6eaa-5f16-9034-419d9585236d":
            return [{"effective_req_uid": "107", "req_mod_name": "Core Framework"}]
        return []

    dep_svc.get_dependency_status.side_effect = _mock_reqs

    engine = BisectorEngine(
        manager=mgr,
        dependency_service=dep_svc,
        depends_on=["107"],
    )
    engine.start_bisection("test_game")
    assert engine.candidates == ["aa28c91d-6eaa-5f16-9034-419d9585236d"]

    # Re-invoking refresh_scope_tags should keep m1 and exclude m2
    engine.refresh_scope_tags("test_game")
    assert engine.candidates == ["aa28c91d-6eaa-5f16-9034-419d9585236d"]


def test_skip_to_bisection_preserves_state_filter_rules():
    """Verify skip_to_bisection without arguments preserves state filter rules."""
    mods = [
        {
            "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
            "title": "Script Mod",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc",
            "title": "Texture Mod",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    def _mock_reqs(game_name: str, mod_uid: str):
        if str(mod_uid) == "aa28c91d-6eaa-5f16-9034-419d9585236d":
            return [{"effective_req_uid": "107", "req_mod_name": "Core Framework"}]
        return []

    dep_svc.get_dependency_status.side_effect = _mock_reqs

    engine = BisectorEngine(
        manager=mgr,
        dependency_service=dep_svc,
        depends_on=["107"],
    )
    step_info = engine.skip_to_bisection("test_game")
    assert engine.candidates == ["aa28c91d-6eaa-5f16-9034-419d9585236d"]
    assert step_info.candidate_pool_size == 1


def test_start_bisection_accepts_initial_conflict_check_kwarg():
    """Verify start_bisection accepts initial_conflict_check kwarg without throwing TypeError."""
    mgr = _create_mock_manager([])
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc, initial_conflict_check=True)
    assert engine.initial_conflict_check is True

    step_info = engine.start_bisection("test_game", initial_conflict_check=False)
    assert engine.initial_conflict_check is False
    assert step_info.candidate_pool_size == 0


def test_skip_to_bisection_applies_initial_conflict_check():
    """Verify skip_to_bisection updates initial_conflict_check when explicitly provided."""
    mgr = _create_mock_manager([])
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc, initial_conflict_check=True)
    assert engine.initial_conflict_check is True

    engine.skip_to_bisection("test_game", initial_conflict_check=False)
    assert engine.initial_conflict_check is False

    engine.skip_to_bisection("test_game", initial_conflict_check=True)
    assert engine.initial_conflict_check is True


def test_bisection_entry_points_reject_unknown_kwargs():
    """Verify start_bisection and skip_to_bisection reject unexpected keyword arguments."""
    mgr = _create_mock_manager([])
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)

    with pytest.raises(TypeError, match="unexpected_option"):
        engine.start_bisection("test_game", unexpected_option=True)  # type: ignore[call-arg]

    with pytest.raises(TypeError, match="unexpected_option"):
        engine.skip_to_bisection("test_game", unexpected_option=True)  # type: ignore[call-arg]
