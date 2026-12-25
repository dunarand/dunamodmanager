"""State models and serialization for the bisection engine."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from dunamodmanager.core.troubleshooting.conflict import ConflictHandoffPackage
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    TroubleshootSeverity,
)

logger = logging.getLogger(__name__)


class BisectorStage(StrEnum):
    """Stages of the dependency-aware bisection and triage process."""

    STAGE_0_VANILLA = "stage_0_vanilla"
    STAGE_0_TRIAGE = "stage_0_triage"
    STAGE_0_PREREQ_BISECT = "stage_0_prereq_bisect"
    STAGE_1_FRAMEWORK = "stage_1_framework"
    STAGE_SCOPE_CONFIG = "stage_scope_config"
    STAGE_2_BISECTION = "stage_2_bisection"
    STAGE_COMBINED_VERIFY = "stage_combined_verify"
    STAGE_ISOLATED_VERIFY = "stage_isolated_verify"
    STAGE_ISOLATED_CONTROL = "stage_isolated_control"
    STAGE_CONFLICT_MINIMIZE = "stage_conflict_minimize"
    STAGE_CONFLICT_CONFIRM = "stage_conflict_confirm"
    COMPLETE = "complete"
    ABORTED = "aborted"


@dataclass
class BisectionHistoryFrame:
    """Snapshot of a bisection step's state to support backward navigation (undo)."""

    step_number: int
    stage: BisectorStage
    candidates: list[str]
    current_test_group: set[str]
    testing_complement: bool
    complement_candidates: list[str]
    last_reproducing_step: int | None
    last_reproducing_group: list[str]
    deployed_mod_uids: set[str]
    initial_conflict_check_done: bool | None = None
    conflict_granularity: int = 2
    conflict_subsets: list[list[str]] = field(default_factory=list)
    conflict_subset_index: int = 0
    conflict_testing_complements: bool = False
    conflict_minimal_set: list[str] = field(default_factory=list)
    conflict_confirm_phase: str = ""
    conflict_pair: tuple[str, ...] = field(default_factory=tuple)
    culprit_mod_uid: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize history frame to dictionary."""
        return {
            "step_number": self.step_number,
            "stage": self.stage.value if hasattr(self.stage, "value") else str(self.stage),
            "candidates": list(self.candidates),
            "current_test_group": sorted(list(self.current_test_group)),
            "testing_complement": self.testing_complement,
            "complement_candidates": list(self.complement_candidates),
            "last_reproducing_step": self.last_reproducing_step,
            "last_reproducing_group": list(self.last_reproducing_group),
            "deployed_mod_uids": sorted(list(self.deployed_mod_uids)),
            "initial_conflict_check_done": self.initial_conflict_check_done,
            "conflict_granularity": self.conflict_granularity,
            "conflict_subsets": [list(s) for s in self.conflict_subsets],
            "conflict_subset_index": self.conflict_subset_index,
            "conflict_testing_complements": self.conflict_testing_complements,
            "conflict_minimal_set": list(self.conflict_minimal_set),
            "conflict_confirm_phase": self.conflict_confirm_phase,
            "conflict_pair": list(self.conflict_pair),
            "culprit_mod_uid": self.culprit_mod_uid,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BisectionHistoryFrame:
        """Deserialize history frame from dictionary."""
        pair_raw = data.get("conflict_pair", [])
        pair_tuple: tuple[str, ...] = (
            (str(pair_raw[0]), str(pair_raw[1]))
            if isinstance(pair_raw, (list, tuple)) and len(pair_raw) == 2
            else ()
        )
        return cls(
            step_number=int(data.get("step_number", 1)),
            stage=BisectorStage(data.get("stage", BisectorStage.STAGE_2_BISECTION.value)),
            candidates=[str(c) for c in data.get("candidates", [])],
            current_test_group=set(str(m) for m in data.get("current_test_group", [])),
            testing_complement=bool(data.get("testing_complement", False)),
            complement_candidates=[str(c) for c in data.get("complement_candidates", [])],
            last_reproducing_step=(
                int(data["last_reproducing_step"])
                if data.get("last_reproducing_step") is not None
                else None
            ),
            last_reproducing_group=[str(m) for m in data.get("last_reproducing_group", [])],
            deployed_mod_uids=set(str(m) for m in data.get("deployed_mod_uids", [])),
            initial_conflict_check_done=data.get("initial_conflict_check_done"),
            conflict_granularity=int(data.get("conflict_granularity", 2)),
            conflict_subsets=[
                [str(x) for x in s] for s in data.get("conflict_subsets", []) if isinstance(s, list)
            ],
            conflict_subset_index=int(data.get("conflict_subset_index", 0)),
            conflict_testing_complements=bool(data.get("conflict_testing_complements", False)),
            conflict_minimal_set=[str(m) for m in data.get("conflict_minimal_set", [])],
            conflict_confirm_phase=str(data.get("conflict_confirm_phase", "")),
            conflict_pair=pair_tuple,
            culprit_mod_uid=data.get("culprit_mod_uid"),
        )


@dataclass
class BisectorStepInfo:
    """Status and presentation metadata for the current bisection step."""

    stage: BisectorStage
    step_number: int
    total_steps: int
    deployed_mod_uids: set[str] = field(default_factory=set)
    deployed_mod_names: list[str] = field(default_factory=list)
    deployed_mod_entries: list[tuple[str, str]] = field(default_factory=list)
    candidate_pool_size: int = 0
    prompt_title: str = ""
    prompt_message: str = ""
    culprit_mod_uid: str | None = None
    culprit_mod_title: str | None = None
    culprit_mod_name: str | None = None
    steam_app_id: str | None = None
    is_terminal: bool = False
    resolution_title: str | None = None
    resolution_severity: TroubleshootSeverity = TroubleshootSeverity.INFO
    resolution_description: str | None = None
    resolution_actions: list[ResolutionAction] = field(default_factory=list)
    is_deployed: bool = False
    to_enable_count: int = 0
    to_disable_count: int = 0
    dependency_conflicts: list[str] = field(default_factory=list)
    save_prereq_ids: list[str] = field(default_factory=list)
    triage_data: dict[str, Any] = field(default_factory=dict)
    can_go_back: bool = False
    conflict_handoff: ConflictHandoffPackage | None = None
    conflicting_mod_uids: list[str] = field(default_factory=list)
    conflicting_mod_titles: list[str] = field(default_factory=list)
    bisection_mode: str = "culprit"
    deployment_drifted: bool = False
    drift_reason: str | None = None
    unexpected_mod_uids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize step info to dictionary."""
        return {
            "stage": self.stage.value,
            "step_number": self.step_number,
            "total_steps": self.total_steps,
            "deployed_mod_uids": sorted(list(self.deployed_mod_uids)),
            "deployed_mod_names": self.deployed_mod_names,
            "candidate_pool_size": self.candidate_pool_size,
            "prompt_title": self.prompt_title,
            "prompt_message": self.prompt_message,
            "culprit_mod_uid": self.culprit_mod_uid,
            "culprit_mod_title": self.culprit_mod_title,
            "is_terminal": self.is_terminal,
            "resolution_title": self.resolution_title,
            "resolution_severity": self.resolution_severity.value,
            "resolution_description": self.resolution_description,
            "resolution_actions": [a.to_dict() for a in self.resolution_actions],
            "is_deployed": self.is_deployed,
            "to_enable_count": self.to_enable_count,
            "to_disable_count": self.to_disable_count,
            "dependency_conflicts": self.dependency_conflicts,
            "save_prereq_ids": self.save_prereq_ids,
            "triage_data": self.triage_data,
            "can_go_back": self.can_go_back,
            "conflict_handoff": (
                self.conflict_handoff.to_dict() if self.conflict_handoff else None
            ),
            "conflicting_mod_uids": list(self.conflicting_mod_uids),
            "conflicting_mod_titles": list(self.conflicting_mod_titles),
            "bisection_mode": self.bisection_mode,
            "deployment_drifted": self.deployment_drifted,
            "drift_reason": self.drift_reason,
            "unexpected_mod_uids": list(self.unexpected_mod_uids),
        }


