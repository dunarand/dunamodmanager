"""
Conflict Bisection Strategy for dunamodmanager troubleshooting.

Implements dependency-aware Delta Debugging (ddmin) to isolate minimal mutually
conflicting mod sets (e.g. pairwise logic/asset clashes) and conducts a 3-phase
isolated confirmation sequence (co-presence crash, mod A control clean, mod B control clean)
to eliminate false positives.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Callable

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    TroubleshootSeverity,
)
from dunamodmanager.core.troubleshooting.state import (
    BisectionHistoryFrame,
    BisectorStage,
    BisectorState,
    BisectorStepInfo,
)

logger = logging.getLogger(__name__)


def partition_candidates(items: list[str], n: int) -> list[list[str]]:
    """Partition items into n non-empty, roughly equal subsets."""
    if not items:
        return []
    n = max(1, min(n, len(items)))
    subsets: list[list[str]] = []
    chunk_size = len(items) // n
    remainder = len(items) % n
    start = 0
    for i in range(n):
        end = start + chunk_size + (1 if i < remainder else 0)
        sub = items[start:end]
        if sub:
            subsets.append(sub)
        start = end
    return subsets


class ConflictBisectionStrategy:
    """Executes dependency-aware Delta Debugging (ddmin) and confirmation testing."""

    def __init__(
        self,
        state: BisectorState,
        manager: Any,
        sort_candidates_fn: Callable[[list[str], str], list[str]],
        compute_closure_fn: Callable[[set[str], str], set[str]],
        apply_deployment_fn: Callable[[str, set[str]], bool],
        title_resolver_fn: Callable[[str], str],
        step_info_builder: Callable[[], BisectorStepInfo],
        verify_crashing_candidate_fn: Callable[[str, str], BisectorStepInfo],
        resolution_hook_fn: Callable[[str, str, str, str], list[ResolutionAction]] | None = None,
    ) -> None:
        self.state = state
        self.manager = manager
        self.sort_candidates_fn = sort_candidates_fn
        self.compute_closure_fn = compute_closure_fn
        self.apply_deployment_fn = apply_deployment_fn
        self.title_resolver_fn = title_resolver_fn
        self.step_info_builder = step_info_builder
        self.verify_crashing_candidate_fn = verify_crashing_candidate_fn
        self.resolution_hook_fn = resolution_hook_fn

    def start(
        self,
        game_id: str,
        initial_candidates: list[str] | None = None,
        auto_deploy: bool = False,
    ) -> BisectorStepInfo:
        """Initialize and begin conflict bisection mode."""
        self.state.game_id = game_id
        self.state.bisection_mode = "conflict"
        self.state.stage = BisectorStage.STAGE_CONFLICT_MINIMIZE

        # Determine suspect candidate pool (consume canonical filtered pool if available)
        if self.state.candidates is not None and len(self.state.candidates) > 0:
            candidates = list(self.state.candidates)
        elif initial_candidates is not None:
            active_ids = self.state.initial_active_ids
            candidates = [c for c in initial_candidates if c in active_ids]
            if not candidates and not active_ids:
                candidates = list(initial_candidates)
            candidates = [
                c
                for c in candidates
                if c not in self.state.core_framework_ids and c not in self.state.never_include_ids
            ]
        elif (
            self.state.candidates is not None
            and len(self.state.candidates) == 0
            and (self.state.filter_rules or self.state.never_include_ids)
        ):
            # Canonical filtering previously resolved to empty pool
            candidates = []
        else:
            candidates = sorted(
                list(
                    self.state.initial_active_ids
                    - self.state.core_framework_ids
                    - self.state.never_include_ids
                )
            )

        self.state.candidates = self.sort_candidates_fn(candidates, game_id)
        self.state.conflict_minimal_set = list(self.state.candidates)
        self.state.conflict_granularity = 2
        self.state.conflict_subset_index = 0
        self.state.conflict_testing_complements = False
        self.state.conflict_confirm_phase = ""
        self.state.conflict_pair = ()
        self.state.step_number = 1

        n_candidates = len(self.state.conflict_minimal_set)
        # Estimated steps: O(log N) to O(N) + 3 confirmation steps
        self.state.total_estimated_steps = max(
            4, int(math.ceil(math.log2(max(2, n_candidates)))) * 2 + 3
        )

        if n_candidates <= 2:
            logger.info("Conflict bisection candidate pool has <= 2 mods (%d)", n_candidates)
            if n_candidates == 1:
                cand = self.state.conflict_minimal_set[0]
                self.state.stage = BisectorStage.STAGE_CONFLICT_CONFIRM
                self.state.conflict_confirm_phase = "isolated_singleton"
                self.state.conflict_pair = (cand,)
                self.state.total_estimated_steps = 1
                return self._prepare_and_deploy_current_step(game_id, auto_deploy=auto_deploy)
            elif n_candidates == 2:
                return self._start_confirmation_phase(
                    game_id, auto_deploy=auto_deploy, increment_step=False
                )
            return self._finish_clean_no_conflict(game_id)

        # Generate initial subsets
        self.state.conflict_subsets = partition_candidates(
            self.state.conflict_minimal_set, self.state.conflict_granularity
        )

        return self._prepare_and_deploy_current_step(game_id, auto_deploy=auto_deploy)

    def _prepare_and_deploy_current_step(
        self, game_id: str, auto_deploy: bool = False
    ) -> BisectorStepInfo:
        """Compute the mod set to test for the current step and deploy if requested."""
        if self.state.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE:
            current_cands = self._get_current_test_candidates()
        elif self.state.stage == BisectorStage.STAGE_CONFLICT_CONFIRM:
            current_cands = self._get_confirm_test_candidates()
        else:
            current_cands = set(self.state.conflict_minimal_set)

        pinned = (
            self.state.core_framework_ids | self.state.always_include_ids
        ) - self.state.never_include_ids
        to_deploy = self.compute_closure_fn(current_cands | pinned, game_id)
        to_deploy -= self.state.never_include_ids

        self.state.current_test_group = to_deploy
        self.state.is_step_deployed = False

        if auto_deploy and game_id:
            try:
                success = self.apply_deployment_fn(game_id, to_deploy)
                self.state.is_step_deployed = bool(success)
            except Exception as e:
                logger.error("Failed deploying conflict step %d: %s", self.state.step_number, e)
                self.state.is_step_deployed = False

        return self.step_info_builder()

    def _get_current_test_candidates(self) -> set[str]:
        """Compute the active candidate IDs for the current ddmin step."""
        subsets = self.state.conflict_subsets
        idx = self.state.conflict_subset_index
        all_cands = self.state.conflict_minimal_set

        if not subsets or idx >= len(subsets):
            return set(all_cands)

        if not self.state.conflict_testing_complements:
            # Testing Subset S_i
            return set(subsets[idx])
        else:
            # Testing Complement: C \ S_i
            sub_set = set(subsets[idx])
            return {c for c in all_cands if c not in sub_set}

    def _get_confirm_test_candidates(self) -> set[str]:
        """Compute candidate IDs for confirmation phase controls."""
        pair = self.state.conflict_pair
        phase = self.state.conflict_confirm_phase

        if not pair:
            return set(self.state.conflict_minimal_set)

        mod_a = pair[0]
        mod_b = pair[1] if len(pair) > 1 else ""
        if phase in ("isolated_a", "isolated_singleton"):
            return {mod_a}
        elif phase == "isolated_b":
            return {mod_b} if mod_b else set()
        return {mod_a, mod_b} if mod_b else {mod_a}

    def record_outcome(
        self, game_id: str, crashed: bool, auto_deploy: bool = False
    ) -> BisectorStepInfo:
        """Record outcome of user test and advance the conflict state machine."""
        if getattr(self.state, "deployment_failed", False):
            raise RuntimeError(
                "Cannot record outcome: step deployment failed or is incomplete. "
                "Resolve deployment errors before submitting an outcome."
            )

        frame = BisectionHistoryFrame(
            step_number=self.state.step_number,
            stage=self.state.stage,
            candidates=list(self.state.candidates),
            current_test_group=set(self.state.current_test_group),
            testing_complement=self.state.testing_complement,
            complement_candidates=list(self.state.complement_candidates),
            last_reproducing_step=self.state.last_reproducing_step,
            last_reproducing_group=list(self.state.last_reproducing_group),
            deployed_mod_uids=set(self.state.currently_deployed_ids),
            conflict_granularity=self.state.conflict_granularity,
            conflict_subsets=[list(s) for s in self.state.conflict_subsets],
            conflict_subset_index=self.state.conflict_subset_index,
            conflict_testing_complements=self.state.conflict_testing_complements,
            conflict_minimal_set=list(self.state.conflict_minimal_set),
            conflict_confirm_phase=self.state.conflict_confirm_phase,
            conflict_pair=self.state.conflict_pair,
            culprit_mod_uid=self.state.culprit_mod_uid,
        )
        self.state.history_frames.append(frame)

        if self.state.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE:
            return self._handle_minimize_outcome(game_id, crashed, auto_deploy)
        elif self.state.stage == BisectorStage.STAGE_CONFLICT_CONFIRM:
            return self._handle_confirm_outcome(game_id, crashed, auto_deploy)

        return self.step_info_builder()

    def _handle_minimize_outcome(
        self, game_id: str, crashed: bool, auto_deploy: bool
    ) -> BisectorStepInfo:
        """Handle outcome during ddmin candidate pool minimization."""
        c = list(self.state.conflict_minimal_set)
        n = self.state.conflict_granularity
        idx = self.state.conflict_subset_index
        subsets = self.state.conflict_subsets
        tested = [mod for mod in c if mod in self.state.current_test_group]
        reduced = crashed and 0 < len(tested) < len(c)

        if not self.state.conflict_testing_complements:
            # We just tested subset S_i
            if reduced:
                logger.info(
                    "Conflict Step %d: Subset S_%d (%d mods) reproduced crash. "
                    "Reducing candidate pool from %d to %d.",
                    self.state.step_number,
                    idx,
                    len(tested),
                    len(c),
                    len(tested),
                )
                self.state.conflict_minimal_set = tested
                self.state.conflict_granularity = 2
                self.state.conflict_subset_index = 0
                self.state.conflict_testing_complements = False

                if len(self.state.conflict_minimal_set) <= 2:
                    return self._start_confirmation_phase(game_id, auto_deploy)

                self.state.conflict_subsets = partition_candidates(
                    self.state.conflict_minimal_set, self.state.conflict_granularity
                )
                self.state.step_number += 1
                return self._prepare_and_deploy_current_step(game_id, auto_deploy)
            else:
                # This subset did not reduce the reproducing set.
                idx += 1
                if idx < len(subsets):
                    self.state.conflict_subset_index = idx
                    self.state.step_number += 1
                    return self._prepare_and_deploy_current_step(game_id, auto_deploy)
                else:
                    # All subsets passed! Switch to testing complements: C \ S_i
                    logger.info(
                        "Conflict Step %d: None of the %d subsets reduced the set. "
                        "Switching to complement testing.",
                        self.state.step_number,
                        len(subsets),
                    )
                    self.state.conflict_testing_complements = True
                    self.state.conflict_subset_index = 0
                    self.state.step_number += 1
                    return self._prepare_and_deploy_current_step(game_id, auto_deploy)
        else:
            # We just tested complement C \ S_i
            if reduced:
                logger.info(
                    "Conflict Step %d: Complement C \\ S_%d (%d mods) reproduced crash. "
                    "Reducing candidate pool from %d to %d.",
                    self.state.step_number,
                    idx,
                    len(tested),
                    len(c),
                    len(tested),
                )
                self.state.conflict_minimal_set = tested
                self.state.conflict_granularity = max(n - 1, 2)
                self.state.conflict_subset_index = 0
                self.state.conflict_testing_complements = False

                if len(self.state.conflict_minimal_set) <= 2:
                    return self._start_confirmation_phase(game_id, auto_deploy)

                self.state.conflict_subsets = partition_candidates(
                    self.state.conflict_minimal_set, self.state.conflict_granularity
                )
                self.state.step_number += 1
                return self._prepare_and_deploy_current_step(game_id, auto_deploy)
            else:
                # This complement did not reduce the reproducing set.
                idx += 1
                if idx < len(subsets):
                    self.state.conflict_subset_index = idx
                    self.state.step_number += 1
                    return self._prepare_and_deploy_current_step(game_id, auto_deploy)
                else:
                    # Refine the partition when the reproducing set cannot be reduced.
                    if n < len(c):
                        new_n = min(2 * n, len(c))
                        logger.info(
                            "Conflict Step %d: Subsets and complements did not reduce the set. "
                            "Increasing granularity from %d to %d.",
                            self.state.step_number,
                            n,
                            new_n,
                        )
                        self.state.conflict_granularity = new_n
                        self.state.conflict_subsets = partition_candidates(c, new_n)
                        self.state.conflict_subset_index = 0
                        self.state.conflict_testing_complements = False
                        self.state.step_number += 1
                        return self._prepare_and_deploy_current_step(game_id, auto_deploy)
                    else:
                        logger.info(
                            "Conflict Step %d: Reached the finest partition (%d candidates). "
                            "Starting pair confirmation.",
                            self.state.step_number,
                            len(c),
                        )
                        return self._start_confirmation_phase(game_id, auto_deploy)

    def _start_confirmation_phase(
        self, game_id: str, auto_deploy: bool, increment_step: bool = True
    ) -> BisectorStepInfo:
        """Transition to the 3-step confirmation proof sequence."""
        c = self.state.conflict_minimal_set
        if len(c) == 1:
            return self.verify_crashing_candidate_fn(game_id, c[0])
        elif len(c) >= 2:
            self.state.conflict_pair = (c[0], c[1])
        else:
            return self._finish_clean_no_conflict(game_id)

        self.state.stage = BisectorStage.STAGE_CONFLICT_CONFIRM
        self.state.conflict_confirm_phase = "co_presence"
        if increment_step:
            self.state.step_number += 1
        else:
            self.state.step_number = 1
        logger.info(
            "Starting confirmation proof for pair (%s, %s): Step C1 Co-presence",
            self.state.conflict_pair[0],
            self.state.conflict_pair[1],
        )
        return self._prepare_and_deploy_current_step(game_id, auto_deploy)

    def _handle_confirm_outcome(
        self, game_id: str, crashed: bool, auto_deploy: bool
    ) -> BisectorStepInfo:
        """Handle outcome during 3-step isolated confirmation proof."""
        phase = self.state.conflict_confirm_phase
        pair = self.state.conflict_pair
        mod_a = pair[0] if len(pair) > 0 else ""
        mod_b = pair[1] if len(pair) > 1 else ""

        if phase == "isolated_singleton":
            if crashed:
                return self.verify_crashing_candidate_fn(game_id, mod_a)
            else:
                logger.info(
                    "Confirmation Singleton (%s) passed clean. No conflict isolated.",
                    mod_a,
                )
                return self._finish_clean_no_conflict(game_id)

        elif phase == "co_presence":
            if not crashed:
                logger.warning(
                    "Confirmation Step C1 passed clean! Mod pair (%s, %s) alone does not crash.",
                    mod_a,
                    mod_b,
                )
                return self._finish_clean_no_conflict(game_id)
            else:
                logger.info(
                    "Confirmation Step C1 crashed as expected. Advancing to Step C2: Mod A control."
                )
                self.state.conflict_confirm_phase = "isolated_a"
                self.state.step_number += 1
                return self._prepare_and_deploy_current_step(game_id, auto_deploy)

        elif phase == "isolated_a":
            if crashed:
                return self.verify_crashing_candidate_fn(game_id, mod_a)
            else:
                logger.info(
                    "Confirmation Step C2: Mod A (%s) passed clean. "
                    "Advancing to Step C3: Mod B control.",
                    mod_a,
                )
                self.state.conflict_confirm_phase = "isolated_b"
                self.state.step_number += 1
                return self._prepare_and_deploy_current_step(game_id, auto_deploy)

        elif phase == "isolated_b":
            if crashed:
                return self.verify_crashing_candidate_fn(game_id, mod_b)
            else:
                rows = self.state.history[-3:]
                if len(rows) == 3 and all(
                    row["stage"] == BisectorStage.STAGE_CONFLICT_CONFIRM for row in rows
                ):
                    combined, only_a, only_b = (set(row["deployed_mods"]) for row in rows)
                    if (
                        rows[0]["crashed"]
                        and not rows[1]["crashed"]
                        and mod_a in only_a - only_b
                        and mod_b in only_b - only_a
                        and combined == only_a | only_b
                    ):
                        return self._finalize_conflict_resolution(game_id)
                return self._finish_clean_no_conflict(game_id)

        return self.step_info_builder()

    def _restore_initial_deployment(self, game_id: str) -> None:
        if game_id and not self.apply_deployment_fn(game_id, self.state.initial_active_ids):
            raise RuntimeError("Could not restore the original mod deployment")

    def _finalize_conflict_resolution(self, game_id: str) -> BisectorStepInfo:
        """Construct terminal resolution step and restore pre-troubleshooting loadout."""
        self._restore_initial_deployment(game_id)
        self.state.stage = BisectorStage.COMPLETE
        pair = self.state.conflict_pair
        mod_a = pair[0] if len(pair) > 0 else ""
        mod_b = pair[1] if len(pair) > 1 else ""
        title_a = self.title_resolver_fn(mod_a) if mod_a else mod_a
        title_b = self.title_resolver_fn(mod_b) if mod_b else mod_b

        actions: list[ResolutionAction] = []
        if callable(self.resolution_hook_fn) and mod_a and mod_b:
            try:
                hook_actions = self.resolution_hook_fn(game_id, mod_a, mod_b, title_a)
                if hook_actions:
                    actions.extend(hook_actions)
            except Exception as e:
                logger.debug("Custom conflict resolution hook failed: %s", e)

        if not actions and mod_a and mod_b:
            actions = [
                ResolutionAction.disable_mod(mod_a, label=f"Disable {title_a} (Keep {title_b})"),
                ResolutionAction.disable_mod(mod_b, label=f"Disable {title_b} (Keep {title_a})"),
                ResolutionAction.restore_snapshot(label="Restore Pre-Troubleshooting Loadout"),
            ]

        return BisectorStepInfo(
            stage=self.state.stage,
            step_number=self.state.step_number,
            total_steps=self.state.total_estimated_steps,
            conflicting_mod_uids=[mod_a, mod_b]
            if mod_a and mod_b
            else list(self.state.conflict_minimal_set),
            conflicting_mod_titles=[title_a, title_b]
            if mod_a and mod_b
            else [self.title_resolver_fn(m) for m in self.state.conflict_minimal_set],
            bisection_mode="conflict",
            is_terminal=True,
            resolution_title="Deep Mod Conflict Isolated & Confirmed",
            resolution_severity=TroubleshootSeverity.WARNING,
            resolution_description=translate(
                "ui.troubleshooting.resolution.bisection_pair_crash", mod_a=title_a, mod_b=title_b
            ),
            resolution_actions=actions,
        )

    def _finish_clean_no_conflict(self, game_id: str) -> BisectorStepInfo:
        """Handle case where no conflict could be isolated or candidates were empty."""
        self._restore_initial_deployment(game_id)
        self.state.stage = BisectorStage.COMPLETE
        self.state.conflict_pair = ()
        self.state.conflict_minimal_set = []

        actions = [
            ResolutionAction.restore_snapshot(label="Restore Pre-Troubleshooting Loadout"),
        ]

        return BisectorStepInfo(
            stage=self.state.stage,
            step_number=self.state.step_number,
            total_steps=self.state.total_estimated_steps,
            bisection_mode="conflict",
            is_terminal=True,
            resolution_title="No Mod Conflict Isolated",
            resolution_severity=TroubleshootSeverity.INFO,
            resolution_description=(
                "Conflict bisection completed without reproducing a mutual conflict."
            ),
            resolution_actions=actions,
        )
