"""Shared secondary-staging detection, prompting, and vanilla scan helpers."""

from __future__ import annotations

import logging
import stat
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from gi.repository import Adw, Gio, GLib, Gtk

from dunamodmanager.core.config import config, validate_game_paths
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.utils.fs import rename_without_replacing
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SecondaryStagingSuggestion:
    mount: Path
    path: Path
    directory_state: Literal["missing", "empty", "populated"]


def prepare_secondary_staging(
    game_path: Path,
    game_id: str,
    main_staging_root: Path,
    plugin_staging_root: Path | None,
) -> SecondaryStagingSuggestion | None:
    """Read device and directory facts on a worker before any dialog is presented."""
    from dunamodmanager.core.utils.fs import (
        get_default_secondary_staging_dir,
        get_mount_point,
        is_same_device,
    )

    if is_same_device(game_path, main_staging_root) or (
        plugin_staging_root and is_same_device(game_path, plugin_staging_root)
    ):
        return None

    mount = get_mount_point(game_path)
    path = get_default_secondary_staging_dir(game_path, game_id)
    resolved_game = game_path.resolve()
    resolved_path = path.resolve()
    if resolved_path == resolved_game or resolved_path.is_relative_to(resolved_game):
        logger.warning(
            "Ignoring secondary staging suggestion nested inside game directory: %s",
            resolved_path,
        )
        return None
    try:
        is_directory = stat.S_ISDIR(path.stat().st_mode)
    except FileNotFoundError:
        is_directory = False
    if not is_directory:
        return SecondaryStagingSuggestion(mount, path, "missing")
    state = "populated" if next(path.iterdir(), None) is not None else "empty"
    return SecondaryStagingSuggestion(mount, path, state)


def _secondary_staging_parent_closed(parent_window: Any) -> bool:
    return (
        getattr(parent_window, "_closed", False) is True
        or getattr(parent_window, "_subscriptions_cleaned", False) is True
        or getattr(parent_window, "_unsub_plugins", False) is None
    )


def _show_parent_toast(parent_window: Any, message: str) -> None:
    if parent_window is None or _secondary_staging_parent_closed(parent_window):
        return
    if hasattr(parent_window, "show_toast"):
        parent_window.show_toast(message)
    elif hasattr(parent_window, "add_toast"):
        parent_window.add_toast(make_plain_toast(message))
    elif hasattr(parent_window, "toast_overlay") and hasattr(
        parent_window.toast_overlay, "add_toast"
    ):
        parent_window.toast_overlay.add_toast(make_plain_toast(message))


def check_and_prompt_secondary_staging(
    parent_window: Any,
    plugin: BaseGamePlugin,
    game_path: Path,
    on_complete: Callable[[], None] | None = None,
) -> None:
    """Check for and offer secondary staging after configuring a deployment folder."""
    if plugin.dismissed_secondary_staging or not any(
        rule.strategy == "hardlink" for rule in plugin.deployment_rules
    ):
        if on_complete:
            on_complete()
        return

    game_id = plugin.game_id
    main_staging_root = config.staging_root
    plugin_staging_root = plugin.staging_root

    def _task() -> SecondaryStagingSuggestion | None:
        return prepare_secondary_staging(game_path, game_id, main_staging_root, plugin_staging_root)

    def _on_checked(suggestion: SecondaryStagingSuggestion | None) -> None:
        if _secondary_staging_parent_closed(parent_window):
            return
        if suggestion is not None:
            present_secondary_staging(parent_window, plugin, suggestion, on_complete)
        elif on_complete:
            on_complete()

    def _on_error(_error: Exception) -> None:
        if on_complete and not _secondary_staging_parent_closed(parent_window):
            on_complete()

    run_in_background(_task, _on_checked, _on_error)


