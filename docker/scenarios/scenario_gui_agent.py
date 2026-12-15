#!/usr/bin/env python3
"""Interactive GUI runner and command agent for bounded scenario integration and verification."""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import json
import logging
import os
import socket
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

# Ensure repository root and src directory are on path
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("scenario_gui_agent")

from scripts.test_display import headless_display


def main() -> int:
    parser = argparse.ArgumentParser(description="Scenario GUI Integration Agent")
    parser.add_argument(
        "--ipc-dir",
        default="/home/dev/.gui_ipc",
        help="Directory used for command and status file exchanges",
    )
    args = parser.parse_args()

    ipc_dir = Path(args.ipc_dir).resolve()
    ipc_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(ipc_dir, 0o777)
    except OSError:
        pass

    # Clear prior stale IPC files
    for f in ipc_dir.glob("*.json"):
        f.unlink(missing_ok=True)

    status_file = ipc_dir / "status.json"
    status_file.write_text(json.dumps({"state": "booting"}), encoding="utf-8")
    try:
        os.chmod(status_file, 0o666)
    except OSError:
        pass

    with headless_display():
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        gi.require_version("Gdk", "4.0")
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf, GLib

        from dunamodmanager.core.config import config
        from dunamodmanager.core.dev import dev_harness
        from dunamodmanager.core.dev.catalog import get_scenario_state
        from dunamodmanager.core.downloader import downloader
        from dunamodmanager.core.image_cache import fetch_cover_image_async, is_valid_image
        from dunamodmanager.core.image_normalizer import normalize_image_from_file
        from dunamodmanager.core.plugins import plugin_registry
        from dunamodmanager.core.services.mod_metadata_sync import parse_and_fetch_mods
        from dunamodmanager.core.utils.process_identity import set_gui_process_identity
        from dunamodmanager.gui.app import DunaModManagerApp
        from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

        set_gui_process_identity()

        def handle_check_covers(app: DunaModManagerApp) -> dict[str, Any]:
            """Verify mod covers are served via archive server, are valid, and decode."""
            if app.win is None:
                raise RuntimeError("Application window is not initialized")
            manager = app.win.manager
            local_mods = manager.get_local_mods("cyberpunk2077")
            u01_mod = next((m for m in local_mods if "U01" in str(m.get("title", ""))), None)
            if not u01_mod:
                titles = [m.get("title") for m in local_mods]
                raise RuntimeError(f"Mod U01 not found in local mods (found: {titles})")

            pic_url = u01_mod.get("picture_url")
            if not pic_url:
                raise RuntimeError(f"Mod U01 missing picture_url: {u01_mod}")

            cover_event = threading.Event()
            resolved: list[Path | None] = []

            def _cb(p: Path | None) -> None:
                resolved.append(p)
                cover_event.set()

            fetch_cover_image_async(
                u01_mod["mod_uid"], pic_url, _cb, dispatcher=lambda f, arg: f(arg)
            )
            if not cover_event.wait(timeout=10.0):
                raise TimeoutError("Timed out waiting for cover image download")

            if not resolved or resolved[0] is None or not resolved[0].is_file():
                raise RuntimeError(f"Cover image fetch returned invalid path: {resolved}")

            cover_file = resolved[0]
            if not is_valid_image(cover_file):
                raise ValueError(f"Cover image is not a valid image file: {cover_file}")

            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(cover_file))
            if not pixbuf or pixbuf.get_width() <= 0 or pixbuf.get_height() <= 0:
                raise ValueError(f"Cover failed native GdkPixbuf decoding: {cover_file}")

            norm_pix = normalize_image_from_file(cover_file)
            if not norm_pix:
                raise ValueError(f"Cover failed normalization: {cover_file}")

            texture = pixbuf_to_texture(norm_pix)
            if not texture or texture.get_width() <= 0 or texture.get_height() <= 0:
                raise ValueError(f"Cover failed conversion to Gdk.Texture: {cover_file}")

            return {
                "cover_path": str(cover_file),
                "width": pixbuf.get_width(),
                "height": pixbuf.get_height(),
                "texture_width": texture.get_width(),
                "texture_height": texture.get_height(),
            }

        def handle_check_port_fallback(app: DunaModManagerApp) -> dict[str, Any]:
            """Verify archive server port fallback when default 8765 is occupied."""
            import requests

            dev_harness.stop_scenario_runtime()
            dummy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            dummy_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            dummy_sock.bind(("127.0.0.1", 8765))
            dummy_sock.listen(1)
            try:
                server_fb = dev_harness.setup_scenario_runtime()
                if not server_fb:
                    raise RuntimeError("Failed to restart scenario runtime for port fallback")
                fallback_port = dev_harness.archive_server_port
                if fallback_port == 8765 or fallback_port <= 0:
                    raise ValueError(f"Port fallback failed to bind non-8765 port: {fallback_port}")

                from dunamodmanager.core.api import nexus_client

                fb_links = nexus_client.get_download_link("cyberpunk2077", "900101", "1001")
                if not fb_links or f":{fallback_port}/" not in fb_links[0]["URI"]:
                    raise ValueError(
                        f"Download links did not adapt to fallback port {fallback_port}: {fb_links}"
                    )

                resp = requests.get(fb_links[0]["URI"], timeout=5.0)
                if resp.status_code != 200 or len(resp.content) == 0:
                    raise RuntimeError(
                        f"Archive download on fallback port failed with status {resp.status_code}"
                    )
            finally:
                dummy_sock.close()
                dev_harness.stop_scenario_runtime()
                restored = dev_harness.setup_scenario_runtime()
                if not restored:
                    raise RuntimeError(
                        "Failed to restore scenario runtime after port fallback test"
                    )

            return {
                "fallback_port": fallback_port,
                "restored_port": dev_harness.archive_server_port,
            }

        def handle_check_updates(app: DunaModManagerApp) -> dict[str, Any]:
            """Verify update detection after phase shift to published."""
            if app.win is None:
                raise RuntimeError("Application window is not initialized")
            dev_harness.sync_scenario_runtime()
            cat_path, phase = get_scenario_state()
            if phase != "published":
                raise ValueError(f"Expected scenario phase 'published', found '{phase}'")

            parse_and_fetch_mods("cyberpunk2077", force_fetch=True)
            local_mods = app.win.manager.get_local_mods("cyberpunk2077")
            u01_mod = next((m for m in local_mods if "U01" in str(m.get("title", ""))), None)
            if not u01_mod:
                raise RuntimeError("Mod U01 not found after update check")

            is_outdated = bool(u01_mod.get("is_outdated"))
            update_fid = str(u01_mod.get("update_file_id") or "")
            if not is_outdated:
                raise ValueError(f"Mod U01 not marked as outdated after phase shift: {u01_mod}")
            if update_fid != "1002":
                raise ValueError(f"Expected update_file_id '1002', got '{update_fid}'")

            return {
                "mod_uid": u01_mod["mod_uid"],
                "title": u01_mod.get("title"),
                "is_outdated": is_outdated,
                "latest_version": u01_mod.get("latest_version"),
                "update_file_id": update_fid,
            }

        def handle_download_and_install_update(app: DunaModManagerApp) -> dict[str, Any]:
            """Verify real download through downloader service and installation outcomes."""
            if app.win is None:
                raise RuntimeError("Application window is not initialized")
            manager = app.win.manager
            local_mods = manager.get_local_mods("cyberpunk2077")
            u01_mod = next((m for m in local_mods if "U01" in str(m.get("title", ""))), None)
            if not u01_mod:
                raise RuntimeError("Mod U01 not found")

            manager.handle_nxm_url("nxm://cyberpunk2077/mods/900101/files/1002")

            deadline = time.time() + 15.0
            dl_job = None
            while time.time() < deadline:
                dl_job = next((j for j in downloader.jobs if str(j.file_id) == "1002"), None)
                if dl_job and dl_job.status == "Completed":
                    break
                threading.Event().wait(0.05)

            if not dl_job or dl_job.status != "Completed":
                status_str = dl_job.status if dl_job else "None"
                err = dl_job.error_msg if dl_job else ""
                raise TimeoutError(
                    f"Download did not complete in time. Status: {status_str}, error: {err}"
                )

            dl_dir = config.get_game_download_dir("cyberpunk2077")
            target_archive = dl_dir / "U01_Streets_v1.1.0.zip"
            if not target_archive.is_file() or target_archive.stat().st_size <= 0:
                raise RuntimeError(f"Downloaded archive missing or empty: {target_archive}")

            manager.stage_mod(
                "cyberpunk2077",
                u01_mod["mod_uid"],
                u01_mod["title"],
                file_name="U01_Streets_v1.1.0.zip",
            )
            manager.enable_mod(
                "cyberpunk2077",
                u01_mod["mod_uid"],
                u01_mod["title"],
                file_name="U01_Streets_v1.1.0.zip",
            )

            status = manager.db.get_local_file_status("cyberpunk2077", "U01_Streets_v1.1.0.zip")
            if status != "Enabled":
                raise ValueError(f"Mod file status is '{status}', expected 'Enabled'")

            plugin = plugin_registry.find_plugin("cyberpunk2077")
            if not plugin or not plugin.deployment_root:
                raise RuntimeError("Cyberpunk 2077 plugin or deployment root not found")

            deployed_file = (
                Path(plugin.deployment_root) / "archive" / "pc" / "mod" / "u01_streets.archive"
            )
            if not deployed_file.exists():
                raise RuntimeError(f"Deployed mod file does not exist: {deployed_file}")

            return {
                "archive_size": target_archive.stat().st_size,
                "status": status,
                "deployed_file": str(deployed_file),
            }

        def handle_verify_scenario_switch(app: DunaModManagerApp) -> dict[str, Any]:
            """Verify runtime reconfigures server root and returns 200 on scenario switch."""
            import requests

            dev_harness.sync_scenario_runtime()
            if not dev_harness._scenario_active:
                raise RuntimeError("Scenario runtime is not active after switch")
            active_sc = dev_harness._active_scenario_name
            if active_sc != "deploy_order":
                raise ValueError(f"Expected active scenario 'deploy_order', got '{active_sc}'")

            from dunamodmanager.core.api import nexus_client

            links = nexus_client.get_download_link("cyberpunk2077", "900401", "4001")
            if not links:
                raise RuntimeError("No download links for deploy_order mod 900401 file 4001")

            url = links[0]["URI"]
            resp = requests.get(url, timeout=5.0)
            if resp.status_code != 200 or len(resp.content) == 0:
                code = resp.status_code
                raise RuntimeError(f"Download from new scenario root returned HTTP {code}")

            return {
                "scenario": dev_harness._active_scenario_name,
                "url": url,
                "status_code": resp.status_code,
            }

        def handle_verify_reset(app: DunaModManagerApp) -> dict[str, Any]:
            """Verify scenario reset deactivates runtime, stops server, and clears fake_api."""
            dev_harness.sync_scenario_runtime()
            cat_path, _ = get_scenario_state()
            if cat_path is not None:
                raise ValueError(f"Scenario state still active after reset: {cat_path}")
            if dev_harness._archive_server is not None:
                raise RuntimeError("Archive server still running after reset")
            if dev_harness._scenario_active:
                raise RuntimeError("Scenario active flag still True after reset")
            if dev_harness.fake_api:
                raise RuntimeError("dev_harness.fake_api still True after reset")

            return {"reset_verified": True}

        def handle_teardown(app: DunaModManagerApp) -> dict[str, Any]:
            """Perform clean application teardown via normal application services."""

            def quit_application() -> bool:
                app.quit()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(quit_application)
            if app.exit_code or dev_harness.scenario_init_error is not None:
                raise RuntimeError("Application failed before teardown")
            return {"quitting": True}

        def _check_ipc_command(app: DunaModManagerApp, ipc_dir: Path) -> bool:
            """Check and execute pending IPC commands on the GTK main loop."""
            if not getattr(app, "win", None):
                return True

            cmd_file = ipc_dir / "command.json"
            if not cmd_file.is_file():
                return True

            try:
                cmd_data = json.loads(cmd_file.read_text(encoding="utf-8"))
            except Exception as e:
                logger.debug("Failed reading command file: %s", e)
                return True

            try:
                cmd_file.unlink(missing_ok=True)
            except Exception:
                pass

            cmd_name = cmd_data.get("cmd")
            cmd_id = cmd_data.get("id", "")
            logger.info("Executing IPC command: %s (id: %s)", cmd_name, cmd_id)

            handlers = {
                "check_covers": handle_check_covers,
                "check_port_fallback": handle_check_port_fallback,
                "check_updates": handle_check_updates,
                "download_and_install_update": handle_download_and_install_update,
                "verify_scenario_switch": handle_verify_scenario_switch,
                "verify_reset": handle_verify_reset,
                "teardown": handle_teardown,
            }

            handler = handlers.get(cmd_name)
            if not handler:
                res = {
                    "id": cmd_id,
                    "cmd": cmd_name,
                    "status": "error",
                    "error": f"Unknown command: {cmd_name}",
                }
            else:
                try:
                    details = handler(app)
                    res = {
                        "id": cmd_id,
                        "cmd": cmd_name,
                        "status": "ok",
                        "details": details,
                    }
                except Exception as e:
                    logger.exception("Error executing IPC command %s: %s", cmd_name, e)
                    res = {
                        "id": cmd_id,
                        "cmd": cmd_name,
                        "status": "error",
                        "error": str(e),
                        "traceback": traceback.format_exc(),
                    }

            res_tmp = ipc_dir / f"result_{cmd_id}.tmp"
            res_tmp.write_text(json.dumps(res, indent=2), encoding="utf-8")
            try:
                os.chmod(res_tmp, 0o666)
            except OSError:
                pass
            res_tmp.replace(ipc_dir / "result.json")
            return True

        app = DunaModManagerApp()
        ready_source = 0
        command_source = 0

        def publish_ready(application: DunaModManagerApp) -> bool:
            nonlocal ready_source, command_source
            if application.exit_code:
                ready_source = 0
                return GLib.SOURCE_REMOVE
            if not application.startup_ready:
                return GLib.SOURCE_CONTINUE
            logger.info("DunaModManagerApp activated successfully in headless display")
            sf = ipc_dir / "status.json"
            sf.write_text(
                json.dumps({"state": "ready", "pid": os.getpid()}),
                encoding="utf-8",
            )
            try:
                os.chmod(sf, 0o666)
            except OSError:
                pass
            ready_source = 0
            command_source = GLib.timeout_add(50, _check_ipc_command, application, ipc_dir)
            return GLib.SOURCE_REMOVE

        def on_activate(application: DunaModManagerApp) -> None:
            nonlocal ready_source
            if not ready_source and not command_source:
                ready_source = GLib.timeout_add(50, publish_ready, application)

        app.connect_after("activate", on_activate)
        try:
            exit_code = app.run([])
        finally:
            for source in (ready_source, command_source):
                if source:
                    GLib.source_remove(source)
        exit_code = exit_code or app.exit_code
        logger.info("DunaModManagerApp main loop terminated with exit code %s", exit_code)
        try:
            status_file.write_text(
                json.dumps({"state": "terminated", "exit_code": exit_code}),
                encoding="utf-8",
            )
            os.chmod(status_file, 0o666)
        except Exception:
            pass
        return exit_code


if __name__ == "__main__":
    sys.exit(main())
