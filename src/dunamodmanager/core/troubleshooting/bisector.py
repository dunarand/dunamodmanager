"""
Automated binary search and bisection engine for isolating culprit mods
and investigating multi-mod conflicts.
"""

from __future__ import annotations

import fnmatch
import heapq
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import (
    ModStatus,
    ModTier,
    get_mod_active_file_name,
    is_mod_dict_enabled,
)
from dunamodmanager.core.troubleshooting.conflict import (
    build_conflict_handoff_package,
)
from dunamodmanager.core.troubleshooting.conflict_strategy import (
    ConflictBisectionStrategy,
)
from dunamodmanager.core.troubleshooting.constants import (
    TAG_ALWAYS_INCLUDE,
    TAG_NEVER_INCLUDE,
    TAG_SAVE_PREREQ,
)
from dunamodmanager.core.troubleshooting.deployer import BisectorDeployer
from dunamodmanager.core.troubleshooting.formatters import (
    get_step_prompt_message,
    get_step_prompt_title,
)
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
    TroubleshootSeverity,
)
from dunamodmanager.core.troubleshooting.prereq_bisection import (
    PrerequisiteBisectionStrategy,
)
from dunamodmanager.core.troubleshooting.state import (
    BisectionHistoryFrame,
    BisectorStage,
    BisectorState,
    BisectorStepInfo,
)

if TYPE_CHECKING:
    from dunamodmanager.core.services.dependency.facade import DependencyService

logger = logging.getLogger(__name__)

__all__ = [
    "BisectionHistoryFrame",
    "BisectorEngine",
    "BisectorStage",
    "BisectorStepInfo",
]


