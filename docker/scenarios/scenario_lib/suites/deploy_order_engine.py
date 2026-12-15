"""Duna Mod Manager — Deploy Order Benchmark Suite.

Executes load order discovery, filesystem prefix relinking, tier reordering,
transactional order index normalization, and filesystem redeployment benchmarks.
Evaluates production deploy-order mutation and relinking services without
claiming DAG resolution or topological sorting.
"""

from __future__ import annotations

import time
from typing import Any

from docker.scenarios.scenario_lib.benchmark_results import operation_throughput
from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import DeployOrderTier
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.utils.timing import SubsystemMeasurement


def run_deploy_order_benchmark(
    db_mgr: DatabaseManager,
    conn_mgr: ConnectionManager,
    test_mods: list[Any],
    conflict_report: Any = None,
    game_domain: str = "benchgame",
    *,
    manager: ModManager,
) -> dict[str, dict[str, Any]]:
    """Execute load order discovery, relinking, reordering, reset index, and redeploy benchmarks."""
    plugin = plugin_registry.find_plugin(game_domain)
    if plugin is None:
        raise ValueError(f"Game '{game_domain}' is not registered in plugin registry")

    metrics: dict[str, dict[str, Any]] = {}

    deploy_svc = manager.deploy_order_service

    prof = db_mgr.profiles.ensure_default_profile(game_domain)
    prof_id = prof["profile_id"] if prof else "default"

    # Setup completely ordered mod set outside timed operations:
    # Identify orderable mods and partition them into HEAD and TAIL tiers
    local_mods = manager.get_local_mods(game_domain)

    orderable_mods = [
        m
        for m in local_mods
        if deploy_svc.has_orderable_files(
            game_domain,
            str(m.get("mod_uid")),
            title=str(m.get("title") or m.get("name") or ""),
        )
    ]
    if test_mods and len(orderable_mods) == 0:
        raise RuntimeError(
            f"Deploy order discovery found no orderable mods for {game_domain} "
            f"(expected files matching {plugin.deploy_order.target_patterns})"
        )

    half = len(orderable_mods) // 2
    head_mods = orderable_mods[:half]
    tail_mods = orderable_mods[half:]

    initial_orders: list[tuple[str, str, int, int]] = []
    for idx, m in enumerate(head_mods):
        mid = str(m["mod_uid"])
        tier_idx = idx + 1
        ord_idx = 100 + (tier_idx * 10)
        initial_orders.append((mid, DeployOrderTier.HEAD, tier_idx, ord_idx))

    for idx, m in enumerate(tail_mods):
        mid = str(m["mod_uid"])
        tier_idx = idx + 1
        ord_idx = 9000 + (tier_idx * 10)
        initial_orders.append((mid, DeployOrderTier.TAIL, tier_idx, ord_idx))

    db_mgr.deploy_order.set_batch_mod_orders(game_domain, prof_id, initial_orders)

    # 1. Deploy Order Discovery & Population (cold initial discovery)
    with SubsystemMeasurement() as resources_t_disc:
        t0_disc = time.perf_counter()
        ordered_items = deploy_svc.get_ordered_mods(
            game_domain, profile_id=prof_id, populate_missing=True
        )
        t_disc = time.perf_counter() - t0_disc

    if test_mods and len(ordered_items) == 0:
        raise RuntimeError(
            f"Deploy order discovery returned 0 mods for {game_domain} "
            f"(expected {len(orderable_mods)})"
        )

    metrics["Deploy Order Discovery"] = {
        "count": len(ordered_items),
        "unit": f"mods ({len(head_mods)} head, {len(tail_mods)} tail)",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": t_disc,
        "throughput": operation_throughput(len(ordered_items), t_disc),
        **resources_t_disc.as_metrics(),
    }

    # 2. Deploy Order Prefix Relinking (Initial Filesystem I/O)
    with SubsystemMeasurement() as resources_t_relink:
        t0_relink = time.perf_counter()
        relinked_map = deploy_svc.relink_all_orders(game_domain, profile_id=prof_id)
        t_relink = time.perf_counter() - t0_relink
    total_relinked_links = sum(len(links) for links in relinked_map.values())
    metrics["Deploy Order Relink (I/O)"] = {
        "count": len(relinked_map),
        "unit": f"mods ({total_relinked_links} links)",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": t_relink,
        "throughput": operation_throughput(len(relinked_map), t_relink),
        **resources_t_relink.as_metrics(),
    }

    # 3. Deploy Order Reorder (Tier In-Memory & DB Reorder)
    head_ids = [str(m["mod_uid"]) for m in head_mods]
    tail_ids = [str(m["mod_uid"]) for m in tail_mods]
    with SubsystemMeasurement() as resources_t_reorder:
        t0_reorder = time.perf_counter()
        step = plugin.deploy_order.step_size
        if step <= 0:
            step = 10
        for tier, base, mod_uids in (
            (DeployOrderTier.HEAD, 100, head_ids),
            (DeployOrderTier.TAIL, 9000, tail_ids),
        ):
            orders = [
                (uid, tier, index + 1, base + index * step)
                for index, uid in enumerate(reversed(mod_uids))
            ]
            deploy_svc.apply_deploy_orders(
                game_domain, orders, profile_id=prof_id, auto_relink=False
            )
        t_reorder = time.perf_counter() - t0_reorder
    metrics["Deploy Order Reorder"] = {
        "count": len(ordered_items),
        "unit": f"mods ({len(head_ids)} head, {len(tail_ids)} tail)",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": t_reorder,
        "throughput": operation_throughput(len(ordered_items), t_reorder),
        **resources_t_reorder.as_metrics(),
    }

    # 4. Deploy Order Reset Order Index (Normalization via production transactional service)
    with SubsystemMeasurement() as resources_t_renum:
        t0_renum = time.perf_counter()
        deploy_svc.renumber_orders(game_domain, profile_id=prof_id, step_size=10, auto_relink=False)
        t_renum = time.perf_counter() - t0_renum
    metrics["Deploy Order Reset Order Index"] = {
        "count": len(ordered_items),
        "unit": "mods",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": t_renum,
        "throughput": operation_throughput(len(ordered_items), t_renum),
        **resources_t_renum.as_metrics(),
    }

    # 5. Deploy Order Redeploy (Filesystem I/O Relinking after Order Changes)
    with SubsystemMeasurement() as resources_t_redeploy:
        t0_redeploy = time.perf_counter()
        redeployed_map = deploy_svc.relink_all_orders(game_domain, profile_id=prof_id)
        t_redeploy = time.perf_counter() - t0_redeploy
    total_redeployed_links = sum(len(links) for links in redeployed_map.values())
    metrics["Deploy Order Redeploy (I/O)"] = {
        "count": len(redeployed_map),
        "unit": f"mods ({total_redeployed_links} links)",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": t_redeploy,
        "throughput": operation_throughput(len(redeployed_map), t_redeploy),
        **resources_t_redeploy.as_metrics(),
    }

    metrics["_meta"] = {
        "count": len(ordered_items),
        "scope": "order_discovery_and_relink",
        "head_mods": len(head_mods),
        "tail_mods": len(tail_mods),
        "relinked_mods": len(redeployed_map),
        "relinked_links": total_redeployed_links,
    }

    return metrics