@dataclass
class BisectorState:
    """Encapsulates mutable state for the bisection search engine."""

    game_id: str = ""
    profile_id: str | None = None
    stage: BisectorStage = BisectorStage.STAGE_0_VANILLA
    bisection_mode: str = "culprit"
    initial_conflict_check: bool = True
    initial_conflict_check_done: bool = False
    core_framework_ids: set[str] = field(default_factory=set)
    always_include_ids: set[str] = field(default_factory=set)
    never_include_ids: set[str] = field(default_factory=set)
    save_prereq_ids: set[str] = field(default_factory=set)
    dependency_conflicts: list[str] = field(default_factory=list)
    initial_active_ids: set[str] = field(default_factory=set)
    currently_deployed_ids: set[str] = field(default_factory=set)
    mod_metadata: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    mod_active_items: dict[str, list[tuple[str, str, str]]] = field(default_factory=dict)
    candidates: list[str] = field(default_factory=list)
    current_test_group: set[str] = field(default_factory=set)
    testing_complement: bool = False
    complement_candidates: list[str] = field(default_factory=list)
    step_number: int = 0
    total_estimated_steps: int = 0
    culprit_mod_uid: str | None = None
    is_step_deployed: bool = False
    deployment_failed: bool = False
    history: list[dict[str, Any]] = field(default_factory=list)
    history_frames: list[BisectionHistoryFrame] = field(default_factory=list)
    last_reproducing_step: int | None = None
    last_reproducing_group: list[str] = field(default_factory=list)
    conflict_handoff: ConflictHandoffPackage | None = None
    prereq_pool: list[str] = field(default_factory=list)
    prereq_confirmed: set[str] = field(default_factory=set)
    prereq_step_number: int = 0
    prereq_granularity: int = 2
    prereq_chunk_index: int = 0
    prereq_testing_confirmation: bool = False
    prereq_tested_bootable: set[str] = field(default_factory=set)
    conflict_granularity: int = 2
    conflict_subsets: list[list[str]] = field(default_factory=list)
    conflict_subset_index: int = 0
    conflict_testing_complements: bool = False
    conflict_minimal_set: list[str] = field(default_factory=list)
    conflict_confirm_phase: str = ""
    conflict_pair: tuple[str, ...] = field(default_factory=tuple)
    filter_rules: dict[str, Any] = field(default_factory=dict)
    drift_detected: bool = False
    drift_reason: str | None = None
    unexpected_mod_uids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize state to a JSON-safe dictionary."""
        return {
            "game_id": self.game_id,
            "profile_id": self.profile_id,
            "stage": self.stage.value,
            "bisection_mode": self.bisection_mode,
            "initial_conflict_check": self.initial_conflict_check,
            "initial_conflict_check_done": self.initial_conflict_check_done,
            "core_framework_ids": sorted(list(self.core_framework_ids)),
            "always_include_ids": sorted(list(self.always_include_ids)),
            "never_include_ids": sorted(list(self.never_include_ids)),
            "save_prereq_ids": sorted(list(self.save_prereq_ids)),
            "dependency_conflicts": list(self.dependency_conflicts),
            "initial_active_ids": sorted(list(self.initial_active_ids)),
            "currently_deployed_ids": sorted(list(self.currently_deployed_ids)),
            "mod_metadata": self.mod_metadata,
            "mod_active_items": {k: list(v) for k, v in self.mod_active_items.items()},
            "candidates": list(self.candidates),
            "current_test_group": sorted(list(self.current_test_group)),
            "testing_complement": self.testing_complement,
            "complement_candidates": list(self.complement_candidates),
            "step_number": self.step_number,
            "total_estimated_steps": self.total_estimated_steps,
            "culprit_mod_uid": self.culprit_mod_uid,
            "is_step_deployed": self.is_step_deployed,
            "deployment_failed": self.deployment_failed,
            "history": self.history,
            "history_frames": [f.to_dict() for f in self.history_frames],
            "last_reproducing_step": self.last_reproducing_step,
            "last_reproducing_group": list(self.last_reproducing_group),
            "conflict_handoff": (
                self.conflict_handoff.to_dict() if self.conflict_handoff else None
            ),
            "prereq_pool": list(self.prereq_pool),
            "prereq_confirmed": sorted(list(self.prereq_confirmed)),
            "prereq_step_number": self.prereq_step_number,
            "prereq_granularity": self.prereq_granularity,
            "prereq_chunk_index": self.prereq_chunk_index,
            "prereq_testing_confirmation": self.prereq_testing_confirmation,
            "prereq_tested_bootable": sorted(list(self.prereq_tested_bootable)),
            "conflict_granularity": self.conflict_granularity,
            "conflict_subsets": [list(s) for s in self.conflict_subsets],
            "conflict_subset_index": self.conflict_subset_index,
            "conflict_testing_complements": self.conflict_testing_complements,
            "conflict_minimal_set": list(self.conflict_minimal_set),
            "conflict_confirm_phase": self.conflict_confirm_phase,
            "conflict_pair": list(self.conflict_pair),
            "filter_rules": dict(self.filter_rules),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> BisectorState:
        """Deserialize state from dictionary."""
        stage_str = str(d.get("stage", BisectorStage.STAGE_0_VANILLA.value))
        try:
            stage = BisectorStage(stage_str)
        except ValueError as err:
            logger.debug("Unknown stage '%s', defaulting to STAGE_0_VANILLA: %s", stage_str, err)
            stage = BisectorStage.STAGE_0_VANILLA

        history_frames = [
            BisectionHistoryFrame.from_dict(f)
            for f in d.get("history_frames", [])
            if isinstance(f, dict)
        ]

        conflict_pkg = None
        raw_pkg = d.get("conflict_handoff")
        if isinstance(raw_pkg, dict):
            try:
                conflict_pkg = ConflictHandoffPackage.from_dict(raw_pkg)
            except Exception as err:
                logger.debug("Failed deserializing conflict handoff package: %s", err)
                conflict_pkg = None

        pair_raw = d.get("conflict_pair", [])
        pair_tuple: tuple[str, ...] = (
            (str(pair_raw[0]), str(pair_raw[1]))
            if isinstance(pair_raw, (list, tuple)) and len(pair_raw) == 2
            else ()
        )

        raw_profile_id = d.get("profile_id")
        if raw_profile_id is not None and not isinstance(raw_profile_id, str):
            raise ValueError("Invalid profile_id in bisector state")

        return cls(
            game_id=str(d.get("game_id", "")),
            profile_id=raw_profile_id or None,
            stage=stage,
            bisection_mode=str(d.get("bisection_mode", "culprit")),
            initial_conflict_check=bool(d.get("initial_conflict_check", True)),
            initial_conflict_check_done=bool(d.get("initial_conflict_check_done", False)),
            core_framework_ids=set(d.get("core_framework_ids", [])),
            always_include_ids=set(d.get("always_include_ids", [])),
            never_include_ids=set(d.get("never_include_ids", [])),
            save_prereq_ids=set(d.get("save_prereq_ids", [])),
            dependency_conflicts=list(d.get("dependency_conflicts", [])),
            initial_active_ids=set(d.get("initial_active_ids", [])),
            currently_deployed_ids=set(d.get("currently_deployed_ids", [])),
            mod_metadata={
                uid: (mod_uid, title, filename)
                for uid, (mod_uid, title, filename) in d.get("mod_metadata", {}).items()
            },
            mod_active_items={
                uid: [(mod_uid, title, filename) for mod_uid, title, filename in items]
                for uid, items in d.get("mod_active_items", {}).items()
            },
            candidates=list(d.get("candidates", [])),
            current_test_group=set(d.get("current_test_group", [])),
            testing_complement=bool(d.get("testing_complement", False)),
            complement_candidates=list(d.get("complement_candidates", [])),
            step_number=int(d.get("step_number", 0)),
            total_estimated_steps=int(d.get("total_estimated_steps", 0)),
            culprit_mod_uid=d.get("culprit_mod_uid"),
            is_step_deployed=bool(d.get("is_step_deployed", False)),
            deployment_failed=bool(d.get("deployment_failed", False)),
            history=list(d.get("history", [])),
            history_frames=history_frames,
            last_reproducing_step=(
                int(d["last_reproducing_step"])
                if d.get("last_reproducing_step") is not None
                else None
            ),
            last_reproducing_group=list(d.get("last_reproducing_group", [])),
            conflict_handoff=conflict_pkg,
            prereq_pool=list(d.get("prereq_pool", [])),
            prereq_confirmed=set(d.get("prereq_confirmed", [])),
            prereq_step_number=int(d.get("prereq_step_number", 0)),
            prereq_granularity=int(d.get("prereq_granularity", 2)),
            prereq_chunk_index=int(d.get("prereq_chunk_index", 0)),
            prereq_testing_confirmation=bool(d.get("prereq_testing_confirmation", False)),
            prereq_tested_bootable=set(d.get("prereq_tested_bootable", [])),
            conflict_granularity=int(d.get("conflict_granularity", 2)),
            conflict_subsets=[
                [str(x) for x in s] for s in d.get("conflict_subsets", []) if isinstance(s, list)
            ],
            conflict_subset_index=int(d.get("conflict_subset_index", 0)),
            conflict_testing_complements=bool(d.get("conflict_testing_complements", False)),
            conflict_minimal_set=[str(m) for m in d.get("conflict_minimal_set", [])],
            conflict_confirm_phase=str(d.get("conflict_confirm_phase", "")),
            conflict_pair=pair_tuple,
            filter_rules=dict(d.get("filter_rules", {})),
        )


__all__ = [
    "BisectionHistoryFrame",
    "BisectorStage",
    "BisectorState",
    "BisectorStepInfo",
]