class BisectorEngine:
    """
    Automated binary search engine for isolating culprit mods.
    Maintains dependency awareness, core framework pinning,
    multi-mod conflict isolation, and step undo history.
    """

    def __init__(
        self,
        manager: Any,
        dependency_service: DependencyService | None = None,
        auto_deploy: bool = False,
        mode: str = "culprit",
        initial_conflict_check: bool = True,
        resolution_hook_fn: Callable[[str, str, str, str], list[ResolutionAction]] | None = None,
        filter_rules: dict[str, Any] | None = None,
        depends_on: list[str] | None = None,
        path_patterns: list[str] | None = None,
        exclude_tiers: list[str] | None = None,
        state: BisectorState | None = None,
    ) -> None:
        self.manager = manager
        if dependency_service is not None:
            self.dependency_service: DependencyService | None = dependency_service
        elif manager and hasattr(manager, "dependency_service") and manager.dependency_service:
            self.dependency_service = manager.dependency_service
        else:
            self.dependency_service = None

        self.auto_deploy: bool = auto_deploy
        self.staging_index: Any | None = None
        self.resolution_hook_fn = resolution_hook_fn
        self.exclude_tiers: list[str] | None = (
            list(exclude_tiers) if exclude_tiers is not None else None
        )
        self._local_mods_deps_cache: dict[str, list[str]] = {}
        self._steam_app_id_cache: dict[tuple[str, str | None, str | None], str | None] = {}
        self._title_lookup_cache: dict[str, str | None] = {}

        # Encapsulated bisection search state
        if state is not None:
            self.state = state
        else:
            initial_filters = dict(filter_rules) if filter_rules else {}
            if depends_on:
                initial_filters["depends_on"] = list(depends_on)
            if path_patterns:
                initial_filters["path_patterns"] = list(path_patterns)

            self.state = BisectorState(
                bisection_mode=mode,
                initial_conflict_check=initial_conflict_check,
                filter_rules=initial_filters,
            )

        # Staging deployment delegate
        self.deployer: BisectorDeployer = BisectorDeployer(
            manager=manager,
            title_resolver=self._get_mod_title,
        )

        # Inverted save prerequisite bisection delegate
        self._prereq_strategy: PrerequisiteBisectionStrategy = PrerequisiteBisectionStrategy(
            state=self.state,
            manager=manager,
            sort_candidates_fn=self._sort_candidates_by_dependencies,
            compute_closure_fn=self.compute_transitive_closure,
            apply_deployment_fn=lambda gid, mods: self.apply_deployment(gid, mods),
            refresh_scope_tags_fn=self.refresh_scope_tags,
            step_info_builder=self.get_current_step_info,
            prepare_scope_config_fn=self._prepare_scope_config_step,
        )

        # Conflict bisection strategy delegate
        self._conflict_strategy: ConflictBisectionStrategy = ConflictBisectionStrategy(
            state=self.state,
            manager=manager,
            sort_candidates_fn=self._sort_candidates_by_dependencies,
            compute_closure_fn=self.compute_transitive_closure,
            apply_deployment_fn=lambda gid, mods: self.apply_deployment(gid, mods),
            title_resolver_fn=self._get_mod_title,
            step_info_builder=self.get_current_step_info,
            verify_crashing_candidate_fn=self._verify_conflict_candidate,
            resolution_hook_fn=resolution_hook_fn,
        )

    def _rebind_delegates(self) -> None:
        """Rebind delegates to the current state and runtime hooks."""
        if hasattr(self, "_prereq_strategy") and self._prereq_strategy is not None:
            self._prereq_strategy.state = self.state
        if hasattr(self, "_conflict_strategy") and self._conflict_strategy is not None:
            self._conflict_strategy.state = self.state
            if hasattr(self, "resolution_hook_fn"):
                self._conflict_strategy.resolution_hook_fn = self.resolution_hook_fn

    def set_resolution_hook_fn(
        self, hook_fn: Callable[[str, str, str, str], list[ResolutionAction]] | None
    ) -> None:
        """Update runtime resolution hook function for conflict bisection."""
        self.resolution_hook_fn = hook_fn
        if hasattr(self, "_conflict_strategy") and self._conflict_strategy is not None:
            self._conflict_strategy.resolution_hook_fn = hook_fn

    def __getattr__(self, name: str) -> Any:
        """Transparently delegate state attribute access to self.state."""
        if "state" in self.__dict__:
            state = self.__dict__["state"]
            if hasattr(state, name):
                return getattr(state, name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def __setattr__(self, name: str, value: Any) -> None:
        """Transparently delegate state attribute mutation to self.state."""
        if name == "state":
            super().__setattr__("state", value)
            self._rebind_delegates()
            return
        if "state" in self.__dict__:
            state = self.__dict__["state"]
            if hasattr(state, name):
                setattr(state, name, value)
                return
        super().__setattr__(name, value)

    def set_initial_conflict_check(self, enabled: bool) -> None:
        """Configure whether the initial test batch performs complement conflict testing."""
        self.state.initial_conflict_check = enabled

    # ── Presentation Formatting (Delegated to formatters) ───────────────────

    def _get_step_prompt_title(self, *, allow_disk_probe: bool = True) -> str:
        """Return human-readable title for the current bisection stage/step."""
        culprit_title = self._get_mod_title(
            self.culprit_mod_uid or "", allow_disk_probe=allow_disk_probe
        )
        testing_comp = (
            self.conflict_testing_complements
            if self.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE
            else self.testing_complement
        )
        return get_step_prompt_title(
            stage=self.stage,
            step_number=self.step_number,
            testing_complement=testing_comp,
            culprit_title=culprit_title,
        )

    def _get_step_prompt_message(
        self, deployed: bool = False, *, allow_disk_probe: bool = True
    ) -> str:
        """Return instructions tailored to whether mods are currently applied to disk."""
        culprit_title = self._get_mod_title(
            self.culprit_mod_uid or "", allow_disk_probe=allow_disk_probe
        )
        pinned_count = len(self.always_include_ids | self.core_framework_ids)
        cands = (
            set(self.conflict_minimal_set)
            if self.bisection_mode == "conflict" and self.conflict_minimal_set
            else set(self.candidates)
        )
        tested_cand = len(self.current_test_group.intersection(cands))
        testing_comp = (
            self.conflict_testing_complements
            if self.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE
            else self.testing_complement
        )
        return get_step_prompt_message(
            stage=self.stage,
            deployed=deployed,
            tested_count=len(self.current_test_group),
            total_active_count=len(self.initial_active_ids),
            core_framework_count=len(self.core_framework_ids - self.never_include_ids),
            candidate_count=len(cands),
            tested_candidate_count=tested_cand,
            pinned_count=pinned_count,
            excluded_count=len(self.never_include_ids),
            testing_complement=testing_comp,
            culprit_title=culprit_title,
        )

    def _reconcile_step_deployment(
        self,
        game_id: str | None = None,
        *,
        allow_disk_probe: bool = True,
        check_step_target: bool = True,
    ) -> tuple[bool, str | None, list[str], set[str] | None]:
        """Reconcile active profile, enabled files, and deployed files against the step target."""
        gid = game_id or self.game_id
        if not allow_disk_probe or not self.manager or not gid:
            return (
                bool(
                    self.is_step_deployed and not self.deployment_failed and not self.drift_detected
                ),
                self.drift_reason,
                list(self.unexpected_mod_uids),
                None,
            )

        from dunamodmanager.core.troubleshooting.session import (
            _has_profile_store,
            collect_live_mod_state,
            get_active_profile_id,
            verify_expected_deployed_files,
        )

        if self.profile_id:
            current_profile = get_active_profile_id(self.manager, gid)
            if current_profile != self.profile_id and (
                current_profile is not None or _has_profile_store(self.manager)
            ):
                return False, "profile_mismatch", [], None

        if not hasattr(self.manager, "get_local_mods"):
            return True, None, [], None

        try:
            enabled_map, unresolved = collect_live_mod_state(gid, self.manager, self.staging_index)
        except Exception as err:
            logger.debug("Could not verify live mod state for %s: %s", gid, err)
            return False, "state_unreadable", [], None

        live_uids = set(enabled_map.keys()) | unresolved
        if not check_step_target:
            return True, None, [], live_uids

        target_uids = set(self.current_test_group)
        unexpected = sorted(live_uids - target_uids)
        if unexpected:
            return False, "unexpected_enabled_mod", unexpected, live_uids

        missing = sorted(target_uids - live_uids)
        if missing:
            return False, "missing_step_mod", missing, live_uids

        expected_files_to_verify: list[tuple[str, str, str]] = []
        for uid in sorted(target_uids):
            active_files = enabled_map.get(uid, {})
            expected_items = list(self.mod_active_items.get(uid) or ())
            if not expected_items and uid in self.mod_metadata:
                expected_items = [self.mod_metadata[uid]]
            expected_names = {
                str(item[2])
                for item in expected_items
                if isinstance(item, (tuple, list)) and len(item) >= 3 and item[2]
            }
            if expected_names and active_files and set(active_files.keys()) != expected_names:
                return False, "file_variant_mismatch", [uid], live_uids
            for item in expected_items:
                if isinstance(item, (tuple, list)) and len(item) >= 3 and item[2]:
                    expected_files_to_verify.append((str(item[0]), str(item[1]), str(item[2])))

        if expected_files_to_verify:
            repairable, discrepancies = verify_expected_deployed_files(
                gid, self.manager, expected_files_to_verify, self.staging_index
            )
            bad_uids = sorted(
                {uid for uid, _, _, _ in repairable} | {uid for uid, _ in discrepancies}
            )
            if bad_uids:
                return False, "deployment_file_mismatch", bad_uids, live_uids

        return True, None, [], live_uids

    def deploy_current_step(self, game_id: str | None = None) -> BisectorStepInfo:
        """Deploy the current step's mod configuration to the game directory."""
        gid = game_id or self.game_id
        if gid:
            ok, reason, bad_uids, live_uids = self._reconcile_step_deployment(
                gid, allow_disk_probe=True, check_step_target=False
            )
            if not ok:
                self.is_step_deployed = False
                self.deployment_failed = True
                self.drift_detected = True
                self.drift_reason = reason
                self.unexpected_mod_uids = list(bad_uids)
                return BisectorStepInfo(
                    stage=self.stage,
                    step_number=self.step_number,
                    total_steps=self.total_estimated_steps,
                    deployed_mod_uids=set(self.current_test_group),
                    deployed_mod_names=self._get_mod_titles(self.current_test_group),
                    deployed_mod_entries=self._get_mod_entries(self.current_test_group),
                    candidate_pool_size=len(self.candidates),
                    prompt_title=self._get_step_prompt_title(),
                    prompt_message=self._get_step_prompt_message(deployed=False),
                    is_deployed=False,
                    to_enable_count=len(self.current_test_group),
                    to_disable_count=0,
                    can_go_back=self.can_step_back(),
                    save_prereq_ids=sorted(list(self.save_prereq_ids)),
                    steam_app_id=self._detect_steam_app_id(gid),
                    deployment_drifted=True,
                    drift_reason=reason,
                    unexpected_mod_uids=list(bad_uids),
                )

            if live_uids is not None:
                allowed_before_deploy = (
                    (self.currently_deployed_ids | self.current_test_group)
                    if (self.is_step_deployed or self.drift_detected)
                    else (
                        self.initial_active_ids
                        | self.currently_deployed_ids
                        | self.current_test_group
                    )
                )
                unexpected_external = sorted(live_uids - allowed_before_deploy)
                if unexpected_external:
                    self.is_step_deployed = False
                    self.deployment_failed = True
                    self.drift_detected = True
                    self.drift_reason = "unexpected_enabled_mod"
                    self.unexpected_mod_uids = unexpected_external
                    return BisectorStepInfo(
                        stage=self.stage,
                        step_number=self.step_number,
                        total_steps=self.total_estimated_steps,
                        deployed_mod_uids=set(self.current_test_group),
                        deployed_mod_names=self._get_mod_titles(self.current_test_group),
                        deployed_mod_entries=self._get_mod_entries(self.current_test_group),
                        candidate_pool_size=len(self.candidates),
                        prompt_title=self._get_step_prompt_title(),
                        prompt_message=self._get_step_prompt_message(deployed=False),
                        is_deployed=False,
                        to_enable_count=len(self.current_test_group - live_uids),
                        to_disable_count=len(live_uids - self.current_test_group),
                        can_go_back=self.can_step_back(),
                        save_prereq_ids=sorted(list(self.save_prereq_ids)),
                        steam_app_id=self._detect_steam_app_id(gid),
                        deployment_drifted=True,
                        drift_reason="unexpected_enabled_mod",
                        unexpected_mod_uids=unexpected_external,
                    )

            success = self.apply_deployment(
                gid, to_deploy_ids=self.current_test_group, live_enabled_ids=live_uids
            )
            if success:
                verified, v_reason, v_bad, _ = self._reconcile_step_deployment(
                    gid, allow_disk_probe=True, check_step_target=True
                )
                self.is_step_deployed = verified
                self.drift_detected = not verified
                self.drift_reason = v_reason
                self.unexpected_mod_uids = list(v_bad)
                if not verified:
                    self.deployment_failed = True
            else:
                self.is_step_deployed = False
        else:
            self.is_step_deployed = False

        to_disable_count = len(self.currently_deployed_ids - self.current_test_group)
        to_enable_count = len(self.current_test_group - self.currently_deployed_ids)

        return BisectorStepInfo(
            stage=self.stage,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            deployed_mod_uids=set(self.current_test_group),
            deployed_mod_names=self._get_mod_titles(self.current_test_group),
            deployed_mod_entries=self._get_mod_entries(self.current_test_group),
            candidate_pool_size=len(self.candidates),
            prompt_title=self._get_step_prompt_title(),
            prompt_message=self._get_step_prompt_message(deployed=self.is_step_deployed),
            is_deployed=self.is_step_deployed,
            to_enable_count=to_enable_count,
            to_disable_count=to_disable_count,
            can_go_back=self.can_step_back(),
            save_prereq_ids=sorted(list(self.save_prereq_ids)),
            steam_app_id=self._detect_steam_app_id(gid) if gid else None,
            deployment_drifted=bool(self.drift_detected),
            drift_reason=self.drift_reason,
            unexpected_mod_uids=list(self.unexpected_mod_uids),
        )

    def get_current_step_info(self, *, allow_disk_probe: bool = True) -> BisectorStepInfo:
        """Reconstruct BisectorStepInfo for the current engine state."""
        if self.stage == BisectorStage.COMPLETE and self.culprit_mod_uid:
            return self._isolate_culprit(self.culprit_mod_uid, allow_disk_probe=allow_disk_probe)

        deployed = self.is_step_deployed
        drifted = bool(self.drift_detected)
        drift_reason = self.drift_reason
        unexpected_uids = list(self.unexpected_mod_uids)
        live_uids: set[str] | None = None

        if (
            allow_disk_probe
            and self.stage not in (BisectorStage.COMPLETE, BisectorStage.ABORTED)
            and (self.is_step_deployed or self.drift_detected)
            and self.game_id
            and self.manager
        ):
            verified, v_reason, v_bad, live_uids = self._reconcile_step_deployment(
                self.game_id, allow_disk_probe=True, check_step_target=True
            )
            if not verified:
                deployed = False
                drifted = True
                drift_reason = v_reason
                unexpected_uids = list(v_bad)
                self.is_step_deployed = False
                self.drift_detected = True
                self.drift_reason = v_reason
                self.unexpected_mod_uids = list(v_bad)
            else:
                drifted = False
                drift_reason = None
                unexpected_uids = []
                self.drift_detected = False
                self.drift_reason = None
                self.unexpected_mod_uids = []

        effective_deployed_ids = live_uids if live_uids is not None else self.currently_deployed_ids
        to_enable_ids = self.current_test_group - effective_deployed_ids
        to_disable_ids = effective_deployed_ids - self.current_test_group
        deployed_entries = self._get_mod_entries(
            self.current_test_group, allow_disk_probe=allow_disk_probe
        )
        deployed_names = [title for _, title in deployed_entries]

        steam_app_id = (
            self._detect_steam_app_id(self.game_id, allow_disk_probe=allow_disk_probe)
            if self.game_id
            else None
        )

        triage_dict = {}
        if self.stage == BisectorStage.STAGE_0_TRIAGE:
            triage_dict = {
                "steam_app_id": steam_app_id,
                "save_dependent_confirmed": False,
            }

        culprit_title = (
            self._get_mod_title(self.culprit_mod_uid, allow_disk_probe=allow_disk_probe)
            if self.culprit_mod_uid
            else None
        )

        step_num = (
            self.prereq_step_number
            if self.stage == BisectorStage.STAGE_0_PREREQ_BISECT
            else self.step_number
        )

        return BisectorStepInfo(
            stage=self.stage,
            step_number=step_num,
            total_steps=self.total_estimated_steps,
            deployed_mod_uids=set(self.current_test_group),
            deployed_mod_names=deployed_names,
            deployed_mod_entries=deployed_entries,
            candidate_pool_size=len(self.candidates),
            culprit_mod_uid=self.culprit_mod_uid,
            culprit_mod_title=culprit_title,
            culprit_mod_name=culprit_title,
            is_terminal=(self.stage == BisectorStage.COMPLETE),
            prompt_title=self._get_step_prompt_title(allow_disk_probe=allow_disk_probe),
            prompt_message=self._get_step_prompt_message(
                deployed=deployed, allow_disk_probe=allow_disk_probe
            ),
            is_deployed=deployed,
            to_enable_count=0 if deployed else len(to_enable_ids),
            to_disable_count=0 if deployed else len(to_disable_ids),
            dependency_conflicts=list(self.dependency_conflicts),
            can_go_back=self.can_step_back(),
            save_prereq_ids=sorted(list(self.save_prereq_ids)),
            triage_data=triage_dict,
            steam_app_id=steam_app_id,
            conflict_handoff=self.conflict_handoff,
            conflicting_mod_uids=list(self.conflict_pair)
            if self.conflict_pair
            else list(self.conflict_minimal_set),
            conflicting_mod_titles=[
                self._get_mod_title(m, allow_disk_probe=allow_disk_probe)
                for m in (self.conflict_pair or self.conflict_minimal_set)
            ],
            bisection_mode=self.bisection_mode,
            deployment_drifted=drifted,
            drift_reason=drift_reason,
            unexpected_mod_uids=unexpected_uids,
        )

    # ── Scope Discovery & Candidate Management ─────────────────────────────

    def _initialize_bisection_scope(
        self,
        game_id: str,
        candidate_ids: list[str] | None = None,
        exclude_tiers: list[str] | None = None,
        filter_rules: dict[str, Any] | None = None,
        depends_on: list[str] | None = None,
        path_patterns: list[str] | None = None,
    ) -> None:
        """
        Discover active mods, identify frameworks and internal tags,
        and populate candidate pool.
        """
        self.game_id = game_id
        self._steam_app_id_cache.clear()
        self._title_lookup_cache.clear()
        if game_id:
            self._detect_steam_app_id(game_id)
        self.history.clear()
        self.history_frames.clear()
        self.initial_conflict_check_done = False
        self.testing_complement = False
        self.complement_candidates = []
        self.last_reproducing_step = None
        self.last_reproducing_group = []
        self.conflict_handoff = None
        self.culprit_mod_uid = None
        self.step_number = 0

        # Update effective filter rules
        effective_rules = dict(self.state.filter_rules)
        if filter_rules:
            effective_rules.update(filter_rules)
        if depends_on is not None:
            effective_rules["depends_on"] = list(depends_on)
        if path_patterns is not None:
            effective_rules["path_patterns"] = list(path_patterns)
        self.state.filter_rules = effective_rules

        # Discover all currently active mods
        local_mods: list[dict[str, Any]] = []
        if self.manager and hasattr(self.manager, "get_local_mods"):
            try:
                local_mods = self.manager.get_local_mods(game_id)
            except Exception as e:
                logger.error("Failed querying local mods for bisection: %s", e)

        active_mods = [m for m in local_mods if is_mod_dict_enabled(m)]
        self.initial_active_ids = {str(m.get("mod_uid")) for m in active_mods if (m.get("mod_uid"))}

        # Build fast dependency cache for local_mods
        self._local_mods_deps_cache = {}
        for m in local_mods:
            if isinstance(m, dict):
                mid = str(m.get("mod_uid") or "")
                if mid:
                    m_deps = m.get("depends_on") or m.get("dependencies") or []
                    if isinstance(m_deps, (str, int)):
                        m_deps = [str(m_deps)]
                    self._local_mods_deps_cache[mid] = [
                        str(d).strip().lower() for d in m_deps if str(d).strip()
                    ]

        self.mod_metadata = {}
        self.mod_active_items = {}
        for m in local_mods:
            mid = str(m.get("mod_uid") or "")
            if not mid:
                continue
            title = str(m.get("title") or m.get("name") or mid)
            file_name = get_mod_active_file_name(m)
            triple = (mid, title, file_name)

            is_enabled = is_mod_dict_enabled(m)
            if is_enabled:
                if mid not in self.mod_active_items:
                    self.mod_active_items[mid] = []
                if triple not in self.mod_active_items[mid]:
                    self.mod_active_items[mid].append(triple)

            if m.get("files"):
                for f in m["files"]:
                    if (
                        isinstance(f, dict)
                        and f.get("status") == ModStatus.ENABLED
                        and f.get("file_name")
                    ):
                        f_title = str(f.get("title") or title)
                        f_name = str(f["file_name"])
                        f_triple = (mid, f_title, f_name)
                        if mid not in self.mod_active_items:
                            self.mod_active_items[mid] = []
                        if f_triple not in self.mod_active_items[mid]:
                            self.mod_active_items[mid].append(f_triple)

            if mid not in self.mod_metadata or is_enabled:
                self.mod_metadata[mid] = triple

        # Resolve missing display titles during scope loading, before presenting the step.
        for mid, (_, title, file_name) in self.mod_metadata.items():
            if title == mid:
                resolved_title = self._lookup_mod_title(mid)
                if resolved_title:
                    self.mod_metadata[mid] = (mid, resolved_title, file_name)

        self.currently_deployed_ids = set(self.initial_active_ids)

        try:
            from dunamodmanager.core.staging import build_staging_index

            self.staging_index = build_staging_index(game_id)
        except Exception as e:
            logger.debug("Failed building staging index for bisection: %s", e)
            self.staging_index = None

        # Filter candidates if provided, otherwise use all initial active mods
        if candidate_ids is not None:
            pool = [cid for cid in candidate_ids if cid in self.initial_active_ids]
        else:
            pool = sorted(list(self.initial_active_ids))

        # Discover internal tags for the game
        if self.manager and hasattr(self.manager, "ensure_troubleshooting_tags"):
            try:
                self.manager.ensure_troubleshooting_tags(game_id)
            except Exception as e:
                logger.debug("Failed ensuring troubleshooting tags: %s", e)

        # Discover internal tag assignments
        self.always_include_ids = set()
        self.never_include_ids = set()
        self.save_prereq_ids = set()
        if self.manager and hasattr(self.manager, "get_all_mod_tags"):
            try:
                all_tags_map = self.manager.get_all_mod_tags(game_id, include_internal=True)
                for mid, tags in all_tags_map.items():
                    tag_ids = {str(t.get("tag_id")) for t in tags}
                    if (
                        TAG_ALWAYS_INCLUDE in tag_ids
                        or "dmm_always_include" in tag_ids
                        or TAG_SAVE_PREREQ in tag_ids
                        or "dmm_save_prereq" in tag_ids
                    ):
                        self.always_include_ids.add(mid)
                    if TAG_SAVE_PREREQ in tag_ids or "dmm_save_prereq" in tag_ids:
                        self.save_prereq_ids.add(mid)
                    if TAG_NEVER_INCLUDE in tag_ids or "dmm_never_include" in tag_ids:
                        self.never_include_ids.add(mid)
            except Exception as e:
                logger.debug("Failed loading internal mod tags for bisection: %s", e)

        self.always_include_ids &= self.initial_active_ids
        self.never_include_ids &= self.initial_active_ids
        self.save_prereq_ids &= self.initial_active_ids

        # Discover core engine frameworks that were active
        self.core_framework_ids = (
            self._identify_core_frameworks(game_id, local_mods) & self.initial_active_ids
        )
        pinned_include = self.core_framework_ids | self.always_include_ids

        # Candidates for Stage 2 will exclude pinned include and never include
        self.candidates = [
            cid for cid in pool if cid not in pinned_include and cid not in self.never_include_ids
        ]
        self.candidates = self._sort_candidates_by_dependencies(self.candidates, game_id)

        effective_exclude_tiers = (
            exclude_tiers if exclude_tiers is not None else getattr(self, "exclude_tiers", None)
        )
        if effective_exclude_tiers and self.dependency_service:
            classified = self.dependency_service.classify_mod_tiers(game_id, local_mods=local_mods)
            self.candidates = [
                m
                for m in self.candidates
                if classified.get(m, ModTier.STANDARD.value) not in effective_exclude_tiers
            ]

        # Apply declarative bisection filter rules (depends_on and path_patterns)
        self._apply_filter_rules(game_id)

    def _apply_filter_rules(self, game_id: str) -> None:
        """Apply declarative filter rules (depends_on and path_patterns) to candidates."""
        effective_rules = self.state.filter_rules or {}
        rule_deps = effective_rules.get("depends_on") or []
        if isinstance(rule_deps, (str, int)):
            rule_deps = [str(rule_deps)]
        effective_depends_on = [str(x).strip() for x in rule_deps if str(x).strip()]

        rule_patterns = effective_rules.get("path_patterns") or []
        if isinstance(rule_patterns, str):
            rule_patterns = [rule_patterns]
        effective_patterns = [str(x).strip() for x in rule_patterns if str(x).strip()]

        if not effective_depends_on and not effective_patterns:
            return

        operator = str(effective_rules.get("operator", "all")).lower()
        if operator in ("any", "or"):
            if effective_depends_on and effective_patterns:
                self.candidates = [
                    m
                    for m in self.candidates
                    if (
                        self._matches_dependency_filter(game_id, m, effective_depends_on)
                        or self._matches_path_patterns(game_id, m, effective_patterns)
                    )
                ]
            elif effective_depends_on:
                self.candidates = [
                    m
                    for m in self.candidates
                    if self._matches_dependency_filter(game_id, m, effective_depends_on)
                ]
            elif effective_patterns:
                self.candidates = [
                    m
                    for m in self.candidates
                    if self._matches_path_patterns(game_id, m, effective_patterns)
                ]
        else:
            if effective_depends_on:
                self.candidates = [
                    m
                    for m in self.candidates
                    if self._matches_dependency_filter(game_id, m, effective_depends_on)
                ]

            if effective_patterns:
                self.candidates = [
                    m
                    for m in self.candidates
                    if self._matches_path_patterns(game_id, m, effective_patterns)
                ]

    def _matches_dependency_filter(
        self, game_id: str, candidate_id: str, target_dependencies: list[str]
    ) -> bool:
        """Check if candidate_id requires any of the target dependencies (direct or transitive)."""
        target_set = {str(d).strip().lower() for d in target_dependencies if str(d).strip()}
        if not target_set:
            return True

        # Check local_mods cache first, or query local_mods if cache absent
        cand_str = str(candidate_id)
        if hasattr(self, "_local_mods_deps_cache") and cand_str in self._local_mods_deps_cache:
            for md in self._local_mods_deps_cache[cand_str]:
                if md in target_set:
                    return True
        elif self.manager and hasattr(self.manager, "get_local_mods"):
            try:
                local_mods = self.manager.get_local_mods(game_id)
                for m in local_mods:
                    if isinstance(m, dict) and str(m.get("mod_uid")) == cand_str:
                        m_deps = m.get("depends_on") or m.get("dependencies") or []
                        if isinstance(m_deps, (str, int)):
                            m_deps = [m_deps]
                        for md in m_deps:
                            if str(md).strip().lower() in target_set:
                                return True
            except Exception as e:
                logger.debug("Failed checking local_mods dependencies: %s", e)

        # BFS traversal through dependencies
        visited = {str(candidate_id)}
        queue = [str(candidate_id)]
        while queue:
            curr_id = queue.pop(0)
            reqs: list[dict[str, Any]] = []
            if self.dependency_service and hasattr(
                self.dependency_service, "get_dependency_status"
            ):
                try:
                    reqs = self.dependency_service.get_dependency_status(game_id, curr_id)
                except Exception as e:
                    logger.debug(
                        "Failed querying dependency service for candidate %s: %s", curr_id, e
                    )
            elif self.manager and hasattr(self.manager, "db") and self.manager.db:
                try:
                    from dunamodmanager.core.services.dependency.requirement_checker import (
                        RequirementChecker,
                    )

                    reqs = RequirementChecker(self.manager.db).get_dependency_status(
                        game_id, curr_id
                    )
                except Exception as e:
                    logger.debug("Failed querying DB requirements for candidate %s: %s", curr_id, e)

            for r in reqs:
                if not isinstance(r, dict):
                    continue
                if r.get("is_ignored") or r.get("is_external"):
                    continue
                req_id = str(r.get("effective_req_uid") or "").strip().lower()
                req_name = (
                    str(r.get("replacement_mod_name") or r.get("req_mod_name") or "")
                    .strip()
                    .lower()
                )
                if (req_id and req_id in target_set) or (req_name and req_name in target_set):
                    return True

                orig_id = str(r.get("effective_req_uid") or "").strip()
                if orig_id:
                    orig_title = self._get_mod_title(orig_id).strip().lower()
                    if orig_title and orig_title in target_set:
                        return True
                    if orig_id in self.mod_metadata:
                        meta_title = self.mod_metadata[orig_id][1].strip().lower()
                        if meta_title and meta_title in target_set:
                            return True
                    if orig_id not in visited:
                        visited.add(orig_id)
                        queue.append(orig_id)

        return False

    def _matches_path_patterns(self, game_id: str, candidate_id: str, patterns: list[str]) -> bool:
        """Check if candidate_id deploys any staged files matching any of patterns."""
        valid_patterns = [str(p).strip() for p in patterns if str(p).strip()]
        if not valid_patterns:
            return True

        # 1. Inspect physical staging directories
        items = self.mod_active_items.get(candidate_id) or []
        if not items and candidate_id in self.mod_metadata:
            items = [self.mod_metadata[candidate_id]]
        if not items:
            items = [(candidate_id, self._get_mod_title(candidate_id), "")]

        from dunamodmanager.core.staging import get_mod_staging_dir

        for mid, title, file_name in items:
            staging_dir = None
            try:
                staging_dir = get_mod_staging_dir(
                    game_id,
                    mid,
                    title,
                    staging_index=self.staging_index,
                    file_name=file_name or None,
                )
            except Exception as e:
                logger.debug("Error getting staging dir for %s: %s", mid, e)

            if staging_dir and staging_dir.is_dir():
                try:
                    for p in staging_dir.rglob("*"):
                        if not p.is_file() or p.name.startswith(".dmm_"):
                            continue
                        rel_posix = p.relative_to(staging_dir).as_posix()
                        rel_l = rel_posix.lower()
                        fname_l = p.name.lower()
                        for pat in valid_patterns:
                            pat_l = pat.lower()
                            if (
                                fnmatch.fnmatch(rel_l, pat_l)
                                or fnmatch.fnmatch(fname_l, pat_l)
                                or Path(rel_l).match(pat_l)
                                or rel_l.startswith(pat_l.rstrip("/") + "/")
                            ):
                                return True
                except Exception as e:
                    logger.debug("Error scanning staging files for %s: %s", mid, e)

        # 2. Check local_mods file lists / metadata if staging dir had no matches or wasn't on disk
        if self.manager and hasattr(self.manager, "get_local_mods"):
            try:
                local_mods = self.manager.get_local_mods(game_id)
                for m in local_mods:
                    if isinstance(m, dict) and str(m.get("mod_uid")) == str(candidate_id):
                        file_lists = (
                            m.get("staged_files")
                            or m.get("installed_files")
                            or m.get("files_list")
                            or []
                        )
                        for f_entry in file_lists:
                            f_path = str(f_entry)
                            f_path_l = f_path.lower()
                            fname_l = Path(f_path).name.lower()
                            for pat in valid_patterns:
                                pat_l = pat.lower()
                                if (
                                    fnmatch.fnmatch(f_path_l, pat_l)
                                    or fnmatch.fnmatch(fname_l, pat_l)
                                    or Path(f_path_l).match(pat_l)
                                    or f_path_l.startswith(pat_l.rstrip("/") + "/")
                                ):
                                    return True
            except Exception as e:
                logger.debug("Failed checking local_mods files: %s", e)

        return False

    def start_bisection(
        self,
        game_id: str,
        candidate_ids: list[str] | None = None,
        exclude_tiers: list[str] | None = None,
        filter_rules: dict[str, Any] | None = None,
        depends_on: list[str] | None = None,
        path_patterns: list[str] | None = None,
        initial_conflict_check: bool | None = None,
    ) -> BisectorStepInfo:
        """Initiate bisection beginning with Stage 0 vanilla baseline or conflict analysis."""
        if initial_conflict_check is not None:
            self.set_initial_conflict_check(initial_conflict_check)

        effective_filter_rules = (
            dict(filter_rules) if filter_rules is not None else dict(self.state.filter_rules)
        )
        effective_depends_on = (
            depends_on if depends_on is not None else effective_filter_rules.get("depends_on")
        )
        effective_path_patterns = (
            path_patterns
            if path_patterns is not None
            else effective_filter_rules.get("path_patterns")
        )
        effective_exclude_tiers = (
            exclude_tiers if exclude_tiers is not None else getattr(self, "exclude_tiers", None)
        )

        self._initialize_bisection_scope(
            game_id,
            candidate_ids=candidate_ids,
            exclude_tiers=effective_exclude_tiers,
            filter_rules=effective_filter_rules,
            depends_on=effective_depends_on,
            path_patterns=effective_path_patterns,
        )
        from dunamodmanager.core.troubleshooting.session import get_active_profile_id

        self.profile_id = get_active_profile_id(self.manager, game_id)
        self.drift_detected = False
        self.drift_reason = None
        self.unexpected_mod_uids = []

        if self.bisection_mode == "conflict":
            return self._conflict_strategy.start(
                game_id, initial_candidates=self.candidates, auto_deploy=self.auto_deploy
            )

        self.stage = BisectorStage.STAGE_0_VANILLA
        self.step_number = 1
        self.total_estimated_steps = self._estimate_total_steps()
        self.current_test_group = set()
        self.is_step_deployed = False

        if self.auto_deploy:
            success = self.apply_deployment(game_id, to_deploy_ids=self.current_test_group)
            self.is_step_deployed = bool(success)

        to_disable_count = len(self.currently_deployed_ids - self.current_test_group)
        to_enable_count = len(self.current_test_group - self.currently_deployed_ids)

        return BisectorStepInfo(
            stage=self.stage,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            deployed_mod_uids=set(),
            deployed_mod_names=[],
            candidate_pool_size=len(self.candidates),
            prompt_title=self._get_step_prompt_title(),
            prompt_message=self._get_step_prompt_message(deployed=self.is_step_deployed),
            is_deployed=self.is_step_deployed,
            to_enable_count=to_enable_count,
            to_disable_count=to_disable_count,
            save_prereq_ids=sorted(list(self.save_prereq_ids)),
            steam_app_id=self._detect_steam_app_id(game_id),
            bisection_mode=self.bisection_mode,
        )

    # ── History & Undo Navigation ──────────────────────────────────────────

    def can_step_back(self) -> bool:
        """Check if backward navigation is available in bisection history."""
        return len(self.history_frames) > 0

    def step_back(self, game_id: str) -> BisectorStepInfo:
        """Roll back to the previous bisection step and re-apply its mod loadout."""
        if not self.history_frames:
            return self.get_current_step_info()

        frame = self.history_frames.pop()
        logger.info(
            "Rolling back to Step %d (Stage %s): restoring %d candidates",
            frame.step_number,
            frame.stage.value,
            len(frame.candidates),
        )

        self.step_number = frame.step_number
        self.stage = frame.stage
        self.candidates = list(frame.candidates)
        self.current_test_group = set(frame.current_test_group)
        self.testing_complement = frame.testing_complement
        self.complement_candidates = list(frame.complement_candidates)
        self.last_reproducing_step = frame.last_reproducing_step
        self.last_reproducing_group = list(frame.last_reproducing_group)

        self.conflict_granularity = frame.conflict_granularity
        self.conflict_subsets = [list(s) for s in frame.conflict_subsets]
        self.conflict_subset_index = frame.conflict_subset_index
        self.conflict_testing_complements = frame.conflict_testing_complements
        self.conflict_minimal_set = list(frame.conflict_minimal_set)
        self.conflict_confirm_phase = frame.conflict_confirm_phase
        self.conflict_pair = frame.conflict_pair
        self.culprit_mod_uid = frame.culprit_mod_uid
        self.conflict_handoff = None

        if self.history:
            self.history.pop()
        self.initial_conflict_check_done = (
            frame.initial_conflict_check_done
            if frame.initial_conflict_check_done is not None
            else any(row["stage"] == BisectorStage.STAGE_2_BISECTION for row in self.history)
        )

        _, _, _, live_uids = self._reconcile_step_deployment(
            game_id, allow_disk_probe=True, check_step_target=False
        )
        success = self.apply_deployment(
            game_id,
            to_deploy_ids=self.current_test_group,
            live_enabled_ids=live_uids,
        )
        if success:
            verified, v_reason, v_bad, _ = self._reconcile_step_deployment(
                game_id, allow_disk_probe=True, check_step_target=True
            )
            self.is_step_deployed = verified
            self.drift_detected = not verified
            self.drift_reason = v_reason
            self.unexpected_mod_uids = list(v_bad)
        else:
            self.is_step_deployed = False

        return self.get_current_step_info()

    def record_outcome(self, game_id: str, crashed: bool) -> BisectorStepInfo:
        """Record user test outcome and advance the state machine."""
        if getattr(self, "drift_detected", False):
            raise RuntimeError(
                "Cannot record outcome: the active loadout drifted from the expected test step. "
                "Reconcile the loadout before submitting an outcome."
            )
        if getattr(self, "deployment_failed", False):
            raise RuntimeError(
                "Cannot record outcome: step deployment failed or is incomplete. "
                "Resolve deployment errors before submitting an outcome."
            )
        if self.is_step_deployed or self.auto_deploy:
            verified, v_reason, v_bad, _ = self._reconcile_step_deployment(
                game_id, allow_disk_probe=True, check_step_target=True
            )
            if not verified:
                self.is_step_deployed = False
                self.drift_detected = True
                self.drift_reason = v_reason
                self.unexpected_mod_uids = list(v_bad)
                raise RuntimeError(
                    f"Cannot record outcome: active loadout does not match this step ({v_reason})."
                )

        self.history.append(
            {
                "step": self.step_number,
                "stage": self.stage.value,
                "deployed_mods": sorted(self.current_test_group),
                "crashed": crashed,
            }
        )

        if self.stage in (
            BisectorStage.STAGE_CONFLICT_MINIMIZE,
            BisectorStage.STAGE_CONFLICT_CONFIRM,
        ):
            return self._conflict_strategy.record_outcome(
                game_id, crashed, auto_deploy=self.auto_deploy
            )

        frame = BisectionHistoryFrame(
            step_number=self.step_number,
            stage=self.stage,
            candidates=list(self.candidates),
            current_test_group=set(self.current_test_group),
            testing_complement=self.testing_complement,
            complement_candidates=list(self.complement_candidates),
            last_reproducing_step=self.last_reproducing_step,
            last_reproducing_group=list(self.last_reproducing_group),
            deployed_mod_uids=set(self.currently_deployed_ids),
            culprit_mod_uid=self.culprit_mod_uid,
            initial_conflict_check_done=self.initial_conflict_check_done,
        )
        self.history_frames.append(frame)

        if self.stage == BisectorStage.STAGE_0_VANILLA:
            return self._handle_stage_0_outcome(game_id, crashed)
        if self.stage == BisectorStage.STAGE_0_PREREQ_BISECT:
            return self.record_prerequisite_outcome(game_id, boots=not crashed)
        if self.stage == BisectorStage.STAGE_1_FRAMEWORK:
            return self._handle_stage_1_outcome(game_id, crashed)
        if self.stage == BisectorStage.STAGE_SCOPE_CONFIG:
            return self._prepare_stage_2_start(game_id)
        if self.stage == BisectorStage.STAGE_2_BISECTION:
            return self._handle_stage_2_outcome(game_id, crashed)
        if self.stage == BisectorStage.STAGE_ISOLATED_VERIFY:
            return self._handle_isolated_verify_outcome(game_id, crashed)
        if self.stage == BisectorStage.STAGE_ISOLATED_CONTROL:
            if not crashed:
                assert self.culprit_mod_uid is not None
                return self._isolate_culprit(self.culprit_mod_uid, game_id)
            self._remember_reproducing_loadout()
            return self._finish_without_culprit(game_id)
        if self.stage == BisectorStage.STAGE_COMBINED_VERIFY:
            if crashed:
                self._remember_reproducing_loadout()
            return self._finish_without_culprit(game_id, combined_crash=crashed)

        return self.get_current_step_info()

    # ── Outcome Evaluation & State Machine Advances ────────────────────────

    def _detect_steam_app_id(self, game_id: str, *, allow_disk_probe: bool = True) -> str | None:
        """Resolve Steam App ID for the game plugin if available."""
        if not game_id:
            return None
        try:
            from dunamodmanager.core.plugins.registry import plugin_registry
            from dunamodmanager.core.steam import (
                normalize_steam_app_id,
                resolve_plugin_steam_app_id,
            )

            plugin = plugin_registry.find_plugin(game_id)
            if plugin is None:
                return None

            raw_app_id = getattr(plugin, "steam_app_id", None)
            raw_root = getattr(plugin, "deployment_root", None)
            normalized_app_id = normalize_steam_app_id(raw_app_id)
            cache_key = (
                game_id,
                normalized_app_id,
                str(raw_root) if raw_root is not None else None,
            )
            cache: dict[tuple[str, str | None, str | None], str | None] = self.__dict__.setdefault(
                "_steam_app_id_cache", {}
            )
            if cache_key in cache:
                return cache[cache_key]

            if not allow_disk_probe:
                return normalized_app_id

            resolved = resolve_plugin_steam_app_id(plugin)
            cache[cache_key] = resolved
            return resolved
        except Exception as e:
            logger.debug("Failed discovering Steam App ID for game %s: %s", game_id, e)
            return None

    def refresh_scope_tags(self, game_id: str | None = None) -> None:
        """Re-query internal tags and update candidates pool."""
        gid = game_id or self.game_id
        if not gid:
            return

        if self.manager and hasattr(self.manager, "get_all_mod_tags"):
            try:
                all_tags_map = self.manager.get_all_mod_tags(gid, include_internal=True)
                self.always_include_ids = {
                    mid
                    for mid, tags in all_tags_map.items()
                    if any(
                        str(t.get("tag_id"))
                        in (
                            TAG_ALWAYS_INCLUDE,
                            "dmm_always_include",
                            TAG_SAVE_PREREQ,
                            "dmm_save_prereq",
                        )
                        for t in tags
                    )
                } & self.initial_active_ids
                self.save_prereq_ids = {
                    mid
                    for mid, tags in all_tags_map.items()
                    if any(
                        str(t.get("tag_id")) in (TAG_SAVE_PREREQ, "dmm_save_prereq") for t in tags
                    )
                } & self.initial_active_ids
                self.never_include_ids = {
                    mid
                    for mid, tags in all_tags_map.items()
                    if any(
                        str(t.get("tag_id")) in (TAG_NEVER_INCLUDE, "dmm_never_include")
                        for t in tags
                    )
                } & self.initial_active_ids
            except Exception as e:
                logger.debug("Failed refreshing scope tags: %s", e)

        pinned_include = self.core_framework_ids | self.always_include_ids
        pool = sorted(list(self.initial_active_ids))
        self.candidates = [
            cid for cid in pool if cid not in pinned_include and cid not in self.never_include_ids
        ]
        self._apply_filter_rules(gid)
        self.candidates = self._sort_candidates_by_dependencies(self.candidates, game_id)
        self.total_estimated_steps = self._estimate_total_steps()

    def _estimate_total_steps(self) -> int:
        """Estimate the final round from the current stage and candidate pool."""
        first_round = self.step_number
        if self.stage in (BisectorStage.STAGE_0_VANILLA, BisectorStage.STAGE_0_TRIAGE):
            first_round += 1
            if self.core_framework_ids - self.never_include_ids:
                first_round += 1
        elif self.stage in (BisectorStage.STAGE_1_FRAMEWORK, BisectorStage.STAGE_SCOPE_CONFIG):
            first_round += 1

        # The candidate stage can finish with an isolated verification round.
        bisection_steps = math.ceil(math.log2(max(2, len(self.candidates))))
        return first_round + bisection_steps

    # ── Stage 0 & Prerequisite Bisection (Delegated) ───────────────────────

    def handle_stage_0_triage_new_game_outcome(
        self, game_id: str, new_game_crashed: bool
    ) -> BisectorStepInfo:
        """Handle user feedback for Option (b) Menu + New Game Test."""
        if new_game_crashed:
            self._restore_initial_deployment(game_id)
            self.stage = BisectorStage.COMPLETE
            steam_app_id = self._detect_steam_app_id(game_id)
            validate_url = (
                f"steam://validate/{steam_app_id}" if steam_app_id else "steam://validate"
            )
            actions = [
                ResolutionAction.restore_snapshot(label="Restore Initial Mod Loadout"),
                ResolutionAction(
                    type="open_url",
                    label="Verify Game Files in Steam",
                    target=validate_url,
                    url=validate_url,
                ),
            ]
            return BisectorStepInfo(
                stage=self.stage,
                step_number=self.step_number,
                total_steps=self.total_estimated_steps,
                is_terminal=True,
                resolution_title="Base Game Installation Damaged",
                resolution_severity=TroubleshootSeverity.ERROR,
                resolution_description=(
                    "The game crashed even when starting a clean New Game in vanilla state. "
                    "This confirms that the issue is external to mod interactions: base game "
                    "files, Steam runtime, Proton/Wine prefix, or GPU drivers require repair."
                ),
                resolution_actions=actions,
            )

        # New game worked! Save is dependent on specific mods.
        logger.info("Stage 0 Triage: Save game dependency confirmed")
        steam_app_id = self._detect_steam_app_id(game_id)
        return BisectorStepInfo(
            stage=BisectorStage.STAGE_0_TRIAGE,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            is_terminal=False,
            prompt_title=self._get_step_prompt_title(),
            prompt_message=(
                "New Game loaded successfully into gameplay! Your base game engine is "
                "100% healthy. The crash on your existing save is confirmed to be caused "
                "by missing mod dependencies baked into that save. Proceed with Option (c) "
                "Save Prerequisite Discovery."
            ),
            triage_data={
                "steam_app_id": steam_app_id,
                "save_dependent_confirmed": True,
            },
            steam_app_id=steam_app_id,
            candidate_pool_size=len(self.candidates),
            save_prereq_ids=sorted(list(self.save_prereq_ids)),
        )

    def start_prerequisite_bisection(self, game_id: str) -> BisectorStepInfo:
        """Begin inverted bisection to discover missing save prerequisites."""
        return self._prereq_strategy.start(game_id, auto_deploy=self.auto_deploy)

    def record_prerequisite_outcome(self, game_id: str, boots: bool) -> BisectorStepInfo:
        """Advance inverted prerequisite bisection."""
        previous_stage = self.stage
        step = self._prereq_strategy.record_outcome(game_id, boots, auto_deploy=self.auto_deploy)
        if step.is_terminal:
            self.stage = previous_stage
            self._restore_initial_deployment(game_id)
            self.stage = BisectorStage.COMPLETE
        return step

    def _prepare_scope_config_step(self, game_id: str) -> BisectorStepInfo:
        """Transition to Scope Configuration view before Stage 2."""
        self.stage = BisectorStage.STAGE_SCOPE_CONFIG
        self.step_number += 1
        self.current_test_group = set(self.core_framework_ids | self.always_include_ids)
        self.is_step_deployed = False

        if self.auto_deploy:
            success = self.apply_deployment(game_id, to_deploy_ids=self.current_test_group)
            self.is_step_deployed = bool(success)

        to_disable_count = len(self.currently_deployed_ids - self.current_test_group)
        to_enable_count = len(self.current_test_group - self.currently_deployed_ids)

        return BisectorStepInfo(
            stage=self.stage,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            deployed_mod_uids=set(self.current_test_group),
            deployed_mod_names=self._get_mod_titles(self.current_test_group),
            deployed_mod_entries=self._get_mod_entries(self.current_test_group),
            candidate_pool_size=len(self.candidates),
            prompt_title=self._get_step_prompt_title(),
            prompt_message=self._get_step_prompt_message(deployed=self.is_step_deployed),
            is_deployed=self.is_step_deployed,
            to_enable_count=to_enable_count,
            to_disable_count=to_disable_count,
            save_prereq_ids=sorted(list(self.save_prereq_ids)),
        )

    def _handle_stage_0_outcome(self, game_id: str, crashed: bool) -> BisectorStepInfo:
        """Handle test outcome of Stage 0 (Vanilla Baseline)."""
        if crashed:
            # Game crashed even with NO mods installed!
            # Transition to Stage 0 Triage rather than immediately aborting
            self.stage = BisectorStage.STAGE_0_TRIAGE
            logger.info("Vanilla baseline crashed: entering Stage 0 triage")
            steam_app_id = self._detect_steam_app_id(game_id)
            return BisectorStepInfo(
                stage=self.stage,
                step_number=self.step_number,
                total_steps=self.total_estimated_steps,
                is_terminal=False,
                prompt_title=self._get_step_prompt_title(),
                prompt_message=self._get_step_prompt_message(),
                triage_data={
                    "steam_app_id": steam_app_id,
                    "save_dependent_confirmed": False,
                },
                steam_app_id=steam_app_id,
                save_prereq_ids=sorted(list(self.save_prereq_ids)),
                candidate_pool_size=len(self.candidates),
            )

        # Vanilla game runs cleanly! Problem is definitely in installed mods.
        frameworks = self.core_framework_ids - self.never_include_ids
        if frameworks:
            self.stage = BisectorStage.STAGE_1_FRAMEWORK
            self.step_number += 1
            self.current_test_group = (
                self.compute_transitive_closure(
                    (frameworks | self.always_include_ids) - self.never_include_ids, game_id
                )
                - self.never_include_ids
            )
            self.is_step_deployed = False

            if self.auto_deploy:
                success = self.apply_deployment(game_id, to_deploy_ids=self.current_test_group)
                self.is_step_deployed = bool(success)

            to_disable_count = len(self.currently_deployed_ids - self.current_test_group)
            to_enable_count = len(self.current_test_group - self.currently_deployed_ids)

            return BisectorStepInfo(
                stage=self.stage,
                step_number=self.step_number,
                total_steps=self.total_estimated_steps,
                deployed_mod_uids=set(self.current_test_group),
                deployed_mod_names=self._get_mod_titles(self.current_test_group),
                deployed_mod_entries=self._get_mod_entries(self.current_test_group),
                candidate_pool_size=len(self.candidates),
                prompt_title=self._get_step_prompt_title(),
                prompt_message=self._get_step_prompt_message(deployed=self.is_step_deployed),
                is_deployed=self.is_step_deployed,
                to_enable_count=to_enable_count,
                to_disable_count=to_disable_count,
                save_prereq_ids=sorted(list(self.save_prereq_ids)),
            )

        # No core frameworks identified; jump directly to Stage 2
        self.stage = BisectorStage.STAGE_2_BISECTION
        self.step_number += 1

        if len(self.candidates) == 1:
            return self._start_isolated_verification(self.candidates[0], game_id)

        self.total_estimated_steps = self._estimate_total_steps()

        return self._run_next_bisection_round(game_id)

    def _handle_stage_1_outcome(self, game_id: str, crashed: bool) -> BisectorStepInfo:
        """Handle test outcome of Stage 1 (Core Framework Pinning)."""
        if crashed:
            if (
                len(self.current_test_group) != 1
                or not self.current_test_group <= self.core_framework_ids
            ):
                self._remember_reproducing_loadout()
                return self._finish_without_culprit(game_id)

            framework = next(iter(self.current_test_group))
            title = self._get_mod_title(framework)
            self._restore_initial_deployment(game_id)
            self.stage = BisectorStage.COMPLETE
            logger.info("Crash reproduced with only core framework %s enabled", framework)

            return BisectorStepInfo(
                stage=self.stage,
                step_number=self.step_number,
                total_steps=self.total_estimated_steps,
                is_terminal=True,
                resolution_title=translate(
                    "ui.troubleshooting.resolution.bisection_framework_title"
                ),
                resolution_severity=TroubleshootSeverity.CRITICAL,
                resolution_description=translate(
                    "ui.troubleshooting.resolution.bisection_framework_crash", framework=title
                ),
                resolution_actions=[
                    ResolutionAction.disable_mod(framework, f"Disable {title}"),
                    ResolutionAction.restore_snapshot(label="Restore Initial Mod Loadout"),
                ],
            )

        # Core frameworks verified intact! Begin Stage 2 bisection
        self.stage = BisectorStage.STAGE_2_BISECTION
        self.step_number += 1

        if len(self.candidates) == 1:
            return self._start_isolated_verification(self.candidates[0], game_id)

        self.total_estimated_steps = self._estimate_total_steps()

        return self._run_next_bisection_round(game_id)

    def _prepare_stage_2_start(self, game_id: str) -> BisectorStepInfo:
        """Initialize Stage 2 candidate partitioning and deploy first test group."""
        self.refresh_scope_tags(game_id)
        self.stage = BisectorStage.STAGE_2_BISECTION
        self.step_number += 1
        self.total_estimated_steps = self._estimate_total_steps()
        return self._run_next_bisection_round(game_id)

    # ── Stage 2 Binary Search & Conflict Logic ──────────────────────────────

    def _remember_reproducing_loadout(self) -> None:
        """Retain the smallest tested failing loadout, including prerequisites."""
        if self.last_reproducing_step is None or len(self.current_test_group) <= len(
            self.last_reproducing_group
        ):
            self.last_reproducing_step = self.step_number
            self.last_reproducing_group = sorted(self.current_test_group)

    def _handle_stage_2_outcome(self, game_id: str, crashed: bool) -> BisectorStepInfo:
        """Handle bisection round outcome, prune candidates, and verify conflicts."""
        tested_in_candidates = [cid for cid in self.candidates if cid in self.current_test_group]
        untested_in_candidates = [
            cid for cid in self.candidates if cid not in self.current_test_group
        ]

        if not self.testing_complement:
            # We just tested Group A
            if crashed:
                logger.info(
                    "Round %d crashed with Group A: narrowing candidates from %d to %d",
                    self.step_number,
                    len(self.candidates),
                    len(tested_in_candidates),
                )
                self._remember_reproducing_loadout()

                # Check if effective partition is unchanged and cannot be separated further
                if len(tested_in_candidates) == len(self.candidates) and len(self.candidates) > 1:
                    if not self._can_partition_candidates(self.candidates, game_id):
                        logger.info(
                            "Candidates %s form an inseparable dependency component/cycle; "
                            "terminating with bounded group diagnosis",
                            self.candidates,
                        )
                        return self._terminate_inseparable_group(game_id, self.candidates)

                self.candidates = self._sort_candidates_by_dependencies(
                    tested_in_candidates, game_id
                )
                self.testing_complement = False
                self.complement_candidates = []
                self.initial_conflict_check_done = True
            else:
                # Group A was clean!
                if (
                    self.initial_conflict_check
                    and not self.initial_conflict_check_done
                    and untested_in_candidates
                ):
                    logger.info(
                        "Round %d Group A passed: testing complement Group B (%d mods) "
                        "for initial conflict verification",
                        self.step_number,
                        len(untested_in_candidates),
                    )
                    self.testing_complement = True
                    self.complement_candidates = list(untested_in_candidates)
                    self.initial_conflict_check_done = True
                    self.step_number += 1
                    return self._run_complement_round(game_id)
                elif untested_in_candidates:
                    logger.info(
                        "Round %d Group A passed: narrowing candidates directly to "
                        "Group B (%d mods)",
                        self.step_number,
                        len(untested_in_candidates),
                    )
                    self.candidates = self._sort_candidates_by_dependencies(
                        untested_in_candidates, game_id
                    )
                    self.testing_complement = False
                    self.complement_candidates = []
                    self.initial_conflict_check_done = True
                else:
                    self.candidates = []
                    self.initial_conflict_check_done = True
        else:
            # We just tested Group B (complement round)
            self.testing_complement = False
            if crashed:
                logger.info(
                    "Round %d Group B crashed: culprit is within Group B (%d mods)",
                    self.step_number,
                    len(self.complement_candidates),
                )
                self._remember_reproducing_loadout()

                if len(tested_in_candidates) == len(self.candidates) and len(self.candidates) > 1:
                    if not self._can_partition_candidates(self.candidates, game_id):
                        return self._terminate_inseparable_group(game_id, self.candidates)

                self.candidates = self._sort_candidates_by_dependencies(
                    tested_in_candidates, game_id
                )
                self.complement_candidates = []
            else:
                self.complement_candidates = []
                if len(self.history) < 2:
                    return self._finish_without_culprit(game_id)
                first_group = set(self.history[-2]["deployed_mods"])
                combined = first_group | self.current_test_group
                if combined in (first_group, self.current_test_group):
                    return self._finish_without_culprit(game_id)
                return self._prepare_verification_loadout(
                    game_id, BisectorStage.STAGE_COMBINED_VERIFY, combined
                )

        if len(self.candidates) == 1:
            return self._start_isolated_verification(self.candidates[0], game_id=game_id)

        if not self.candidates:
            return self._finish_without_culprit(game_id)

        self.step_number += 1
        return self._run_next_bisection_round(game_id)

    def _finish_without_culprit(
        self, game_id: str, *, combined_crash: bool = False
    ) -> BisectorStepInfo:
        """Restore the loadout and report the strongest observed evidence."""
        self._restore_initial_deployment(game_id)
        self.culprit_mod_uid = None
        self.conflict_pair = ()
        self.conflict_minimal_set = []
        self.stage = BisectorStage.COMPLETE
        failing_group = list(self.last_reproducing_group) if self.last_reproducing_group else []
        failing_step = self.last_reproducing_step or self.step_number
        if failing_group:
            self.conflict_handoff = build_conflict_handoff_package(
                game_id=game_id,
                source_bisection_step=failing_step,
                failing_mod_uids=failing_group,
                title_resolver=self._get_mod_title,
                total_original_mods=len(self.initial_active_ids),
            )

        if failing_group:
            actions = [
                ResolutionAction(
                    type=ResolutionActionType.CUSTOM,
                    label="Start Conflict Resolution",
                    description=(
                        f"Launch automated conflict bisection on "
                        f"{len(failing_group)} candidate mods"
                    ),
                    enabled=True,
                    payload={
                        "action": "start_conflict_bisection",
                        "conflict_package": (
                            self.conflict_handoff.to_dict() if self.conflict_handoff else {}
                        ),
                    },
                ),
                ResolutionAction.parse_logs(
                    label="Open Game Logs",
                    description="Inspect latest game logs for crash and conflict signatures",
                ),
                ResolutionAction.restore_snapshot(label="Restore Initial Mod Loadout"),
            ]
            desc = translate(
                "ui.troubleshooting.resolution.bisection_combined_crash"
                if combined_crash
                else "ui.troubleshooting.resolution.bisection_unresolved_crash",
                count=len(failing_group),
                step=failing_step,
            )
            res_title = translate(
                "ui.troubleshooting.resolution.bisection_combined_title"
                if combined_crash
                else "ui.troubleshooting.resolution.bisection_unresolved_title",
            )
            severity = TroubleshootSeverity.WARNING
        else:
            steam_app_id = self._detect_steam_app_id(game_id)
            validate_url = (
                f"steam://validate/{steam_app_id}" if steam_app_id else "steam://validate"
            )
            actions = [
                ResolutionAction.restore_snapshot(label="Restore Initial Mod Loadout"),
                ResolutionAction(
                    type="open_url",
                    label="Verify Game Files in Steam",
                    target=validate_url,
                    url=validate_url,
                ),
                ResolutionAction.parse_logs(
                    label="Open Game Logs",
                    description="Inspect latest game logs for crash and conflict signatures",
                ),
            ]
            desc = (
                "Bisection completed without reproducing any crashes across candidate mods. "
                "None of the tested mod configurations caused a crash. "
                "We recommend performing an environment check (GPU drivers, Proton/Wine prefix) "
                "or verifying game integrity via Steam / performing a clean game install."
            )
            res_title = "No Mod Issues Detected"
            severity = TroubleshootSeverity.INFO
            if self.last_reproducing_step is not None:
                res_title = translate("ui.troubleshooting.resolution.bisection_unresolved_title")
                desc = translate("ui.troubleshooting.resolution.bisection_empty_crash")
                severity = TroubleshootSeverity.WARNING

        return BisectorStepInfo(
            stage=self.stage,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            is_terminal=True,
            resolution_title=res_title,
            resolution_severity=severity,
            resolution_description=desc,
            resolution_actions=actions,
            can_go_back=self.can_step_back(),
            conflict_handoff=self.conflict_handoff,
            bisection_mode=self.bisection_mode,
        )

    def _can_partition_candidates(self, candidates: list[str], game_id: str) -> bool:
        """
        Check if candidates can be partitioned into a strict non-empty subset
        whose transitive dependency closure does not encompass all candidates.
        """
        if len(candidates) <= 1:
            return False
        cand_set = set(candidates)
        pinned = (self.core_framework_ids | self.always_include_ids) - self.never_include_ids
        for c in candidates:
            closure = (
                self.compute_transitive_closure(pinned | {c}, game_id) - self.never_include_ids
            )
            effective = closure & cand_set
            if 0 < len(effective) < len(cand_set):
                return True
        return False

    def _terminate_inseparable_group(self, game_id: str, group: list[str]) -> BisectorStepInfo:
        """Terminate bisection when candidates form an inseparable dependency cycle/component."""
        self._restore_initial_deployment(game_id)
        self.stage = BisectorStage.COMPLETE
        failing_group = list(group) if group else list(self.candidates)
        failing_step = self.last_reproducing_step or self.step_number
        tested_loadout = self.last_reproducing_group or failing_group
        self.conflict_handoff = build_conflict_handoff_package(
            game_id=game_id,
            source_bisection_step=failing_step,
            failing_mod_uids=tested_loadout,
            title_resolver=self._get_mod_title,
            total_original_mods=len(self.initial_active_ids),
        )

        actions = [
            ResolutionAction(
                type=ResolutionActionType.CUSTOM,
                label="Start Conflict Resolution",
                description=(f"Launch automated conflict bisection on {len(tested_loadout)} mods"),
                enabled=True,
                payload={
                    "action": "start_conflict_bisection",
                    "conflict_package": self.conflict_handoff.to_dict(),
                },
            ),
            ResolutionAction.parse_logs(
                label="Open Game Logs",
                description="Inspect latest game logs for crash and conflict signatures",
            ),
            ResolutionAction.restore_snapshot(label="Restore Initial Mod Loadout"),
        ]
        group_titles = [self._get_mod_title(cid) for cid in failing_group]
        group_names_str = ", ".join(f"'{t}'" for t in group_titles[:5])
        if len(group_titles) > 5:
            group_names_str += f" and {len(group_titles) - 5} more"

        return BisectorStepInfo(
            stage=self.stage,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            culprit_mod_uid=None,
            culprit_mod_title=None,
            culprit_mod_name=None,
            is_terminal=True,
            resolution_title=f"Inseparable Dependency Group Detected ({len(failing_group)} Mods)",
            resolution_severity=TroubleshootSeverity.WARNING,
            resolution_description=(
                f"Candidate mods ({group_names_str}) have circular or mutual dependencies "
                "preventing them from being safely split into smaller test groups. "
                "Because they cannot be tested in isolation, an individual culprit cannot "
                "be confirmed."
            ),
            resolution_actions=actions,
            can_go_back=self.can_step_back(),
            conflict_handoff=self.conflict_handoff,
        )

    def _run_next_bisection_round(self, game_id: str) -> BisectorStepInfo:
        """Partition candidates, compute transitive closure, and deploy test set."""
        self.total_estimated_steps = max(self.total_estimated_steps, self._estimate_total_steps())
        self.candidates = self._sort_candidates_by_dependencies(self.candidates, game_id)
        if len(self.candidates) > 1 and not self._can_partition_candidates(
            self.candidates, game_id
        ):
            if self.last_reproducing_group and set(self.candidates).issubset(
                set(self.last_reproducing_group)
            ):
                return self._terminate_inseparable_group(game_id, self.candidates)

        cand_set = set(self.candidates)
        pinned = (self.core_framework_ids | self.always_include_ids) - self.never_include_ids
        half = max(1, len(self.candidates) // 2)
        group_a = set(self.candidates[:half])
        closure = self.compute_transitive_closure(pinned | group_a, game_id)
        effective = (closure - self.never_include_ids) & cand_set

        if len(effective) == len(cand_set) and len(cand_set) > 1:
            group_b = cand_set - group_a
            closure_b = self.compute_transitive_closure(pinned | group_b, game_id)
            effective_b = (closure_b - self.never_include_ids) & cand_set
            if 0 < len(effective_b) < len(cand_set):
                closure = closure_b
            else:
                for c in self.candidates:
                    c_closure = self.compute_transitive_closure(pinned | {c}, game_id)
                    eff_c = (c_closure - self.never_include_ids) & cand_set
                    if 0 < len(eff_c) < len(cand_set):
                        closure = c_closure
                        break

        self.current_test_group = closure - self.never_include_ids
        self.is_step_deployed = False

        if self.auto_deploy:
            success = self.apply_deployment(game_id, to_deploy_ids=self.current_test_group)
            self.is_step_deployed = bool(success)

        to_disable_count = len(self.currently_deployed_ids - self.current_test_group)
        to_enable_count = len(self.current_test_group - self.currently_deployed_ids)

        return BisectorStepInfo(
            stage=self.stage,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            deployed_mod_uids=set(self.current_test_group),
            deployed_mod_names=self._get_mod_titles(self.current_test_group),
            deployed_mod_entries=self._get_mod_entries(self.current_test_group),
            candidate_pool_size=len(self.candidates),
            prompt_title=self._get_step_prompt_title(),
            prompt_message=self._get_step_prompt_message(deployed=self.is_step_deployed),
            is_deployed=self.is_step_deployed,
            to_enable_count=to_enable_count,
            to_disable_count=to_disable_count,
            can_go_back=self.can_step_back(),
            save_prereq_ids=sorted(list(self.save_prereq_ids)),
        )

    def _run_complement_round(self, game_id: str) -> BisectorStepInfo:
        """Deploy and test the complement candidate group (Group B) to verify conflicts."""
        self.total_estimated_steps = max(self.total_estimated_steps, self._estimate_total_steps())
        group_b = set(self.complement_candidates)
        pinned = (self.core_framework_ids | self.always_include_ids) - self.never_include_ids
        closure = self.compute_transitive_closure(pinned | group_b, game_id)
        self.current_test_group = closure - self.never_include_ids
        self.is_step_deployed = False

        if self.auto_deploy:
            success = self.apply_deployment(game_id, to_deploy_ids=self.current_test_group)
            self.is_step_deployed = bool(success)

        to_disable_count = len(self.currently_deployed_ids - self.current_test_group)
        to_enable_count = len(self.current_test_group - self.currently_deployed_ids)

        return BisectorStepInfo(
            stage=self.stage,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            deployed_mod_uids=set(self.current_test_group),
            deployed_mod_names=self._get_mod_titles(self.current_test_group),
            deployed_mod_entries=self._get_mod_entries(self.current_test_group),
            candidate_pool_size=len(self.candidates),
            prompt_title=self._get_step_prompt_title(),
            prompt_message=self._get_step_prompt_message(deployed=self.is_step_deployed),
            is_deployed=self.is_step_deployed,
            to_enable_count=to_enable_count,
            to_disable_count=to_disable_count,
            can_go_back=self.can_step_back(),
            save_prereq_ids=sorted(list(self.save_prereq_ids)),
        )

    def _prepare_verification_loadout(
        self, game_id: str, stage: BisectorStage, loadout: set[str]
    ) -> BisectorStepInfo:
        self.stage = stage
        self.step_number += 1
        self.total_estimated_steps = max(self.total_estimated_steps, self.step_number)
        self.current_test_group = loadout
        self.is_step_deployed = self.auto_deploy and self.apply_deployment(game_id, loadout)
        return self.get_current_step_info()

    def _start_isolated_verification(self, candidate_id: str, game_id: str) -> BisectorStepInfo:
        """Test the candidate with its prerequisites and the pinned loadout."""
        self.culprit_mod_uid = candidate_id
        pinned = (self.core_framework_ids | self.always_include_ids) - self.never_include_ids
        loadout = (
            self.compute_transitive_closure(pinned | {candidate_id}, game_id)
            - self.never_include_ids
        )
        return self._prepare_verification_loadout(
            game_id, BisectorStage.STAGE_ISOLATED_VERIFY, loadout
        )

    def _handle_isolated_verify_outcome(self, game_id: str, crashed: bool) -> BisectorStepInfo:
        """Require a clean comparison that differs only by the candidate."""
        if not crashed:
            return self._finish_without_culprit(game_id)

        self._remember_reproducing_loadout()
        culprit_id = self.culprit_mod_uid
        if not culprit_id or culprit_id not in self.current_test_group:
            return self._finish_without_culprit(game_id)

        control = self.current_test_group - {culprit_id}
        if culprit_id in self.compute_transitive_closure(control, game_id):
            # Removing this mod would break a prerequisite of the remaining loadout.
            return self._finish_without_culprit(game_id)

        control_ids = sorted(control)
        for row in reversed(self.history):
            if (
                row["stage"]
                in (
                    BisectorStage.STAGE_0_VANILLA,
                    BisectorStage.STAGE_1_FRAMEWORK,
                    BisectorStage.STAGE_2_BISECTION,
                    BisectorStage.STAGE_ISOLATED_VERIFY,
                    BisectorStage.STAGE_ISOLATED_CONTROL,
                    BisectorStage.STAGE_CONFLICT_MINIMIZE,
                    BisectorStage.STAGE_CONFLICT_CONFIRM,
                )
                and row["deployed_mods"] == control_ids
            ):
                if row["crashed"]:
                    return self._finish_without_culprit(game_id)
                return self._isolate_culprit(culprit_id, game_id)

        return self._prepare_verification_loadout(
            game_id, BisectorStage.STAGE_ISOLATED_CONTROL, control
        )

    def _verify_conflict_candidate(self, game_id: str, candidate_id: str) -> BisectorStepInfo:
        """Apply the same culprit proof to a crashing candidate found in conflict mode."""
        self.culprit_mod_uid = candidate_id
        return self._handle_isolated_verify_outcome(game_id, crashed=True)

    def _isolate_culprit(
        self, culprit_id: str, game_id: str | None = None, *, allow_disk_probe: bool = True
    ) -> BisectorStepInfo:
        """Formulate resolution when culprit mod is uniquely isolated."""
        if game_id:
            self._restore_initial_deployment(game_id)
        self.stage = BisectorStage.COMPLETE
        self.culprit_mod_uid = culprit_id
        culprit_title = self._get_mod_title(culprit_id, allow_disk_probe=allow_disk_probe)

        actions = [
            ResolutionAction.disable_mod(culprit_id, label=f"Disable {culprit_title}"),
            ResolutionAction.reinstall_mod(culprit_id, label=f"Clean Reinstall {culprit_title}"),
            ResolutionAction.restore_snapshot(label="Restore Initial Mod Loadout"),
        ]

        return BisectorStepInfo(
            stage=self.stage,
            step_number=self.step_number,
            total_steps=self.total_estimated_steps,
            is_terminal=True,
            culprit_mod_uid=culprit_id,
            culprit_mod_title=culprit_title,
            culprit_mod_name=culprit_title,
            resolution_title=translate("ui.troubleshooting.resolution.bisection_culprit_title"),
            resolution_severity=TroubleshootSeverity.ERROR,
            resolution_description=translate(
                "ui.troubleshooting.resolution.bisection_culprit_desc", culprit=culprit_title
            ),
            resolution_actions=actions,
            can_go_back=self.can_step_back(),
            bisection_mode=self.bisection_mode,
        )

    # ── Dependency Graph & Staging Helpers ─────────────────────────────────

    def _get_dependency_statuses(
        self, game_id: str, mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Share library/alias evaluation for one dependency traversal frontier."""
        if not self.dependency_service or not mod_uids:
            return {}
        try:
            return self.dependency_service.get_dependency_statuses_batch(game_id, mod_uids)
        except Exception as e:
            logger.debug(
                "Batch dependency lookup failed for %s; retrying individually: %s", game_id, e
            )

        statuses: dict[str, list[dict[str, Any]]] = {}
        for mod_uid in mod_uids:
            try:
                statuses[mod_uid] = self.dependency_service.get_dependency_status(game_id, mod_uid)
            except Exception as e:
                logger.debug("Failed getting requirements for mod %s: %s", mod_uid, e)
                statuses[mod_uid] = []
        return statuses

    def _sort_candidates_by_dependencies(
        self, candidates: list[str], game_id: str | None = None
    ) -> list[str]:
        """
        Sort candidate mod IDs topologically so prerequisites precede dependents,
        preserving original candidate ordering as closely as possible (stable sort).
        """
        effective_game_id = game_id or self.game_id
        if len(candidates) <= 1 or not self.dependency_service or not effective_game_id:
            return list(candidates)

        cand_set = set(candidates)
        orig_indices = {cid: idx for idx, cid in enumerate(candidates)}
        in_degrees: dict[str, int] = {cid: 0 for cid in candidates}
        dependents_map: dict[str, list[str]] = {cid: [] for cid in candidates}

        statuses = self._get_dependency_statuses(effective_game_id, candidates)
        for cid in candidates:
            for r in statuses.get(cid, []):
                if not isinstance(r, dict):
                    continue
                if r.get("is_optional") or r.get("is_ignored") or r.get("is_external"):
                    continue
                dep_id = str(r.get("effective_req_uid") or "")
                if dep_id and dep_id in cand_set and dep_id != cid:
                    in_degrees[cid] += 1
                    dependents_map[dep_id].append(cid)

        # Min-heap ordered by original candidate index for stable topological ordering
        available: list[tuple[int, str]] = [
            (orig_indices[cid], cid) for cid in candidates if in_degrees[cid] == 0
        ]
        heapq.heapify(available)
        sorted_candidates: list[str] = []

        while available:
            _, node = heapq.heappop(available)
            sorted_candidates.append(node)
            for dep in dependents_map.get(node, []):
                in_degrees[dep] -= 1
                if in_degrees[dep] == 0:
                    heapq.heappush(available, (orig_indices[dep], dep))

        # Append any remaining nodes if cycles exist
        if len(sorted_candidates) < len(candidates):
            for cid in candidates:
                if cid not in sorted_candidates:
                    sorted_candidates.append(cid)

        return sorted_candidates

    def compute_transitive_closure(self, mod_uids: set[str], game_id: str) -> set[str]:
        """
        Compute transitive dependency closure: A+ = A ∪ deps(A).
        Guarantees mods in the test set have all prerequisites deployed.
        """
        closure = set(mod_uids)
        queue = list(mod_uids)
        visited = set(mod_uids)

        while queue:
            frontier = queue
            queue = []
            statuses = self._get_dependency_statuses(game_id, frontier)
            for current_id in frontier:
                for r in statuses.get(current_id, []):
                    if not isinstance(r, dict):
                        continue
                    if r.get("is_optional") or r.get("is_ignored") or r.get("is_external"):
                        continue

                    dep_id = str(r.get("effective_req_uid") or "")
                    if (
                        dep_id
                        and dep_id not in visited
                        and (not self.initial_active_ids or dep_id in self.initial_active_ids)
                    ):
                        visited.add(dep_id)
                        closure.add(dep_id)
                        queue.append(dep_id)

                        # Check for dependency conflict with excluded mods
                        if dep_id in self.never_include_ids:
                            cand_title = self._get_mod_title(current_id)
                            dep_title = self._get_mod_title(dep_id)
                            warning = (
                                f"Dependency conflict: Candidate [{cand_title}] requires "
                                f"excluded mod [{dep_title}] ({dep_id})"
                            )
                            if warning not in self.dependency_conflicts:
                                self.dependency_conflicts.append(warning)
                                logger.warning(warning)

        return closure

    def skip_to_bisection(
        self,
        game_id: str,
        candidate_ids: list[str] | None = None,
        exclude_tiers: list[str] | None = None,
        filter_rules: dict[str, Any] | None = None,
        depends_on: list[str] | None = None,
        path_patterns: list[str] | None = None,
        initial_conflict_check: bool | None = None,
    ) -> BisectorStepInfo:
        """Skip Stage 0 and Stage 1 directly to candidate bisection."""
        if initial_conflict_check is not None:
            self.set_initial_conflict_check(initial_conflict_check)

        effective_filter_rules = (
            dict(filter_rules) if filter_rules is not None else dict(self.state.filter_rules)
        )
        effective_depends_on = (
            depends_on if depends_on is not None else effective_filter_rules.get("depends_on")
        )
        effective_path_patterns = (
            path_patterns
            if path_patterns is not None
            else effective_filter_rules.get("path_patterns")
        )
        effective_exclude_tiers = (
            exclude_tiers if exclude_tiers is not None else getattr(self, "exclude_tiers", None)
        )

        self._initialize_bisection_scope(
            game_id,
            candidate_ids=candidate_ids,
            exclude_tiers=effective_exclude_tiers,
            filter_rules=effective_filter_rules,
            depends_on=effective_depends_on,
            path_patterns=effective_path_patterns,
        )
        from dunamodmanager.core.troubleshooting.session import get_active_profile_id

        self.profile_id = get_active_profile_id(self.manager, game_id)
        self.drift_detected = False
        self.drift_reason = None
        self.unexpected_mod_uids = []
        self.stage = BisectorStage.STAGE_2_BISECTION
        self.step_number = 1
        self.total_estimated_steps = self._estimate_total_steps()
        return self._run_next_bisection_round(game_id)

    def apply_deployment(
        self,
        game_id: str,
        to_deploy_ids: set[str],
        *,
        live_enabled_ids: set[str] | None = None,
    ) -> bool:
        """Apply active mod configuration strictly by linking or unlinking files.
        Returns True if deployment succeeded completely, False otherwise.
        """
        self.currently_deployed_ids = self.deployer.apply_deployment(
            game_id=game_id,
            to_deploy_ids=to_deploy_ids,
            initial_active_ids=self.initial_active_ids,
            currently_deployed_ids=self.currently_deployed_ids,
            mod_metadata=self.mod_metadata,
            mod_active_items=self.mod_active_items,
            staging_index=self.staging_index,
            live_enabled_ids=live_enabled_ids,
        )
        success = not getattr(self.deployer, "has_failure", False)
        self.deployment_failed = not success
        if not success:
            self.is_step_deployed = False
        return success

    def _restore_initial_deployment(self, game_id: str) -> None:
        if game_id and not self.apply_deployment(game_id, to_deploy_ids=self.initial_active_ids):
            error = self.deployer.last_error
            raise RuntimeError("Could not restore the original mod deployment") from error

    def abort_bisection(self, game_id: str) -> bool:
        """Abort bisection and restore initial active mods."""
        logger.info("Bisection aborted by user, reverting to initial active mods")
        if not self.apply_deployment(game_id, to_deploy_ids=self.initial_active_ids):
            return False
        self.culprit_mod_uid = None
        self.stage = BisectorStage.ABORTED
        return True

    def _identify_core_frameworks(self, game_id: str, local_mods: list[dict[str, Any]]) -> set[str]:
        """Identify mods that must be pinned as core engine frameworks."""
        core_ids: set[str] = set()
        if self.dependency_service and hasattr(self.dependency_service, "get_core_mod_uids"):
            try:
                core_ids = set(
                    self.dependency_service.get_core_mod_uids(game_id, local_mods=local_mods)
                )
            except Exception as e:
                logger.debug("Failed querying core mod IDs from dependency service: %s", e)

        # Fallback check for core_engine tier in local mods metadata
        if not core_ids:
            for m in local_mods:
                tier = str(m.get("tier", "")).lower()
                if tier == "core_engine":
                    mod_uid = str(m.get("mod_uid") or "")
                    if mod_uid:
                        core_ids.add(mod_uid)

        return core_ids

    def _get_mod_title(self, mod_uid: str, *, allow_disk_probe: bool = True) -> str:
        """Look up mod title from cached metadata, manager, or fallback to ID."""
        if not mod_uid:
            return "Unknown Mod"
        if mod_uid in self.mod_metadata:
            return self.mod_metadata[mod_uid][1]
        title = (
            self._lookup_mod_title(mod_uid)
            if allow_disk_probe
            else self._title_lookup_cache.get(mod_uid)
        )
        return title or f"Mod {mod_uid}"

    def _lookup_mod_title(self, mod_uid: str) -> str | None:
        """Read and cache the manager's title or a missing-title result."""
        if not self.game_id or not self.manager or not hasattr(self.manager, "get_mod_title"):
            return None
        if mod_uid not in self._title_lookup_cache:
            try:
                title = self.manager.get_mod_title(self.game_id, mod_uid)
            except Exception as e:
                logger.debug("Failed looking up mod title for %s: %s", mod_uid, e)
                return None
            self._title_lookup_cache[mod_uid] = title if title and title != mod_uid else None
        return self._title_lookup_cache[mod_uid]

    def _get_mod_titles(self, mod_uids: set[str] | list[str]) -> list[str]:
        """Look up titles for a collection of mod IDs."""
        return [self._get_mod_title(mid) for mid in sorted(list(mod_uids))]

    def _get_mod_entries(
        self, mod_uids: set[str] | list[str], *, allow_disk_probe: bool = True
    ) -> list[tuple[str, str]]:
        """Look up (mod_uid, title) tuples for a collection of mod IDs."""
        return [
            (mid, self._get_mod_title(mid, allow_disk_probe=allow_disk_probe))
            for mid in sorted(mod_uids)
        ]

    # ── State Serialization & Deserialization ───────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        """Serialize bisector state to dictionary."""
        return self.state.to_dict()

    @classmethod
    def from_dict(
        cls,
        d: dict[str, Any],
        manager: Any,
        dependency_service: DependencyService | None = None,
        resolution_hook_fn: Callable[..., Any] | None = None,
    ) -> BisectorEngine:
        """Deserialize bisector state from dictionary."""
        restored_state = BisectorState.from_dict(d)
        engine = cls(
            manager=manager,
            dependency_service=dependency_service,
            resolution_hook_fn=resolution_hook_fn,
            state=restored_state,
        )
        if (
            engine.total_estimated_steps <= 0
            and engine.step_number > 0
            and engine.stage not in (BisectorStage.COMPLETE, BisectorStage.ABORTED)
        ):
            engine.total_estimated_steps = engine._estimate_total_steps()
        return engine
