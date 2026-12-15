"""Behavioral coverage for operation-owned tool availability and registrations."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

from dunamodmanager.core.models.enums import ModSourceType, ToolDeploymentStrategy
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.models.tool_config import PreconfiguredTool, ToolMatchRule
from dunamodmanager.core.services.tool_detection_snapshot import (
    ToolDetectionSnapshot,
    canonical_tool_identity,
    reconcile_registrations,
)


def test_snapshot_reuses_summary_provider_fields_and_enumerates_staging_once(isolated_db, tmp_path):
    db = isolated_db
    staging = tmp_path / "staging"
    staging.mkdir()
    summaries = []
    for index in range(100):
        uid = str(UUID(int=index + 1))
        (staging / f"package_{uid}").mkdir()
        summaries.append(
            {
                "mod_uid": uid,
                "title": f"Package {index}",
                "source": "nexus",
                "provider_mod_id": str(index + 1),
            }
        )
    actual_iterdir = Path.iterdir
    enumerated = []

    def count_iterdir(path):
        if path == staging or path.is_relative_to(tmp_path):
            enumerated.append(path)
        return actual_iterdir(path)

    with (
        patch.object(Path, "iterdir", count_iterdir),
        patch.object(db.identities, "get", side_effect=AssertionError("per-entry identity query")),
        patch.object(
            db.identities, "list_for_game", side_effect=AssertionError("redundant batch query")
        ),
    ):
        snapshot = ToolDetectionSnapshot.capture(
            "test_game", db, [], summaries, staging, nexus_mod_ids={"1", "2", "3", "4", "5"}
        )
        states = [
            snapshot.state_for(
                PreconfiguredTool(
                    id=f"tool_{index}", name="Tool", match=ToolMatchRule(nexus_mod_ids=[str(index)])
                )
            )
            for index in range(1, 6)
        ]
    assert enumerated == [staging]
    assert len(snapshot.packages) == 100
    assert all(state.downloaded and state.staged and not state.registered for state in states)
    assert not any(state.runnable for state in states)


def test_snapshot_batches_missing_associations_and_never_looks_up_empty_id_rules(
    isolated_db, tmp_path, register_test_mod
):
    db = isolated_db
    uid = register_test_mod(db, "42")
    other = register_test_mod(db, "owner/package", source=ModSourceType.GITHUB)
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / f"package_{uid}").mkdir()
    (staging / f"package_{other}").mkdir()
    registration = Tool("saved", "test_game", "Custom", "run.exe", mod_uid=uid)
    summaries = [{"mod_uid": uid, "source": "nexus", "provider_mod_id": None}]
    with (
        patch.object(db.identities, "get", side_effect=AssertionError("per-entry identity query")),
        patch.object(db.identities, "list_for_game", wraps=db.identities.list_for_game) as batch,
    ):
        without_ids = ToolDetectionSnapshot.capture(
            "test_game", db, [registration], summaries, staging
        )
        assert not without_ids.provider_ids
        batch.assert_not_called()
        snapshot = ToolDetectionSnapshot.capture(
            "test_game", db, [registration], summaries, staging, nexus_mod_ids={"42"}
        )
        batch.assert_called_once_with("test_game")
    assert snapshot.provider_ids == {uid: "42"}
    preset = PreconfiguredTool("utility", "Utility", match=ToolMatchRule(nexus_mod_ids=["42"]))
    assert snapshot.state_for(preset).registered
    assert snapshot.state_for(preset).downloaded
    assert snapshot.state_for(preset).staged
    assert not snapshot.state_for(preset).runnable


def test_builtin_and_downloaded_tools_remain_unregistered_until_configured(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    game = tmp_path / "game"
    (game / "tools").mkdir(parents=True)
    executable = game / "tools" / "utility.exe"
    executable.write_bytes(b"MZexample")
    preset = PreconfiguredTool(
        "utility",
        "Utility",
        executable_path="tools/utility.exe",
        command_args="--inspect",
        match=ToolMatchRule(nexus_mod_ids=["42"], exe_names=["utility.exe"]),
    )
    uid = str(UUID(int=1))
    summaries = [
        {"mod_uid": uid, "source": "nexus", "provider_mod_id": "42", "status": "Downloaded"}
    ]
    snapshot = ToolDetectionSnapshot.capture(
        "test_game",
        registered_tools=[],
        installed_mod_summaries=summaries,
        staging_root=staging,
        game_root=game,
        nexus_mod_ids={"42"},
    )
    candidates = snapshot.game_local_candidates([preset])
    assert len(candidates) == 1
    assert candidates[0].executable_path == str(executable)
    assert candidates[0].command_args == "--inspect"
    state = snapshot.state_for(preset, candidates)
    assert state.downloaded
    assert not state.staged
    assert state.game_local_available and state.runnable
    assert not state.registered
    executable.unlink()
    refreshed = ToolDetectionSnapshot.capture(
        "test_game",
        registered_tools=[],
        installed_mod_summaries=summaries,
        staging_root=staging,
        game_root=game,
        nexus_mod_ids={"42"},
    )
    assert refreshed.game_local_candidates([preset]) == []
    state = refreshed.state_for(preset)
    assert state.downloaded and not state.game_local_available and not state.runnable
    assert not state.registered


def test_registration_readiness_does_not_fall_back_to_staging_for_game_directory(tmp_path):
    uid = str(UUID(int=1))
    staging = tmp_path / "staging"
    package = staging / f"package_{uid}"
    package.mkdir(parents=True)
    (package / "tool.exe").write_bytes(b"MZexample")
    game = tmp_path / "game"
    game.mkdir()
    registration = Tool(
        "saved",
        "test_game",
        "Custom",
        "tool.exe",
        mod_uid=uid,
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
    )
    preset = PreconfiguredTool("utility", "Utility", match=ToolMatchRule(exe_names=["tool.exe"]))
    snapshot = ToolDetectionSnapshot.capture(
        "test_game",
        registered_tools=[registration],
        installed_mod_summaries=[],
        staging_root=staging,
        game_root=game,
    )
    state = snapshot.state_for(preset)
    assert state.registered and state.staged and not state.runnable
    assert snapshot.executable_for(registration) == game / "tool.exe"
    (game / "tool.exe").symlink_to(package / "tool.exe")
    assert snapshot.state_for(preset).runnable
    assert snapshot.executable_for(registration) == game / "tool.exe"


def test_discovery_reconciliation_preserves_saved_settings_and_reports_duplicates():
    uid = str(UUID(int=1))
    saved = Tool("old", "test_game", "Custom", "bin/tool.exe", mod_uid=uid, command_args="--mine")
    duplicate = replace(saved, tool_id="old_duplicate", command_args="--another")
    candidate = replace(saved, tool_id="improved", command_args="--default")
    separate = replace(candidate, tool_id="separate", mod_uid=str(UUID(int=2)))
    collision = replace(candidate, tool_id="old", executable_path="other/tool.exe")
    result = reconcile_registrations([candidate, separate, collision], [saved, duplicate])
    assert result.tools == (saved, duplicate, separate)
    assert result.duplicate_registrations == ((saved, duplicate),)
    assert result.id_conflicts == ((collision, saved),)
    assert saved.command_args == "--mine" and duplicate.command_args == "--another"
    assert canonical_tool_identity(saved) != canonical_tool_identity(separate)


def test_entry_specific_registration_does_not_hide_other_package_entry_point(tmp_path):
    uid = str(UUID(int=1))
    registration = Tool("package_gui", "test_game", "GUI", "gui.exe", mod_uid=uid)
    snapshot = ToolDetectionSnapshot.capture(
        "test_game",
        registered_tools=[registration],
        installed_mod_summaries=[{"mod_uid": uid, "source": "nexus", "provider_mod_id": "42"}],
        staging_root=tmp_path,
        nexus_mod_ids={"42"},
    )
    cli = PreconfiguredTool(
        "cli", "CLI", match=ToolMatchRule(nexus_mod_ids=["42"], exe_names=["cli.exe"])
    )
    assert snapshot.state_for(cli).downloaded
    assert not snapshot.state_for(cli).registered


def test_snapshot_does_not_retain_mutable_caller_records(tmp_path):
    saved = Tool("saved", "test_game", "Custom", "tool.exe")
    summary = {"title": "Package"}
    snapshot = ToolDetectionSnapshot.capture(
        "test_game",
        registered_tools=[saved],
        installed_mod_summaries=[summary],
        staging_root=tmp_path,
    )
    saved.command_args = "--changed"
    summary["title"] = "Changed"
    assert snapshot.registered_tools[0].command_args == ""
    assert snapshot.summaries[0]["title"] == "Package"
    with pytest.raises(TypeError):
        snapshot.summaries[0]["title"] = "Changed"


def test_snapshot_propagates_enumeration_failure(tmp_path):
    with (
        patch.object(Path, "iterdir", side_effect=PermissionError("denied")),
        pytest.raises(PermissionError),
    ):
        ToolDetectionSnapshot.capture(
            "test_game", registered_tools=[], installed_mod_summaries=[], staging_root=tmp_path
        )


def test_game_local_discovery_rejects_symlink_escape(tmp_path):
    game = tmp_path / "game"
    game.mkdir()
    outside = tmp_path / "outside.exe"
    outside.write_bytes(b"MZexample")
    (game / "tool.exe").symlink_to(outside)
    snapshot = ToolDetectionSnapshot.capture(
        "test_game",
        registered_tools=[],
        installed_mod_summaries=[],
        staging_root=tmp_path / "absent",
        game_root=game,
    )
    preset = PreconfiguredTool("utility", "Utility", executable_path="tool.exe")
    assert snapshot.game_local_candidates([preset]) == []
    assert not snapshot.state_for(preset).game_local_available


def test_registration_shared_basename_requires_matching_provider_package(tmp_path):
    uid = str(UUID(int=1))
    saved = Tool("custom", "test_game", "Custom", "tool.exe", mod_uid=uid)
    snapshot = ToolDetectionSnapshot.capture(
        "test_game",
        registered_tools=[saved],
        installed_mod_summaries=[{"mod_uid": uid, "source": "nexus", "provider_mod_id": "1"}],
        staging_root=tmp_path,
        nexus_mod_ids={"1", "2"},
    )
    alpha = PreconfiguredTool(
        "alpha", "Alpha", match=ToolMatchRule(nexus_mod_ids=["1"], exe_names=["tool.exe"])
    )
    beta = PreconfiguredTool(
        "beta", "Beta", match=ToolMatchRule(nexus_mod_ids=["2"], exe_names=["tool.exe"])
    )
    assert snapshot.state_for(alpha).registered
    assert not snapshot.state_for(beta).registered
    assert not snapshot.state_for(beta, [saved]).candidates


def test_registration_preset_id_suffix_does_not_match_another_entry_point(tmp_path):
    uid = str(UUID(int=1))
    unrelated = Tool(f"{uid}_other_alpha", "test_game", "Other Alpha", "other.exe", mod_uid=uid)
    snapshot = ToolDetectionSnapshot.capture(
        "test_game", registered_tools=[unrelated], installed_mod_summaries=[], staging_root=tmp_path
    )
    alpha = PreconfiguredTool("alpha", "Alpha", match=ToolMatchRule(exe_names=["alpha.exe"]))
    assert not snapshot.state_for(alpha).registered
    genuine = replace(unrelated, tool_id=f"{uid}_alpha", executable_path="customized.exe")
    snapshot = replace(snapshot, registered_tools=(genuine,))
    assert snapshot.state_for(alpha).registered
    assert snapshot.state_for(alpha).registrations == (genuine,)


def test_builtin_reconciliation_preserves_legacy_relative_registration(tmp_path):
    game_root = tmp_path / "game"
    executable = game_root / "tools" / "editor.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"MZexample")
    saved = Tool(
        "legacy_editor", "test_game", "My Editor", "tools/editor.exe", command_args="--custom"
    )
    preset = PreconfiguredTool("editor", "Editor", executable_path="tools/editor.exe")
    snapshot = ToolDetectionSnapshot.capture(
        "test_game",
        registered_tools=[saved],
        installed_mod_summaries=[],
        staging_root=tmp_path / "staging",
        game_root=game_root,
    )
    discovered = snapshot.game_local_candidates([preset])
    assert len(discovered) == 1
    assert discovered[0].executable_path == str(executable)
    result = reconcile_registrations(discovered, [saved], game_root=game_root)
    assert result.tools == (saved,)
    assert result.tools[0] is saved
    assert result.tools[0].executable_path == "tools/editor.exe"
    assert result.tools[0].command_args == "--custom"
    assert not result.duplicate_registrations
    assert not result.id_conflicts

    existing_duplicate = replace(
        discovered[0], tool_id="another_saved_editor", command_args="--other-custom"
    )
    result = reconcile_registrations(discovered, [saved, existing_duplicate], game_root=game_root)
    assert result.tools == (saved, existing_duplicate)
    assert result.duplicate_registrations == ((saved, existing_duplicate),)
    assert existing_duplicate.command_args == "--other-custom"
