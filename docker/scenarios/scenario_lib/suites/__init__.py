"""Duna Mod Manager — Modular Benchmark Suites Package.

Contains modular engine and UI benchmarking suites for staging, deployment,
load order resolution, recipes, bisection engine, game switching,
and UI main-loop responsiveness.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from docker.scenarios.scenario_lib.suites.activity_feed_ui import (
        run_activity_feed_ui_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.analytics_engine import (
        run_analytics_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.analytics_ui import (
        run_analytics_ui_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.bisect_engine import (
        run_bisect_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.dependency_analyzer_ui import (
        run_dependency_analyzer_ui_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.deploy_order_engine import (
        run_deploy_order_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.deploy_order_ui import (
        run_deploy_order_ui_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.game_switch_engine import (
        run_game_switch_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.game_switch_ui import (
        run_game_switch_ui_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.recipes_engine import (
        run_recipes_benchmark,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "run_analytics_benchmark": "docker.scenarios.scenario_lib.suites.analytics_engine",
    "run_bisect_benchmark": "docker.scenarios.scenario_lib.suites.bisect_engine",
    "run_deploy_order_benchmark": "docker.scenarios.scenario_lib.suites.deploy_order_engine",
    "run_game_switch_benchmark": "docker.scenarios.scenario_lib.suites.game_switch_engine",
    "run_recipes_benchmark": "docker.scenarios.scenario_lib.suites.recipes_engine",
    "run_activity_feed_ui_benchmark": "docker.scenarios.scenario_lib.suites.activity_feed_ui",
    "run_analytics_ui_benchmark": "docker.scenarios.scenario_lib.suites.analytics_ui",
    "run_dependency_analyzer_ui_benchmark": (
        "docker.scenarios.scenario_lib.suites.dependency_analyzer_ui"
    ),
    "run_deploy_order_ui_benchmark": "docker.scenarios.scenario_lib.suites.deploy_order_ui",
    "run_game_switch_ui_benchmark": "docker.scenarios.scenario_lib.suites.game_switch_ui",
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        module = importlib.import_module(_LAZY_EXPORTS[name])
        val = getattr(module, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))


__all__ = [
    "run_activity_feed_ui_benchmark",
    "run_analytics_benchmark",
    "run_analytics_ui_benchmark",
    "run_bisect_benchmark",
    "run_dependency_analyzer_ui_benchmark",
    "run_deploy_order_benchmark",
    "run_deploy_order_ui_benchmark",
    "run_game_switch_benchmark",
    "run_game_switch_ui_benchmark",
    "run_recipes_benchmark",
]
