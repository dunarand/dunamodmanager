"""Inverted bisection strategy for isolating minimal save file prerequisites."""

from __future__ import annotations

import logging
from typing import Any, Callable

from dunamodmanager.core.troubleshooting.constants import TAG_SAVE_PREREQ
from dunamodmanager.core.troubleshooting.models import TroubleshootSeverity
from dunamodmanager.core.troubleshooting.state import (
    BisectorStage,
    BisectorState,
    BisectorStepInfo,
)

logger = logging.getLogger(__name__)


def _partition_candidates(items: list[str], n: int) -> list[list[str]]:
    """Partition a list of items into n roughly equal chunks."""
    if not items:
        return []
    n = max(1, min(n, len(items)))
    k, m = divmod(len(items), n)
    chunks: list[list[str]] = []
    start = 0
    for i in range(n):
        end = start + k + (1 if i < m else 0)
        chunks.append(items[start:end])
        start = end
    return [c for c in chunks if c]


class PrerequisiteBisectionStrategy:
    """
    Executes inverted bisection to discover the minimal set of mods required
    for a broken save file to successfully load into gameplay ('Baked Save' triage).
    Uses removal trials from a known bootable set and requires boot confirmation
    before tagging prerequisites.
    """

    def __init__(
        self,
        state: BisectorState,
        manager: Any,
        sort_candidates_fn: Callable[[list[str], str], list[str]],
        compute_closure_fn: Callable[[set[str], str], set[str]],
        apply_deployment_fn: Callable[[str, set[str]], bool],
        refresh_scope_tags_fn: Callable[[str], None],
        step_info_builder: Callable[[], BisectorStepInfo],
        prepare_scope_config_fn: Callable[[str], BisectorStepInfo],
    ) -> None:
        self.state = state
        self.manager = manager
        self._sort_candidates = sort_candidates_fn
        self._compute_closure = compute_closure_fn
        self._apply_deployment = apply_deployment_fn
        self._refresh_scope_tags = refresh_scope_tags_fn
        self._build_step_info = step_info_builder
        self._prepare_scope_config = prepare_scope_config_fn

    def start(self, game_id: str, auto_deploy: bool = False) -> BisectorStepInfo:
        """Begin inverted prerequisite bisection using removal trials."""
        self.state.stage = BisectorStage.STAGE_0_PREREQ_BISECT
        self.state.prereq_pool = sorted(list(self.state.initial_active_ids))
        self.state.prereq_confirmed = set(
            self.state.core_framework_ids | self.state.always_include_ids
        )
        self.state.prereq_step_number = 1
        self.state.prereq_granularity = 2
        self.state.prereq_chunk_index = 0
        self.state.prereq_testing_confirmation = False
        self.state.prereq_tested_bootable = set()

        return self._prepare_and_deploy_next_removal(game_id, auto_deploy=auto_deploy)

    def _get_removable_pool(self, game_id: str) -> list[str]:
        """Return non-pinned candidates eligible for removal testing, topologically sorted."""
        pinned = self.state.core_framework_ids | self.state.always_include_ids
        removable = [m for m in self.state.prereq_pool if m not in pinned]
        return self._sort_candidates(removable, game_id)

    def _prepare_and_deploy_next_removal(
        self, game_id: str, auto_deploy: bool = False
    ) -> BisectorStepInfo:
        """Prepare and deploy the next candidate group under removal trial."""
        removable = self._get_removable_pool(game_id)
        if not removable:
            return self._finalize_or_confirm(game_id, auto_deploy=auto_deploy)

        chunks = _partition_candidates(removable, self.state.prereq_granularity)
        if not chunks or self.state.prereq_chunk_index >= len(chunks):
            return self._finalize_or_confirm(game_id, auto_deploy=auto_deploy)

        # To test removing chunk i, we keep all candidates EXCEPT chunk i.
        # When granularity == 2:
        # index 0 removes chunks[1] (testing chunks[0], i.e. first half)
        # index 1 removes chunks[0] (testing chunks[1], i.e. second half)
        idx = self.state.prereq_chunk_index
        if len(chunks) == 2:
            to_remove = set(chunks[1 if idx == 0 else 0])
        else:
            to_remove = set(chunks[idx])

        pinned = set(self.state.core_framework_ids | self.state.always_include_ids)
        candidate_pool = (set(self.state.prereq_pool) - to_remove) | pinned
        closure = self._compute_closure(candidate_pool, game_id)
        self.state.current_test_group = closure - self.state.never_include_ids
        self.state.is_step_deployed = False

        if auto_deploy:
            success = self._apply_deployment(game_id, self.state.current_test_group)
            self.state.is_step_deployed = bool(success)

        return self._build_step_info()

    def record_outcome(
        self, game_id: str, boots: bool, auto_deploy: bool = False
    ) -> BisectorStepInfo:
        """Record outcome of save boot test and advance prerequisite bisection."""
        if getattr(self.state, "deployment_failed", False):
            raise RuntimeError(
                "Cannot record outcome: step deployment failed or is incomplete. "
                "Resolve deployment errors before submitting an outcome."
            )

        if self.state.prereq_testing_confirmation:
            return self._handle_confirmation_outcome(game_id, boots=boots)

        removable = self._get_removable_pool(game_id)
        chunks = _partition_candidates(removable, self.state.prereq_granularity)
        idx = self.state.prereq_chunk_index

        if boots:
            # Successfully booted without the removed chunk!
            logger.info(
                "Save booted cleanly with %d mods; eliminating unneeded removed mods",
                len(self.state.current_test_group),
            )
            pinned = self.state.core_framework_ids | self.state.always_include_ids
            new_pool = set(self.state.current_test_group) | pinned
            self.state.prereq_pool = sorted(list(new_pool))
            self.state.prereq_tested_bootable = set(self.state.prereq_pool)

            new_removable = self._get_removable_pool(game_id)
            if not new_removable:
                return self._finalize_or_confirm(game_id, auto_deploy=auto_deploy)

            # Reset granularity and chunk index for the shrunken pool
            self.state.prereq_granularity = min(2, len(new_removable))
            self.state.prereq_chunk_index = 0
            self.state.prereq_step_number += 1
            return self._prepare_and_deploy_next_removal(game_id, auto_deploy=auto_deploy)

        # Save failed to boot without the chunk -> at least one mod in chunk is required
        logger.info(
            "Save failed to boot without chunk %d; chunk contains prerequisite mod(s)",
            idx,
        )
        self.state.prereq_chunk_index += 1
        if self.state.prereq_chunk_index < len(chunks):
            # Try removing the next chunk at current granularity
            self.state.prereq_step_number += 1
            return self._prepare_and_deploy_next_removal(game_id, auto_deploy=auto_deploy)

        # All chunks at this granularity failed when removed
        if self.state.prereq_granularity < len(removable):
            # Increase granularity to split chunks into smaller subsets
            self.state.prereq_granularity = min(len(removable), self.state.prereq_granularity * 2)
            self.state.prereq_chunk_index = 0
            self.state.prereq_step_number += 1
            return self._prepare_and_deploy_next_removal(game_id, auto_deploy=auto_deploy)

        # All individual candidate removals failed: no more mods can be removed!
        return self._finalize_or_confirm(game_id, auto_deploy=auto_deploy)

    def _finalize_or_confirm(self, game_id: str, auto_deploy: bool = False) -> BisectorStepInfo:
        """
        Confirm bootability of the final minimal set before tagging,
        or persist tags if confirmed.
        """
        pinned = set(self.state.core_framework_ids | self.state.always_include_ids)
        target_set = set(self.state.prereq_pool) | pinned

        # If this exact set was already tested and booted in this session, persist tags immediately
        if self.state.prereq_tested_bootable and target_set.issubset(
            self.state.prereq_tested_bootable
        ):
            return self._persist_tags_and_transition(game_id, auto_deploy=auto_deploy)

        # Otherwise deploy target set for explicit confirmation boot
        logger.info(
            "Requesting final confirmation boot for proposed prerequisite set (%d mods)",
            len(target_set),
        )
        self.state.prereq_testing_confirmation = True
        self.state.prereq_step_number += 1
        closure = self._compute_closure(target_set, game_id)
        self.state.current_test_group = closure - self.state.never_include_ids
        self.state.is_step_deployed = False

        if auto_deploy:
            success = self._apply_deployment(game_id, self.state.current_test_group)
            self.state.is_step_deployed = bool(success)

        return self._build_step_info()

    def _handle_confirmation_outcome(
        self, game_id: str, boots: bool, auto_deploy: bool = False
    ) -> BisectorStepInfo:
        """Handle outcome of final prerequisite confirmation boot test."""
        self.state.prereq_testing_confirmation = False
        if boots:
            logger.info("Confirmation boot succeeded: persisting save prerequisite tags")
            return self._persist_tags_and_transition(game_id, auto_deploy=auto_deploy)

        # Even with all minimal required mods, save failed to boot
        logger.warning(
            "Save failed to boot during prerequisite confirmation: save file may be corrupted"
        )
        self.state.stage = BisectorStage.COMPLETE
        return BisectorStepInfo(
            stage=self.state.stage,
            step_number=self.state.prereq_step_number,
            total_steps=self.state.total_estimated_steps,
            is_terminal=True,
            resolution_title="Save File Incompatible or Corrupted",
            resolution_severity=TroubleshootSeverity.ERROR,
            resolution_description=(
                "The save file failed to load even with all required prerequisite mods enabled. "
                "The save file may have internal corruption, missing DLC dependencies, or "
                "unsupported script data that cannot be recovered."
            ),
            resolution_actions=[],
        )

    def _persist_tags_and_transition(
        self, game_id: str, auto_deploy: bool = False
    ) -> BisectorStepInfo:
        """Stamp discovered prerequisites in database and proceed to Stage 1 or Scope Config."""
        discovered_prereqs = set(self.state.prereq_pool) - self.state.core_framework_ids
        logger.info(
            "Prerequisite bisection confirmed and isolated %d save prerequisite mods: %s",
            len(discovered_prereqs),
            discovered_prereqs,
        )

        if discovered_prereqs and self.manager and hasattr(self.manager, "add_mod_tags_batch"):
            try:
                self.manager.add_mod_tags_batch(game_id, list(discovered_prereqs), TAG_SAVE_PREREQ)
            except Exception as e:
                logger.error("Failed tagging save prerequisites: %s", e)

        self.state.save_prereq_ids.update(discovered_prereqs)
        self.state.always_include_ids.update(discovered_prereqs)
        self._refresh_scope_tags(game_id)

        if self.state.core_framework_ids:
            self.state.stage = BisectorStage.STAGE_1_FRAMEWORK
            self.state.step_number += 1
            self.state.current_test_group = set(
                self.state.core_framework_ids | self.state.always_include_ids
            )
            self.state.is_step_deployed = False

            if auto_deploy:
                success = self._apply_deployment(game_id, self.state.current_test_group)
                self.state.is_step_deployed = bool(success)

            return self._build_step_info()

        return self._prepare_scope_config(game_id)
