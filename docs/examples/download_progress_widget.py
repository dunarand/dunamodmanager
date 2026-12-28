#!/usr/bin/env python3
"""Example external widget adapter for Duna Mod Manager download progress.

Combines ``dmm game list --available --json`` (game display names and artwork paths)
with ``dmm download watch --json --reconnect`` (live NDJSON download stream) to
emit widget-ready JSON packets for Waybar, Polybar, or custom desktop applets.

Usage:
    ./download_progress_widget.py            # compact NDJSON (widget-friendly)
    ./download_progress_widget.py --pretty   # human-readable live terminal view
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from typing import Any


def resolve_dmm_command() -> list[str]:
    """Locate the ``dmm`` CLI on PATH, falling back to ``python -m dunamodmanager.cli``."""
    if found := shutil.which("dmm"):
        return [found]
    return [sys.executable, "-m", "dunamodmanager.cli"]


def format_bytes(num_bytes: float) -> str:
    value = float(max(0.0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} TiB"


def format_eta(seconds: float | None) -> str | None:
    if seconds is None or seconds < 0:
        return None
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def load_game_catalog(dmm_cmd: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch all games and map game_domain -> display_name, icon_path, cover_image_path."""
    proc = subprocess.run(
        [*dmm_cmd, "game", "list", "--available", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    catalog: dict[str, dict[str, Any]] = {}
    for game in payload.get("data", {}).get("games", []):
        domain = game.get("game_domain")
        if not domain:
            continue
        catalog[domain] = {
            "game_domain": domain,
            "display_name": game.get("display_name") or domain,
            "icon_path": game.get("icon_path"),
            "cover_image_path": game.get("cover_image_path"),
            "configured": bool(game.get("configured", False)),
            "active": bool(game.get("active", False)),
        }
    return catalog


def build_widget_packet(
    frame: dict[str, Any],
    active_jobs: dict[str, dict[str, Any]],
    catalog: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Combine live download state with game metadata into a widget-ready packet."""
    running = bool(frame.get("running", False))
    summary = frame.get("summary") or {}

    grouped: dict[str, list[dict[str, Any]]] = {}
    for job in active_jobs.values():
        grouped.setdefault(job.get("game_domain", "unknown"), []).append(job)

    games_out: list[dict[str, Any]] = []
    for domain, jobs in grouped.items():
        meta = catalog.get(
            domain,
            {
                "game_domain": domain,
                "display_name": domain,
                "icon_path": None,
                "cover_image_path": None,
            },
        )
        total_dl = sum(int(j.get("downloaded_bytes") or 0) for j in jobs)
        unknown_total = any(int(j.get("total_bytes") or 0) <= 0 for j in jobs)
        total_sz = sum(
            int(j.get("total_bytes") or 0) for j in jobs if int(j.get("total_bytes") or 0) > 0
        )
        speed = sum(
            float(j.get("speed_bytes_per_sec") or 0.0)
            for j in jobs
            if j.get("status") == "Downloading"
        )
        pct = (
            round((total_dl / total_sz) * 100.0, 1)
            if (not unknown_total and total_sz > 0)
            else None
        )
        eta = ((total_sz - total_dl) / speed) if (pct is not None and speed > 0) else None
        games_out.append(
            {
                "game_domain": domain,
                "display_name": meta["display_name"],
                "icon_path": meta["icon_path"],
                "cover_image_path": meta["cover_image_path"],
                "active_count": len(jobs),
                "progress_percent": pct,
                "speed_bytes_per_sec": speed,
                "speed_human": f"{format_bytes(speed)}/s",
                "eta_human": format_eta(eta),
                "jobs": [
                    {
                        "request_id": j.get("request_id"),
                        "title": j.get("title") or j.get("filename") or j.get("mod_uid"),
                        "status": j.get("status"),
                        "progress_percent": round(float(j["progress"]) * 100.0, 1)
                        if isinstance(j.get("progress"), (int, float))
                        else None,
                        "downloaded_human": format_bytes(int(j.get("downloaded_bytes") or 0)),
                        "total_human": format_bytes(int(j.get("total_bytes") or 0))
                        if int(j.get("total_bytes") or 0) > 0
                        else "?",
                        "speed_human": (
                            f"{format_bytes(float(j.get('speed_bytes_per_sec') or 0.0))}/s"
                        ),
                        "eta_human": format_eta(j.get("eta_seconds")),
                    }
                    for j in jobs
                ],
            }
        )

    overall_progress = summary.get("progress")
    overall_pct = (
        round(float(overall_progress) * 100.0, 1)
        if isinstance(overall_progress, (int, float))
        else None
    )
    overall_speed = float(summary.get("total_speed_bytes_per_sec") or 0.0)
    active_count = int(summary.get("active_count") or 0)

    if not running:
        text = "DMM offline"
    elif active_count == 0:
        text = "No active downloads"
    elif overall_pct is not None:
        text = f"Downloading ({active_count}) {overall_pct:.1f}% • {format_bytes(overall_speed)}/s"
    else:
        text = f"Downloading ({active_count}) • {format_bytes(overall_speed)}/s"

    return {
        "running": running,
        "event": frame.get("event"),
        "text": text,
        "summary": {
            "active_count": active_count,
            "downloading_count": int(summary.get("downloading_count") or 0),
            "queued_count": int(summary.get("queued_count") or 0),
            "paused_count": int(summary.get("paused_count") or 0),
            "progress_percent": overall_pct,
            "speed_human": f"{format_bytes(overall_speed)}/s",
            "eta_human": format_eta(summary.get("eta_seconds")),
        },
        "games": games_out,
    }


def render_pretty(packet: dict[str, Any]) -> str:
    lines = [f"=== {packet['text']} (event={packet['event']}) ==="]
    for game in packet["games"]:
        pct = f"{game['progress_percent']:.1f}%" if game["progress_percent"] is not None else "?%"
        icon = game["icon_path"] or "(no icon)"
        lines.append(
            f"  [icon: {icon}] {game['display_name']} — {pct} @ {game['speed_human']}"
            + (f" (ETA {game['eta_human']})" if game["eta_human"] else "")
        )
        for job in game["jobs"]:
            jpct = (
                f"{job['progress_percent']:.1f}%" if job["progress_percent"] is not None else "?%"
            )
            lines.append(
                f"      • [{job['status']}] {job['title']}: "
                f"{job['downloaded_human']} / {job['total_human']} ({jpct}, {job['speed_human']})"
            )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Print human-readable packets instead of single-line NDJSON",
    )
    args = parser.parse_args()

    dmm_cmd = resolve_dmm_command()
    catalog = load_game_catalog(dmm_cmd)
    active_jobs: dict[str, dict[str, Any]] = {}

    proc = subprocess.Popen(
        [*dmm_cmd, "download", "watch", "--json", "--reconnect"],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            stripped = line.strip()
            if not stripped:
                continue
            frame = json.loads(stripped)
            event = frame.get("event")

            if event == "snapshot":
                active_jobs = {
                    j["request_id"]: j
                    for j in frame.get("jobs", [])
                    if isinstance(j, dict) and "request_id" in j
                }
            elif event == "job_updated":
                job = frame.get("job")
                if isinstance(job, dict) and "request_id" in job:
                    if job.get("status") in ("Queued", "Downloading", "Paused"):
                        active_jobs[job["request_id"]] = job
                        domain = job.get("game_domain")
                        if domain and domain not in catalog:
                            catalog = load_game_catalog(dmm_cmd)
                    else:
                        active_jobs.pop(job["request_id"], None)
            elif event == "job_removed":
                req_id = frame.get("request_id")
                if isinstance(req_id, str):
                    active_jobs.pop(req_id, None)
            elif event in ("shutdown", "disconnected"):
                active_jobs.clear()

            packet = build_widget_packet(frame, active_jobs, catalog)
            if args.pretty:
                print(render_pretty(packet), flush=True)
            else:
                print(json.dumps(packet, ensure_ascii=False), flush=True)
    except KeyboardInterrupt:
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
