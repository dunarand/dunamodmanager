"""Automated bisection engine navigator for headless test execution.

Simulates user evaluation decisions across bisection stages to test:
1. 'no_issues': False negative where candidate mods boot cleanly;
   concludes with environment / clean install check.
2. 'culprit': Isolates a specific problematic mod causing engine crashes.
3. 'conflict': Deep conflict across candidate peers where each subset
   boots cleanly alone, but combined they conflict.
4. 'vanilla_damaged': Stage 0 crash triage where vanilla game is damaged external to mods.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from dunamodmanager.core.troubleshooting.bisector import BisectorEngine
from dunamodmanager.core.troubleshooting.state import BisectorStage, BisectorStepInfo

logger = logging.getLogger("bisect_navigator")


class BisectNavigator:
    """Headless driver for traversing the DMM bisection state machine."""

    def __init__(
        self,
        engine: BisectorEngine,
        game_id: str | None = None,
        log_callback: Callable[[str], None] | None = None,
        db: Any | None = None,
    ) -> None:
        self.engine = engine
        if not game_id:
            try:
                from dunamodmanager.core.config import config

                game_id = config.get_active_game_id() or ""
            except Exception as e:
                logger.debug("Failed resolving active game id from config: %s", e)
                game_id = ""
        self.game_id = game_id or ""
        self.log_callback = log_callback or (lambda msg: None)
        self.db = db or getattr(getattr(self.engine, "manager", None), "db", None)

    def _log(self, msg: str) -> None:
        logger.info(msg)
        self.log_callback(msg)

    def run_scenario(
        self,
        case: str,
        culprit_id: str | None = None,
        conflict_ids: set[str] | None = None,
        candidate_ids: list[str] | None = None,
        filter_rules: dict[str, Any] | None = None,
        depends_on: list[str] | None = None,
        path_patterns: list[str] | None = None,
        dependent_uid: str | None = None,
        dep_req_uid: str | None = None,
    ) -> BisectorStepInfo:
        """Execute automated bisection run according to requested scenario case.

        Supported cases:
        - 'culprit': Bisection identifies and isolates culprit_id.
        - 'conflict': Bisection detects multi-mod conflict across conflict_ids.
        - 'no_issues': Candidates pass all checks; reports no issues detected.
        - 'vanilla_damaged': Vanilla baseline fails New Game triage check.
        - 'save_prereq': Save-game dependent crash triage.
        - 'framework_crash': Core framework crash.
        - 'dependency_propagation': Verifies transitive dependencies pulled into closure.
        - 'filtered_path': Verifies declarative path_patterns candidate scoping.
        - 'filtered_dep': Verifies declarative depends_on candidate scoping.
        """
        db = self.db or getattr(getattr(self.engine, "manager", None), "db", None)
        if db is not None:
            culprit_id = culprit_id or scenario_mod_uid(db, self.game_id, "900303")
            conflict_ids = conflict_ids or {
                scenario_mod_uid(db, self.game_id, raw) for raw in ("900306", "900307")
            }
            dependent_uid = dependent_uid or scenario_mod_uid(db, self.game_id, "900308")
            dep_req_uid = dep_req_uid or scenario_mod_uid(db, self.game_id, "900301")
            path_pruned_uids = {
                scenario_mod_uid(db, self.game_id, raw) for raw in ("900304", "900305", "900310")
            }
            dep_pruned_uids = {
                scenario_mod_uid(db, self.game_id, raw) for raw in ("900304", "900305")
            }
        else:
            culprit_id = culprit_id or "900303"
            conflict_ids = conflict_ids or {"900306", "900307"}
            dependent_uid = dependent_uid or "900308"
            dep_req_uid = dep_req_uid or "900301"
            path_pruned_uids = {"900304", "900305", "900310"}
            dep_pruned_uids = {"900304", "900305"}

        self._log(
            f"Starting automated bisection navigation for case: '{case}' (game: {self.game_id})"
        )

        # Apply default filter rules for convenience in filtered scenario cases
        if (
            case == "filtered_path"
            and not path_patterns
            and not (filter_rules and "path_patterns" in filter_rules)
        ):
            path_patterns = ["r6/scripts/*"]
        if (
            case == "filtered_dep"
            and not depends_on
            and not (filter_rules and "depends_on" in filter_rules)
        ):
            depends_on = [dep_req_uid]

        # Start bisection (Stage 0: Vanilla)
        step = self.engine.start_bisection(
            self.game_id,
            candidate_ids=candidate_ids,
            filter_rules=filter_rules,
            depends_on=depends_on,
            path_patterns=path_patterns,
        )
        self._log(f"Step {step.step_number} [{step.stage.value}]: {step.prompt_title}")

        if case == "vanilla_damaged":
            # Stage 0: Vanilla crashes
            self._log("Simulating: Vanilla baseline crashed.")
            step = self.engine.record_outcome(self.game_id, crashed=True)
            self._log(f"Step {step.step_number} [{step.stage.value}]: {step.prompt_title}")
            assert step.stage == BisectorStage.STAGE_0_TRIAGE

            # Stage 0 Triage: Option (b) New Game also crashes
            self._log("Simulating: Stage 0 Triage Option (b) New Game also crashed.")
            step = self.engine.handle_stage_0_triage_new_game_outcome(
                self.game_id, new_game_crashed=True
            )
            self._log(
                f"Terminal Resolution: {step.resolution_title} -> {step.resolution_description}"
            )
            return step

        if case == "save_prereq":
            # Stage 0: Vanilla baseline crashed on existing save
            self._log("Simulating: Vanilla baseline crashed on existing save.")
            step = self.engine.record_outcome(self.game_id, crashed=True)
            self._log(f"Step {step.step_number} [{step.stage.value}]: {step.prompt_title}")
            assert step.stage == BisectorStage.STAGE_0_TRIAGE

            # Stage 0 Triage: Option (b) New Game boots cleanly -> Save-game dependent triage
            self._log("Simulating: Option (b) New Game booted cleanly.")
            step = self.engine.handle_stage_0_triage_new_game_outcome(
                self.game_id, new_game_crashed=False
            )
            self._log(
                f"Triage Outcome: {step.prompt_title} "
                f"(save_dependent_confirmed={step.triage_data.get('save_dependent_confirmed')})"
            )
            return step

        # Stage 0: Vanilla passes
        self._log("Simulating: Vanilla baseline boots cleanly.")
        step = self.engine.record_outcome(self.game_id, crashed=False)

        # Stage 1: Frameworks check (if core frameworks present)
        if step.stage == BisectorStage.STAGE_1_FRAMEWORK:
            self._log(
                f"Step {step.step_number} [{step.stage.value}]: Frameworks {step.deployed_mod_uids}"
            )
            if case == "framework_crash":
                self._log("Simulating: Core frameworks crashed!")
                step = self.engine.record_outcome(self.game_id, crashed=True)
                self._log(
                    f"Terminal Resolution: {step.resolution_title} -> {step.resolution_description}"
                )
                return step

            self._log("Simulating: Core frameworks boot cleanly.")
            step = self.engine.record_outcome(self.game_id, crashed=False)

        # Stage 2: Candidate bisection loop
        max_safety_iterations = 30
        iterations = 0

        # Evaluation flags to ensure candidate deployments were actually verified
        evaluated_dependency_propagation = False
        evaluated_filtered_path = False
        evaluated_filtered_dep = False

        while not step.is_terminal and iterations < max_safety_iterations:
            iterations += 1
            stage_val = step.stage.value
            deployed = step.deployed_mod_uids

            if step.stage == BisectorStage.STAGE_ISOLATED_VERIFY:
                self._log(
                    f"Step {step.step_number} [{stage_val}]: "
                    f"Isolated verification of {step.culprit_mod_uid}"
                )
                # If culprit scenario and verifying the culprit -> crashes
                if case == "dependency_propagation" and (
                    step.culprit_mod_uid == dependent_uid or dependent_uid in deployed
                ):
                    evaluated_dependency_propagation = True
                    assert dep_req_uid in deployed, (
                        f"Required dependency B01 ({dep_req_uid}) was not pulled into closure in "
                        "isolated verify!"
                    )
                    self._log(
                        f"Verified: Transitive dependency {dep_req_uid} is correctly deployed "
                        f"alongside {dependent_uid} in isolated verify!"
                    )

                if case == "filtered_path":
                    pruned = path_pruned_uids.intersection(deployed)
                    assert not pruned, (
                        f"Non-script candidates {pruned} were not pruned by path_patterns filter "
                        f"in isolated verify! Deployed: {deployed}"
                    )
                    if deployed:
                        evaluated_filtered_path = True
                elif case == "filtered_dep":
                    pruned = dep_pruned_uids.intersection(deployed)
                    assert not pruned, (
                        f"Non-dependent candidates {pruned} were not pruned by depends_on filter "
                        f"in isolated verify! Deployed: {deployed}"
                    )
                    if deployed:
                        evaluated_filtered_dep = True

                if case in ("culprit", "filtered_path") and culprit_id in deployed:
                    self._log(f"Simulating: Isolated candidate {step.culprit_mod_uid} crashed!")
                    step = self.engine.record_outcome(self.game_id, crashed=True)
                elif case == "conflict" and conflict_ids.issubset(deployed):
                    step = self.engine.record_outcome(self.game_id, crashed=True)
                else:
                    self._log(
                        f"Simulating: Isolated candidate {step.culprit_mod_uid} boots cleanly."
                    )
                    step = self.engine.record_outcome(self.game_id, crashed=False)
                continue

            if step.stage in (
                BisectorStage.STAGE_2_BISECTION,
                BisectorStage.STAGE_COMBINED_VERIFY,
                BisectorStage.STAGE_ISOLATED_CONTROL,
            ):
                self._log(
                    f"Step {step.step_number} [{stage_val}]: "
                    f"Testing group ({len(deployed)} mods): {sorted(list(deployed))}"
                )

                if case == "dependency_propagation" and dependent_uid in deployed:
                    evaluated_dependency_propagation = True
                    assert dep_req_uid in deployed, (
                        f"Required dependency B01 ({dep_req_uid}) was not pulled into closure!"
                    )
                    self._log(
                        f"Verified: Transitive dependency {dep_req_uid} is correctly deployed "
                        f"alongside {dependent_uid}!"
                    )

                if case == "filtered_path":
                    # Non-script candidates must never be deployed
                    pruned = path_pruned_uids.intersection(deployed)
                    assert not pruned, (
                        f"Non-script candidates {pruned} were not pruned by path_patterns filter! "
                        f"Deployed: {deployed}"
                    )
                    if deployed:
                        evaluated_filtered_path = True
                elif case == "filtered_dep":
                    # Non-dependent candidates must never be deployed
                    pruned = dep_pruned_uids.intersection(deployed)
                    assert not pruned, (
                        f"Non-dependent candidates {pruned} were not pruned by depends_on filter! "
                        f"Deployed: {deployed}"
                    )
                    if deployed:
                        evaluated_filtered_dep = True

                crashed = False
                if case in ("culprit", "filtered_path"):
                    # Crashes if culprit is in current test group
                    crashed = culprit_id in deployed
                elif case == "conflict":
                    # Crashes ONLY if ALL conflicting mods are present simultaneously
                    crashed = conflict_ids.issubset(deployed)
                elif case in ("no_issues", "dependency_propagation", "filtered_dep"):
                    # Never crashes
                    crashed = False

                self._log(f"Simulating outcome: {'CRASHED' if crashed else 'CLEAN (Works)'}")
                step = self.engine.record_outcome(self.game_id, crashed=crashed)

        if case == "dependency_propagation":
            assert evaluated_dependency_propagation, (
                f"Candidate {dependent_uid} was never deployed or evaluated for transitive closure!"
            )
        elif case == "filtered_path":
            assert evaluated_filtered_path, (
                "No candidate bisection groups or isolated verifications were evaluated under "
                "path_patterns filter!"
            )
        elif case == "filtered_dep":
            assert evaluated_filtered_dep, (
                "No candidate bisection groups or isolated verifications were evaluated under "
                "depends_on filter!"
            )

        self._log(f"Bisection Complete! Terminal: {step.is_terminal}")
        self._log(f"  Title:    {step.resolution_title}")
        self._log(f"  Culprit:  {step.culprit_mod_uid or 'None'}")
        self._log(f"  Summary:  {step.resolution_description}")
        return step

    def run_conflict_bisection(
        self,
        conflict_ids: set[str],
        candidate_ids: list[str] | None = None,
        max_safety_iterations: int = 35,
    ) -> BisectorStepInfo:
        """Execute automated conflict resolution bisection (mode='conflict') to isolate

        and prove a mutually conflicting mod pair using Delta Debugging and C1-C3 confirmation.
        """
        self._log(
            f"Starting automated conflict bisection navigation (game: {self.game_id}, "
            f"expected conflict pair: {sorted(list(conflict_ids))})"
        )

        step = self.engine.start_bisection(self.game_id, candidate_ids=candidate_ids)
        self._log(f"Step {step.step_number} [{step.stage.value}]: {step.prompt_title}")

        iterations = 0
        while not step.is_terminal and iterations < max_safety_iterations:
            iterations += 1
            deployed = step.deployed_mod_uids
            stage_val = step.stage.value

            self._log(
                f"Step {step.step_number} [{stage_val}]: "
                f"Testing group ({len(deployed)} mods): {sorted(list(deployed))}"
            )

            # Crash reproduces ONLY when ALL conflicting mods are co-present
            crashed = conflict_ids.issubset(deployed)
            self._log(f"Simulating outcome: {'CRASHED' if crashed else 'CLEAN (Works)'}")
            step = self.engine.record_outcome(self.game_id, crashed=crashed)

        self._log(f"Conflict Resolution Complete! Terminal: {step.is_terminal}")
        self._log(f"  Title:     {step.resolution_title}")
        self._log(f"  Conflicts: {step.conflicting_mod_uids}")
        self._log(f"  Actions:   {[a.label for a in step.resolution_actions]}")
        return step
