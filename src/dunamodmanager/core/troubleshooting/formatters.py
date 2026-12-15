"""Presentation prompt and message formatters for troubleshooting bisector steps."""

from __future__ import annotations

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.troubleshooting.state import BisectorStage


def get_step_prompt_title(
    stage: BisectorStage,
    step_number: int = 1,
    testing_complement: bool = False,
    culprit_title: str = "",
) -> str:
    """Return human-readable title for the current bisection stage/step."""
    if stage == BisectorStage.STAGE_0_VANILLA:
        return translate("ui.troubleshooting.prompts.titles.stage_0_vanilla")
    if stage == BisectorStage.STAGE_0_TRIAGE:
        return translate("ui.troubleshooting.prompts.titles.stage_0_triage")
    if stage == BisectorStage.STAGE_0_PREREQ_BISECT:
        return translate(
            "ui.troubleshooting.prompts.titles.stage_0_prereq_bisect",
            step=step_number,
        )
    if stage == BisectorStage.STAGE_1_FRAMEWORK:
        return translate("ui.troubleshooting.prompts.titles.stage_1_framework")
    if stage == BisectorStage.STAGE_SCOPE_CONFIG:
        return translate("ui.troubleshooting.prompts.titles.stage_scope_config")
    if stage == BisectorStage.STAGE_2_BISECTION:
        if testing_complement:
            return translate(
                "ui.troubleshooting.prompts.titles.stage_2_bisection_complement",
                step=step_number,
            )
        return translate(
            "ui.troubleshooting.prompts.titles.stage_2_bisection",
            step=step_number,
        )
    if stage == BisectorStage.STAGE_ISOLATED_VERIFY:
        culprit = culprit_title or translate("ui.troubleshooting.prompts.titles.candidate_default")
        return translate(
            "ui.troubleshooting.prompts.titles.stage_isolated_verify",
            culprit=culprit,
        )
    if stage == BisectorStage.STAGE_COMBINED_VERIFY:
        return translate("ui.troubleshooting.prompts.titles.stage_combined_verify")
    if stage == BisectorStage.STAGE_ISOLATED_CONTROL:
        return translate("ui.troubleshooting.prompts.titles.stage_isolated_control")
    if stage == BisectorStage.STAGE_CONFLICT_MINIMIZE:
        if testing_complement:
            return translate(
                "ui.troubleshooting.prompts.titles.stage_conflict_minimize_complement",
                step=step_number,
            )
        return translate(
            "ui.troubleshooting.prompts.titles.stage_conflict_minimize",
            step=step_number,
        )
    if stage == BisectorStage.STAGE_CONFLICT_CONFIRM:
        return translate(
            "ui.troubleshooting.prompts.titles.stage_conflict_confirm",
            step=step_number,
        )
    return translate("ui.troubleshooting.prompts.titles.default_step")


def get_step_prompt_message(
    stage: BisectorStage,
    deployed: bool = False,
    tested_count: int = 0,
    total_active_count: int = 0,
    core_framework_count: int = 0,
    candidate_count: int = 0,
    tested_candidate_count: int = 0,
    pinned_count: int = 0,
    excluded_count: int = 0,
    testing_complement: bool = False,
    culprit_title: str = "",
) -> str:
    """Return instructions tailored to whether mods are currently applied to disk."""
    if stage == BisectorStage.STAGE_0_VANILLA:
        if deployed:
            return translate("ui.troubleshooting.prompts.messages.stage_0_vanilla_deployed")
        return translate("ui.troubleshooting.prompts.messages.stage_0_vanilla_undeployed")
    if stage == BisectorStage.STAGE_0_TRIAGE:
        return translate("ui.troubleshooting.prompts.messages.stage_0_triage")
    if stage == BisectorStage.STAGE_0_PREREQ_BISECT:
        if deployed:
            return translate(
                "ui.troubleshooting.prompts.messages.stage_0_prereq_bisect_deployed",
                tested=tested_count,
                total=total_active_count,
            )
        return translate(
            "ui.troubleshooting.prompts.messages.stage_0_prereq_bisect_undeployed",
            tested=tested_count,
            total=total_active_count,
        )
    if stage == BisectorStage.STAGE_1_FRAMEWORK:
        if deployed:
            return translate(
                "ui.troubleshooting.prompts.messages.stage_1_framework_deployed",
                count=core_framework_count,
            )
        return translate(
            "ui.troubleshooting.prompts.messages.stage_1_framework_undeployed",
            count=core_framework_count,
        )
    if stage == BisectorStage.STAGE_SCOPE_CONFIG:
        return translate(
            "ui.troubleshooting.prompts.messages.stage_scope_config",
            candidates=candidate_count,
            pinned=pinned_count,
            excluded=excluded_count,
        )
    if stage == BisectorStage.STAGE_2_BISECTION:
        if testing_complement:
            if deployed:
                return translate(
                    "ui.troubleshooting.prompts.messages.stage_2_bisection_complement_deployed",
                    count=tested_candidate_count,
                )
            return translate(
                "ui.troubleshooting.prompts.messages.stage_2_bisection_complement_undeployed",
                count=tested_candidate_count,
            )
        if deployed:
            return translate(
                "ui.troubleshooting.prompts.messages.stage_2_bisection_deployed",
                tested=tested_candidate_count,
                total=candidate_count,
            )
        return translate(
            "ui.troubleshooting.prompts.messages.stage_2_bisection_undeployed",
            tested=tested_candidate_count,
            total=candidate_count,
        )
    if stage == BisectorStage.STAGE_ISOLATED_VERIFY:
        culprit = culprit_title or translate("ui.troubleshooting.prompts.titles.candidate_default")
        if deployed:
            return translate(
                "ui.troubleshooting.prompts.messages.stage_isolated_verify_deployed",
                culprit=culprit,
            )
        return translate(
            "ui.troubleshooting.prompts.messages.stage_isolated_verify_undeployed",
            culprit=culprit,
        )
    if stage == BisectorStage.STAGE_COMBINED_VERIFY:
        return translate("ui.troubleshooting.prompts.messages.stage_combined_verify")
    if stage == BisectorStage.STAGE_ISOLATED_CONTROL:
        return translate(
            "ui.troubleshooting.prompts.messages.stage_isolated_control", culprit=culprit_title
        )
    if stage == BisectorStage.STAGE_CONFLICT_MINIMIZE:
        if deployed:
            return translate(
                "ui.troubleshooting.prompts.messages.stage_conflict_minimize_deployed",
                count=tested_candidate_count,
            )
        return translate(
            "ui.troubleshooting.prompts.messages.stage_conflict_minimize_undeployed",
            count=tested_candidate_count,
        )
    if stage == BisectorStage.STAGE_CONFLICT_CONFIRM:
        if deployed:
            return translate("ui.troubleshooting.prompts.messages.stage_conflict_confirm_deployed")
        return translate("ui.troubleshooting.prompts.messages.stage_conflict_confirm_undeployed")
    return ""