def present_secondary_staging(
    parent_window: Any,
    plugin: BaseGamePlugin,
    suggestion: SecondaryStagingSuggestion,
    on_complete: Callable[[], None] | None = None,
) -> None:
    """Present prepared facts and dispatch storage changes after a choice."""
    mount, default_staging = suggestion.mount, suggestion.path

    def _quarantine_staging_contents(staging_dir: Path) -> tuple[Path, list[tuple[Path, Path]]]:
        """Move staging entries into a reversible quarantine directory without replacing files."""
        fallback_dir = staging_dir.parent / ".trash"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        quarantine_dir = Path(tempfile.mkdtemp(dir=fallback_dir, prefix=".pending-clean-"))
        moved: list[tuple[Path, Path]] = []
        try:
            for item in list(staging_dir.iterdir()):
                target = quarantine_dir / f"{item.name}_{uuid.uuid4().hex}"
                rename_without_replacing(item, target)
                moved.append((item, target))
        except Exception as err:
            for original, quarantined in reversed(moved):
                try:
                    rename_without_replacing(quarantined, original)
                except OSError as restore_err:
                    logger.error("Failed restoring %s from quarantine: %s", original, restore_err)
            try:
                quarantine_dir.rmdir()
            except OSError as rm_err:
                logger.debug("Quarantine directory retained at %s: %s", quarantine_dir, rm_err)
            raise OSError(f"Failed to quarantine staging contents: {err}") from err
        return quarantine_dir, moved

    def _restore_quarantined(quarantine_dir: Path, moved: list[tuple[Path, Path]]) -> None:
        for original, quarantined in reversed(moved):
            try:
                rename_without_replacing(quarantined, original)
            except OSError as restore_err:
                logger.error("Failed restoring %s from quarantine: %s", original, restore_err)
        try:
            quarantine_dir.rmdir()
        except OSError as rm_err:
            logger.debug("Quarantine directory retained at %s: %s", quarantine_dir, rm_err)

    def _finalize_quarantined(
        staging_dir: Path, quarantine_dir: Path, moved: list[tuple[Path, Path]]
    ) -> None:
        fallback_dir = staging_dir.parent / ".trash"
        for original, quarantined in moved:
            try:
                gfile = Gio.File.new_for_path(str(quarantined))
                gfile.trash(None)
                logger.info("Moved %s to system trash", original)
            except Exception as e:
                logger.warning(
                    "Failed to trash %s via Gio, keeping in local .trash: %s", original, e
                )
                target = fallback_dir / f"{original.name}_{uuid.uuid4().hex}"
                try:
                    rename_without_replacing(quarantined, target)
                    logger.info("Moved %s to local trash %s", original, target)
                except OSError as err:
                    logger.warning(
                        "Retained %s in quarantine directory %s: %s",
                        original.name,
                        quarantine_dir,
                        err,
                    )
        try:
            quarantine_dir.rmdir()
        except OSError as rm_err:
            logger.debug("Quarantine directory retained at %s: %s", quarantine_dir, rm_err)

    def _save_choice(response: str, path: Path = default_staging) -> None:
        def _task() -> None:
            previous_root = plugin.staging_root
            previously_dismissed = plugin.dismissed_secondary_staging
            if response != "skip":
                candidate = BaseGamePlugin.from_dict(
                    {**plugin.to_dict(), "staging_root": str(path)}
                )
                validate_game_paths(
                    candidate,
                    app_config=config,
                )

            quarantine: tuple[Path, list[tuple[Path, Path]]] | None = None
            if response in ("default", "custom"):
                path.mkdir(parents=True, exist_ok=True)
            elif response == "clean":
                quarantine = _quarantine_staging_contents(path)

            if response == "skip":
                plugin.dismissed_secondary_staging = True
            else:
                plugin.staging_root = path
            try:
                plugin_registry.save_plugin(plugin)
            except Exception:
                plugin.staging_root = previous_root
                plugin.dismissed_secondary_staging = previously_dismissed
                if quarantine is not None:
                    _restore_quarantined(*quarantine)
                raise
            if quarantine is not None:
                _finalize_quarantined(path, *quarantine)

        def _finish() -> None:
            if parent_window is not None:
                parent_window._internal_plugin_update = False
            if on_complete and not _secondary_staging_parent_closed(parent_window):
                on_complete()

        def _on_saved(_result: None) -> None:
            if response == "clean":
                _show_parent_toast(
                    parent_window,
                    translate("ui.preferences.dialogs.secondary_staging.cleaned_toast"),
                )
            elif response != "skip":
                _show_parent_toast(
                    parent_window,
                    translate(
                        "ui.preferences.dialogs.secondary_staging.attached_existing_toast",
                        path=str(path),
                    ),
                )
            _finish()

        def _on_error(err: Exception) -> None:
            logger.error("Failed configuring secondary staging: %s", err)
            _show_parent_toast(
                parent_window,
                translate(
                    "ui.preferences.dialogs.secondary_staging.save_failed_toast",
                    error=str(err),
                ),
            )
            _finish()

        if parent_window is not None:
            parent_window._internal_plugin_update = True
        run_in_background(_task, _on_saved, _on_error)

    def _show_custom_folder_picker() -> None:
        folder_dlg = Gtk.FileDialog()
        folder_dlg.set_title(
            translate("ui.preferences.dialogs.secondary_staging.select_staging_folder")
        )
        folder_dlg.set_initial_folder(Gio.File.new_for_path(str(mount)))

        def _on_custom_pick(_d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                folder = folder_dlg.select_folder_finish(res)
                if folder and (path := folder.get_path()):
                    _save_choice("custom", Path(path))
                    return
            except GLib.Error as err:
                logger.debug("Custom staging folder selection cancelled or failed: %s", err)
            if on_complete:
                on_complete()

        folder_dlg.select_folder(parent_window, None, _on_custom_pick)

    if suggestion.directory_state == "empty":
        _save_choice("adopt")
        return

    existing = suggestion.directory_state == "populated"
    if existing:
        heading = translate("ui.preferences.dialogs.secondary_staging.heading_existing")
        body = translate(
            "ui.preferences.dialogs.secondary_staging.body_existing",
            mount=str(mount),
            path=str(default_staging),
        )
        default_response = "adopt"
        default_label = translate("ui.preferences.dialogs.secondary_staging.action_adopt")
    else:
        heading = translate("ui.preferences.dialogs.secondary_staging.heading")
        body = translate(
            "ui.preferences.dialogs.secondary_staging.body",
            mount=str(mount),
            path=str(default_staging),
        )
        default_response = "default"
        default_label = translate(
            "ui.preferences.dialogs.secondary_staging.action_create_default",
        )

    dialog = Adw.AlertDialog.new(heading, body)
    dialog.set_body_use_markup(False)
    dialog.add_response(default_response, default_label)
    if existing:
        dialog.add_response(
            "clean", translate("ui.preferences.dialogs.secondary_staging.action_clean")
        )
        dialog.set_response_appearance("clean", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.add_response(
        "custom", translate("ui.preferences.dialogs.secondary_staging.action_custom")
    )
    dialog.add_response("skip", translate("ui.preferences.dialogs.secondary_staging.action_skip"))
    dialog.set_default_response(default_response)
    dialog.set_close_response("close")
    dialog.set_response_appearance(default_response, Adw.ResponseAppearance.SUGGESTED)

    def _on_response(_dlg: Any, response: Any) -> None:
        resp_str = response
        if not isinstance(response, str) and hasattr(_dlg, "choose_finish"):
            try:
                resp_str = _dlg.choose_finish(response)
            except Exception as e:
                logger.debug("choose_finish error: %s", e)
                resp_str = "close"

        if resp_str == "custom":
            _show_custom_folder_picker()
        elif resp_str == default_response or (existing and resp_str == "clean"):
            _save_choice(resp_str)
        elif resp_str == "skip":
            _save_choice("skip")
        elif on_complete and not _secondary_staging_parent_closed(parent_window):
            on_complete()

    if hasattr(dialog, "choose"):
        dialog.choose(parent_window, None, _on_response)
    else:
        dialog.connect("response", _on_response)
        dialog.present(parent_window)


def trigger_game_scan(parent_window: Any, manager: Any, game_id: str, path: Path) -> None:
    """Run the vanilla game-directory scanner in the background and show a toast."""

    def _task() -> int:
        return manager.scan_game(game_id, path)

    def _success(count: int) -> None:
        if _secondary_staging_parent_closed(parent_window):
            return
        msg = translate_plural("ui.controllers.game_launcher.scanned_entries_cached", count)
        _show_parent_toast(parent_window, msg)

    def _error(err: Exception) -> None:
        if _secondary_staging_parent_closed(parent_window):
            return
        msg = translate("ui.controllers.game_launcher.scan_failed", error=str(err))
        _show_parent_toast(parent_window, msg)

    run_in_background(_task, _success, _error)
