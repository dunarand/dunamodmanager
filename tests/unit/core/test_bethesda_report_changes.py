"""Only new or worsened load-order findings belong to an enable warning."""

import pytest

from dunamodmanager.core.services.bethesda.models import LoadOrderValidationReport


def test_dependency_differences_ignore_case_and_missing_disabled_classification():
    previous = LoadOrderValidationReport(
        missing_masters={"Existing.esp": ["Absent.esm"]},
        out_of_order_masters={"Patch.esp": ["Parent.esp"]},
    )
    current = LoadOrderValidationReport(
        disabled_masters={"EXISTING.ESP": ["ABSENT.ESM"]},
        missing_masters={"New.esp": ["NewRequired.esm"]},
        out_of_order_masters={"PATCH.ESP": ["PARENT.ESP"], "New.esp": ["Second.esm"]},
    )
    changes = current.new_errors_since(previous)
    assert changes.disabled_masters == {}
    assert changes.missing_masters == {"New.esp": ["NewRequired.esm"]}
    assert changes.out_of_order_masters == {"New.esp": ["Second.esm"]}
    assert changes.has_only_dependency_errors
    assert current.disabled_masters  # The complete health report remains intact.


@pytest.mark.parametrize("kind", ["full", "light", "medium"])
@pytest.mark.parametrize("increase", [0, 1])
def test_preexisting_slot_overflow_only_blocks_when_it_worsens(kind, increase):
    options = {f"{kind}_plugin_count": 4, f"{kind}_plugin_limit": 2}
    if kind == "medium":
        options["medium_plugins_supported"] = True
    previous = LoadOrderValidationReport(**options)
    options[f"{kind}_plugin_count"] = 4 + increase
    current = LoadOrderValidationReport(**options)
    changes = current.new_errors_since(previous)
    assert changes.has_fatal_errors is bool(increase)
    assert getattr(changes, f"{kind}_plugin_count") == 4 + increase
    assert current.has_fatal_errors


def test_new_limit_violation_is_not_suppressed_by_unchanged_counts():
    previous = LoadOrderValidationReport(full_plugin_count=3, full_plugin_limit=4)
    current = LoadOrderValidationReport(full_plugin_count=3, full_plugin_limit=2)
    assert current.new_errors_since(previous).is_over_full_limit


def test_unchanged_cycles_and_corrupt_headers_do_not_block_an_unrelated_action():
    previous = LoadOrderValidationReport(
        cycles=[["First.esp", "Second.esp", "First.esp"]],
        malformed_headers={"Broken.esp": "old diagnostic"},
    )
    current = LoadOrderValidationReport(
        cycles=[["SECOND.ESP", "FIRST.ESP", "SECOND.ESP"]],
        malformed_headers={"BROKEN.ESP": "same broken file through a different path"},
    )
    assert not current.new_errors_since(previous).has_fatal_errors
    current.malformed_headers["New.esp"] = "corrupt"
    changes = current.new_errors_since(previous)
    assert changes.malformed_headers == {"New.esp": "corrupt"}
    assert changes.has_fatal_errors and not changes.has_only_dependency_errors
