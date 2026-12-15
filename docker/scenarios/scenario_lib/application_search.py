"""Search-entry debounce and category facet actions on the application library."""

from docker.scenarios.scenario_lib.application_interactions import (
    application_session,
    category_check,
    model_items,
)
from docker.scenarios.scenario_lib.suites.deploy_order_ui import phase


def run_application_search(env, watchdog, count, extract_mode="mock"):
    metrics = {}
    workloads = []
    with application_session(env, watchdog, count, extract_mode, workloads) as (
        window,
        operations,
        contexts,
    ):
        expected = contexts[0][2]
        view = window.mod_column_view
        model = view.filter_model

        def result_ids():
            return sorted(item.mod_uid for item in model_items(model))

        for query, name in (
            ("000000", "Application Search (Match)"),
            ("__no_matching_entry__", "Application Search (No Match)"),
            ("", "Application Search (Clear)"),
        ):
            wanted = sorted(uid for uid, data in expected.items() if query in data["title"].lower())
            observation = operations.measure(
                lambda q=query: window.search_entry.set_text(q),
                lambda q=query, ids=wanted: (
                    (view.search_filter.get_search() or "") == q
                    and model.get_pending() == 0
                    and result_ids() == ids
                ),
            )
            actual = result_ids()
            if actual != wanted:
                raise AssertionError("Application query membership differs from fixture")
            metrics[name] = {
                **phase(observation, len(expected), "items (search-entry action)"),
                "fixture_mode": extract_mode,
                "query": query,
                "result_ids": actual,
            }
        category = "Interaction Included"
        check = category_check(window, category)
        facet_ids = sorted(uid for uid, data in expected.items() if data["categories"] == category)
        observation = operations.measure(
            lambda: check.set_active(True),
            lambda: (
                window.filter_panel.active_category_filters == {category}
                and model.get_pending() == 0
                and result_ids() == facet_ids
            ),
        )
        actual = result_ids()
        if actual != facet_ids:
            raise AssertionError("Application category membership differs from fixture")
        metrics["Application Category Facet"] = {
            **phase(observation, len(expected), "items (category checkbox action)"),
            "fixture_mode": extract_mode,
            "category": category,
            "result_ids": actual,
        }
    from docker.scenarios.scenario_lib.benchmark_results import combine_workloads

    metrics["_meta"] = combine_workloads(workloads, "application_search_whole_text_and_category")
    return metrics
