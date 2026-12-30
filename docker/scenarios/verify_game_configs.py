#!/usr/bin/env python3
"""Headless offline game-configuration compatibility verifier for DMM Docker dev environment.

Usage:
    ./docker/run.sh verify-games
    ./docker/run.sh verify-games --games cyberpunk2077 hollowknightsilksong
    ./docker/run.sh verify-games --json -o /tmp/game_compat.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
src_dir = REPO_ROOT / "src"
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from docker.scenarios.scenario_lib.game_compat import (  # noqa: E402
    DEFAULT_CATALOG_DIR,
    GameCompatReport,
    load_compat_catalog,
    verify_game_config,
)
from dunamodmanager.core.plugins.registry import plugin_registry  # noqa: E402


def check_container_environment() -> None:
    """Ensure execution is strictly inside Docker container to prevent host pollution."""
    if os.environ.get("DMM_DEV_CONTAINER") != "1" and not os.environ.get("DMM_DEV_ALLOW_HOST"):
        sys.stderr.write(
            "\n[FATAL] Host Environment Protection Guard:\n"
            "verify_game_configs.py seeds synthetic Steam libraries, Proton prefixes, "
            "and mod archives.\n"
            "Run it inside the isolated offline Docker container via:\n"
            "  ./docker/run.sh verify-games\n\n"
            "To override this check for sandboxed local testing, set DMM_DEV_ALLOW_HOST=1.\n\n"
        )
        sys.exit(1)


def _print_summary(reports: list[GameCompatReport], elapsed_s: float) -> None:
    print(f"\n=== Game Config Compatibility Report ({elapsed_s:.2f}s) ===")
    for report in reports:
        status = "PASS" if report.passed else "FAIL"
        total = len(report.checks)
        failed = len(report.failed_checks)
        xfailed = len(report.xfail_checks)
        xfail_note = f", {xfailed} xfail" if xfailed else ""
        print(
            f"  [{status}] {report.domain} ({report.display_name}) — "
            f"{total - failed - xfailed}/{total} passed{xfail_note}"
        )
        for check in report.xfail_checks:
            print(f"      XFAIL [{check.category}] {check.name}: {check.xfail_reason}")
        for check in report.failed_checks:
            print(f"      FAIL [{check.category}] {check.name}:")
            for err in check.errors:
                print(f"        - {err}")

    passed_games = sum(1 for r in reports if r.passed)
    total_checks = sum(len(r.checks) for r in reports)
    failed_checks = sum(len(r.failed_checks) for r in reports)
    xfail_checks = sum(len(r.xfail_checks) for r in reports)
    xfail_summary = f", {xfail_checks} xfail" if xfail_checks else ""
    print(
        f"\nSummary: {passed_games}/{len(reports)} games passed, "
        f"{total_checks - failed_checks - xfail_checks}/{total_checks} "
        f"checks passed{xfail_summary}."
    )


def main(argv: list[str] | None = None) -> int:
    check_container_environment()

    parser = argparse.ArgumentParser(
        description="Run headless offline game-config compatibility checks"
    )
    parser.add_argument(
        "--games",
        nargs="+",
        default=None,
        help="Specific game domains to verify (defaults to all games defined in the catalog)",
    )
    parser.add_argument(
        "--all-plugins",
        action="store_true",
        help=(
            "Verify all bundled non-generic plugins "
            "(using catalog cases where defined plus common checks)"
        ),
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        default=DEFAULT_CATALOG_DIR,
        help="Path to directory of per-game YAML catalogs (or a single YAML catalog file)",
    )
    parser.add_argument(
        "--secondary-dir",
        type=Path,
        default=Path("/mnt/secondary_drive"),
        help="Secondary filesystem mount for cross-device fallback verification",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report to stdout (or --output file)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write JSON report to this path",
    )
    args = parser.parse_args(argv)

    catalog = load_compat_catalog(args.catalog)

    if args.all_plugins:
        domains = sorted(p.domain_name for p in plugin_registry.get_all_plugins())
    elif args.games:
        domains = [g.strip().lower() for g in args.games]
    else:
        domains = sorted((catalog.get("games") or {}).keys())

    if not domains:
        print("No target games selected.", file=sys.stderr)
        return 1

    start = time.monotonic()
    reports: list[GameCompatReport] = []
    for domain in domains:
        reports.append(
            verify_game_config(
                domain,
                catalog,
                secondary_base=args.secondary_dir,
            )
        )
    elapsed_s = time.monotonic() - start

    payload: dict[str, Any] = {
        "elapsed_s": round(elapsed_s, 3),
        "all_passed": all(r.passed for r in reports),
        "games": [r.to_dict() for r in reports],
    }

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        _print_summary(reports, elapsed_s)

    return 0 if payload["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
