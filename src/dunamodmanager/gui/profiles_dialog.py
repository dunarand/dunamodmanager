"""Mod Profiles Management Dialog for GTK 4 / libadwaita."""

import logging
import threading
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.symbolic_icons import create_symbolic_button_content
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape

logger = logging.getLogger(__name__)


def _is_window_closed(window: Any) -> bool:
    return bool(
        window is not None
        and (
            getattr(window, "_closed", False) is True
            or getattr(window, "_subscriptions_cleaned", False) is True
        )
    )


def prompt_create_profile(
    parent_window: Gtk.Window | None,
    game_name: str,
    manager: ModManager,
    on_created: Any | None = None,
) -> None:
    """Prompt user to create a new profile snapshot or empty profile."""
    dialog = Adw.MessageDialog(
        transient_for=parent_window,
        heading=translate("ui.profiles.create_dialog.heading"),
        body=translate("ui.profiles.create_dialog.body"),
    )
    dialog.add_response("cancel", translate("ui.common.cancel"))
    dialog.add_response("create", translate("ui.profiles.create_dialog.create_btn"))
    dialog.set_response_appearance("create", Adw.ResponseAppearance.SUGGESTED)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    entry = Gtk.Entry()
    entry.set_placeholder_text(translate("ui.profiles.create_dialog.placeholder"))
    box.append(entry)

    radio_snapshot = Gtk.CheckButton(label=translate("ui.profiles.create_dialog.type_snapshot"))
    radio_snapshot.set_active(True)
    radio_empty = Gtk.CheckButton(label=translate("ui.profiles.create_dialog.type_empty"))
    radio_empty.set_group(radio_snapshot)

    box.append(radio_snapshot)
    box.append(radio_empty)
    dialog.set_extra_child(box)

    def _on_response(_d: Any, response: str) -> None:
        if _is_window_closed(parent_window):
            return
        if response == "create":
            name = entry.get_text().strip()
            if not name:
                return

            import uuid

            new_pid = str(uuid.uuid4())[:8]
            is_snapshot = radio_snapshot.get_active()

            def _task() -> None:
                manager.create_profile(game_name, new_pid, name)
                if is_snapshot:
                    manager.save_current_loadout_to_profile(game_name, new_pid)
                else:
                    local_mods = manager.get_local_mods(game_name)
                    empty_states = [
                        {
                            "mod_uid": str(m.get("mod_uid", "")),
                            "file_name": str(m.get("active_file_name") or m.get("file_name", "")),
                            "status": ModStatus.DOWNLOADED,
                        }
                        for m in local_mods
                        if m.get("active_file_name") or m.get("file_name")
                    ]
                    from dunamodmanager.core.parser import get_game_domain

                    manager.db.profiles.save_profile_state(
                        get_game_domain(game_name), new_pid, empty_states
                    )

            def _success(_res: Any) -> None:
                if _is_window_closed(parent_window):
                    return
                if on_created:
                    on_created(name)

            def _error(err: Any) -> None:
                if _is_window_closed(parent_window):
                    return
                if parent_window and hasattr(parent_window, "show_toast"):
                    getattr(parent_window, "show_toast")(
                        translate("ui.profiles.toasts.create_failed", error=str(err))
                    )

            run_in_background(_task, _success, _error)

    dialog.connect("response", _on_response)
    entry.connect("activate", lambda _e: dialog.response("create"))
    dialog.present()


def confirm_and_switch_profile(
    parent_window: Gtk.Window | None,
    game_name: str,
    target_profile_id: str,
    target_profile_name: str,
    manager: ModManager,
    on_switched: Any | None = None,
    on_complete: Any | None = None,
) -> None:
    """Prompt user with pending diff before switching profile.

    Includes UI locking and error reporting.
    """

    def _diff_task() -> tuple[int, int]:
        target_states = manager.profile_service.get_profile_states(game_name, target_profile_id)
        local_mods = manager.get_local_mods(game_name)

        enable_count = 0
        disable_count = 0
        for group in local_mods:
            active_file = str(group.get("active_file_name") or "")
            state_entry = target_states.get(active_file)
            target_status = (
                state_entry.get("status", ModStatus.DOWNLOADED)
                if state_entry
                else ModStatus.DOWNLOADED
            )
            current_status = str(group.get("active_status") or ModStatus.DOWNLOADED)
            if target_status == ModStatus.ENABLED and current_status != ModStatus.ENABLED:
                enable_count += 1
            elif current_status == ModStatus.ENABLED and target_status != ModStatus.ENABLED:
                disable_count += 1
        return enable_count, disable_count

    def _on_diff_loaded(counts: tuple[int, int]) -> None:
        if _is_window_closed(parent_window):
            return

        to_enable, to_disable = counts
        dialog = Adw.MessageDialog(
            transient_for=parent_window,
            heading=translate("ui.profiles.confirm_switch_heading", name=target_profile_name),
        )
        if to_enable > 0 or to_disable > 0:
            dialog.set_body(
                translate("ui.profiles.confirm_switch_body", enable=to_enable, disable=to_disable)
            )
        else:
            dialog.set_body(translate("ui.profiles.confirm_switch_body_no_change"))

        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("switch", translate("ui.profiles.switch_btn"))
        dialog.set_response_appearance("switch", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_d: Any, response: str) -> None:
            if _is_window_closed(parent_window):
                return
            if response == "switch":
                main_win: Any = (
                    parent_window
                    if hasattr(parent_window, "start_batch_task")
                    else (
                        parent_window.get_transient_for()
                        if parent_window and hasattr(parent_window, "get_transient_for")
                        else None
                    )
                )

                cancel_token = threading.Event()
                total_changes = to_enable + to_disable
                task_key = f"profile_deploy_{target_profile_id}"

                if main_win and hasattr(main_win, "start_batch_task"):
                    main_win.start_batch_task(
                        task_key,
                        translate("ui.profiles.deploying_task_title", name=target_profile_name),
                        max(1, total_changes),
                        cancel_token=cancel_token,
                    )

                def _on_progress(current: int, total: int, title: str) -> None:
                    if main_win and hasattr(main_win, "update_batch_task"):
                        main_win.update_batch_task(task_key, current, total, title)

                def _task() -> Any:
                    if main_win and hasattr(main_win, "start_batch_task"):
                        return manager.activate_profile(
                            game_name,
                            target_profile_id,
                            apply_loadout=True,
                            progress_callback=_on_progress,
                            cancel_token=cancel_token,
                        )
                    return manager.activate_profile(
                        game_name, target_profile_id, apply_loadout=True
                    )

                def _success(_res: Any) -> None:
                    main_alive = main_win is not None and not _is_window_closed(main_win)
                    parent_alive = not _is_window_closed(parent_window)
                    if (
                        main_win is not None
                        and main_alive
                        and hasattr(main_win, "finish_batch_task")
                    ):
                        if cancel_token.is_set():
                            main_win.finish_batch_task(
                                task_key,
                                translate("ui.profiles.deploy_cancelled", name=target_profile_name),
                            )
                        else:
                            main_win.finish_batch_task(
                                task_key,
                                translate("ui.profiles.deploy_completed", name=target_profile_name),
                            )
                    if not main_alive and not parent_alive:
                        return
                    target_win: Any = main_win if main_alive else parent_window
                    if target_win and hasattr(target_win, "show_toast"):
                        target_win.show_toast(
                            translate("ui.profiles.toasts.activated", name=target_profile_name)
                        )
                    active_game = config.get_active_game_id()
                    same_game = not active_game or get_game_domain(active_game) == get_game_domain(
                        game_name
                    )
                    if same_game:
                        if target_win and hasattr(target_win, "viewed_profile_id"):
                            target_win.viewed_profile_id = target_profile_id
                        if target_win and hasattr(target_win, "profile_viewing_banner"):
                            target_win.profile_viewing_banner.hide_banner()
                        if on_switched:
                            on_switched()
                    if parent_alive and on_complete:
                        on_complete()

                def _error(err: Any) -> None:
                    if (
                        main_win is not None
                        and not _is_window_closed(main_win)
                        and hasattr(main_win, "finish_batch_task")
                    ):
                        main_win.finish_batch_task(task_key, translate("ui.common.error"))
                    if _is_window_closed(parent_window):
                        return
                    err_dlg = Adw.MessageDialog(
                        transient_for=parent_window,
                        heading=translate("ui.profiles.toasts.activate_failed_heading"),
                        body=str(err),
                    )
                    err_dlg.add_response("ok", translate("ui.common.close"))
                    err_dlg.present()
                    if on_complete:
                        on_complete()

                run_in_background(_task, _success, _error)
            else:
                if on_complete:
                    on_complete()

        dialog.connect("response", _on_response)
        dialog.present()

    def _on_diff_error(err: Exception) -> None:
        logger.error("Failed preparing profile switch diff: %s", err, exc_info=True)
        if not _is_window_closed(parent_window) and hasattr(parent_window, "show_toast"):
            getattr(parent_window, "show_toast")(
                translate("ui.profiles.toasts.load_error", error=str(err))
            )
        if on_complete and not _is_window_closed(parent_window):
            on_complete()

    run_in_background(_diff_task, _on_diff_loaded, _on_diff_error)


class ProfilesDialog(Adw.Window):
    """Dialog allowing users to create, activate, duplicate, export, and import mod profiles."""

    _instance: Any = None

    @classmethod
    def open(
        cls,
        game_name: str,
        manager: ModManager,
        parent_window: Gtk.Window | None = None,
        on_profile_switched: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Open or focus the singleton ProfilesDialog instance."""
        if cls._instance is not None:
            inst = cls._instance
            if parent_window:
                inst.parent_window = parent_window
                inst.set_transient_for(parent_window)
            inst.game_name = game_name
            inst.manager = manager
            inst.on_profile_switched = on_profile_switched
            inst.set_title(translate("ui.profiles.title", game=game_name))
            inst.title_lbl.set_label(translate("ui.profiles.header_title"))
            inst.sub_lbl.set_label(game_name)
            inst.refresh_profiles()
            inst.present()
            return inst

        win = cls(
            game_name=game_name,
            manager=manager,
            parent_window=parent_window,
            on_profile_switched=on_profile_switched,
            **kwargs,
        )
        win.present()
        return win

    def __init__(
        self,
        game_name: str,
        manager: ModManager,
        parent_window: Gtk.Window | None = None,
        on_profile_switched: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        ProfilesDialog._instance = self
        self._closed = False
        self.connect("close-request", self._on_dialog_close)
        self.connect("destroy", self._on_dialog_close)
        self._refresh_generation = 0

        self.game_name = game_name
        self.manager = manager
        self.parent_window = parent_window
        self.on_profile_switched = on_profile_switched

        if parent_window and isinstance(parent_window, Gtk.Window):
            self.set_transient_for(parent_window)

        self.set_title(translate("ui.profiles.title", game=game_name))
        self.set_default_size(680, 520)
        self.set_size_request(520, 380)
        bind_escape_to_close(self)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast_overlay.set_child(main_box)

        # Header Bar
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        header.set_show_start_title_buttons(False)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.title_lbl = Gtk.Label(label=translate("ui.profiles.header_title"))
        self.title_lbl.add_css_class("heading")
        self.sub_lbl = Gtk.Label(label=game_name)
        self.sub_lbl.add_css_class("caption")
        self.sub_lbl.add_css_class("dim-label")
        title_box.append(self.title_lbl)
        title_box.append(self.sub_lbl)
        header.set_title_widget(title_box)

        btn_import = icons.create_symbolic_button(
            icons.IMPORT_FILE,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.profiles.import_file_btn"),
        )
        btn_import.connect("clicked", self._on_import_clicked)
        header.pack_start(btn_import)

        btn_import_text = icons.create_symbolic_button(
            icons.IMPORT_TEXT,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.profiles.import_text_btn"),
        )
        btn_import_text.connect("clicked", self._on_import_text_clicked)
        header.pack_start(btn_import_text)

        btn_new = icons.create_symbolic_button(
            icons.ADD,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.profiles.new_profile_btn"),
        )
        btn_new.connect("clicked", self._on_new_profile_clicked)
        header.pack_end(btn_new)

        main_box.append(header)

        # Content Scrolled Box
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_margin_start(16)
        scrolled.set_margin_end(16)
        scrolled.set_margin_top(16)
        scrolled.set_margin_bottom(16)

        self.list_box = Gtk.ListBox()
        self.list_box.add_css_class("boxed-list")
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        scrolled.set_child(self.list_box)
        main_box.append(scrolled)

        self.refresh_profiles()

    def destroy(self) -> None:
        self._on_dialog_close(self)
        super().destroy()

    def _on_dialog_close(self, _win: Any) -> bool:
        self._closed = True
        if ProfilesDialog._instance is self:
            ProfilesDialog._instance = None
        self._refresh_generation += 1
        self.on_profile_switched = None
        return False

    def show_toast(self, message: str) -> None:
        """Display a toast notification."""
        self.toast_overlay.add_toast(make_plain_toast(message, timeout=3))

    def refresh_profiles(self) -> None:
        """Fetch profiles asynchronously and render rows."""

        if self._closed:
            return
        self._refresh_generation += 1
        generation = self._refresh_generation
        target_game = self.game_name

        def _task():
            profiles = self.manager.get_profiles(target_game)
            # If no profiles exist yet, create a default one
            if not profiles:
                self.manager.create_profile(target_game, "default", "Default Profile")
                self.manager.activate_profile(target_game, "default", apply_loadout=False)
                self.manager.save_current_loadout_to_profile(target_game, "default")
                profiles = self.manager.get_profiles(target_game)

            metrics_by_profile = self.manager.profile_service.get_all_profile_metrics(target_game)
            return profiles, metrics_by_profile

        def _success(result):
            if (
                self._closed
                or generation != self._refresh_generation
                or self.game_name != target_game
            ):
                return
            profiles, metrics_by_profile = result
            self._render_profiles(profiles, metrics_by_profile)

        def _error(err):
            logger.error(f"Failed to load profiles: {err}")
            if (
                self._closed
                or generation != self._refresh_generation
                or self.game_name != target_game
            ):
                return
            self.show_toast(
                translate(
                    "ui.profiles.toasts.load_error",
                    default=f"Error loading profiles: {err}",
                    error=str(err),
                )
            )

        run_in_background(_task, _success, _error)

    def _render_profiles(
        self,
        profiles: list[dict[str, Any]],
        metrics_by_profile: dict[str, dict[str, Any]],
    ) -> None:
        while child := self.list_box.get_first_child():
            self.list_box.remove(child)

        for p in profiles:
            pid = str(p["profile_id"])
            name = str(p["name"])
            is_active = bool(p.get("is_active"))
            metrics = metrics_by_profile.get(pid, {})

            if "total_mods" in metrics:
                total_count = metrics["total_mods"]
                enabled_count = metrics["enabled_mods"]
                disabled_count = metrics["disabled_mods"]
            else:
                enabled_count = sum(
                    1
                    for s in metrics.values()
                    if isinstance(s, dict) and s.get("status") == ModStatus.ENABLED
                )
                disabled_count = sum(
                    1
                    for s in metrics.values()
                    if isinstance(s, dict)
                    and s.get("status") in (ModStatus.DISABLED, ModStatus.STAGED)
                )
                total_count = len(metrics)

            subtitle = translate(
                "ui.profiles.subtitle_counts",
                total=total_count,
                enabled=enabled_count,
                disabled=disabled_count,
            )

            row = Adw.ActionRow(title=safe_markup_escape(name), subtitle=subtitle)
            row.set_activatable(False)

            parent = getattr(self, "parent_window", None)
            is_viewed = parent is not None and getattr(parent, "viewed_profile_id", None) == pid

            if is_active:
                prefix_icon = icons.create_symbolic_icon(
                    icons.BADGE_CHECK, css_classes=("success",)
                )
                prefix_icon.set_tooltip_text(translate("ui.profiles.active_pill"))
            elif is_viewed:
                prefix_icon = icons.create_symbolic_icon(
                    icons.VIEW_PROFILE, css_classes=("accent",)
                )
                prefix_icon.set_tooltip_text(translate("ui.profiles.viewing_pill"))
            else:
                prefix_icon = icons.create_symbolic_icon(
                    icons.PROFILE_SWITCHER, css_classes=("dim-label",)
                )
            row.add_prefix(prefix_icon)

            actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            actions.set_valign(Gtk.Align.CENTER)

            if not is_active:
                btn_activate = icons.create_symbolic_button(
                    icons.ACTIVATE_PROFILE,
                    css_classes=("accent",),
                    tooltip_text=translate("ui.profiles.activate_tooltip"),
                )
                btn_activate.connect(
                    "clicked",
                    lambda _, p_id=pid, p_name=name: self._on_activate_clicked(p_id, p_name),
                )
                actions.append(btn_activate)

                if not is_viewed:
                    btn_view = icons.create_symbolic_button(
                        icons.VIEW_PROFILE,
                        tooltip_text=translate("ui.profiles.view_tooltip"),
                    )
                    btn_view.connect(
                        "clicked",
                        lambda _, p_id=pid, p_name=name: self._on_view_clicked(p_id, p_name),
                    )
                    actions.append(btn_view)

            save_tip = (
                translate("ui.profiles.save_draft_tooltip")
                if is_viewed
                else translate("ui.profiles.save_tooltip")
            )
            btn_save = icons.create_symbolic_button(
                icons.SAVE,
                tooltip_text=save_tip,
            )
            btn_save.connect(
                "clicked", lambda _, p_id=pid, p_name=name: self._on_save_clicked(p_id, p_name)
            )
            actions.append(btn_save)

            can_delete = len(profiles) > 1 and not is_active and pid != "default"
            actions.append(
                self._build_profile_more_menu(
                    profile_id=pid,
                    profile_name=name,
                    can_delete=can_delete,
                )
            )

            row.add_suffix(actions)
            self.list_box.append(row)

    def _build_profile_more_menu(
        self,
        *,
        profile_id: str,
        profile_name: str,
        can_delete: bool,
    ) -> Gtk.MenuButton:
        """Build the overflow menu for secondary and destructive profile actions."""
        more_label = translate("ui.profiles.more_actions_tooltip")
        menu_btn = Gtk.MenuButton(
            child=icons.create_symbolic_icon(icons.MORE_ACTIONS),
            tooltip_text=more_label,
        )
        menu_btn.add_css_class("flat")
        menu_btn.update_property([Gtk.AccessibleProperty.LABEL], [more_label])

        popover = Gtk.Popover()
        menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        menu_box.set_margin_top(4)
        menu_box.set_margin_bottom(4)
        menu_box.set_margin_start(4)
        menu_box.set_margin_end(4)

        def _add_item(
            icon_name: str,
            label: str,
            callback: Any,
            *,
            destructive: bool = False,
        ) -> None:
            content = create_symbolic_button_content(icon_name, label)
            content.set_halign(Gtk.Align.START)
            item_btn = Gtk.Button(child=content)
            item_btn.add_css_class("flat")
            item_btn.set_halign(Gtk.Align.FILL)
            if destructive:
                item_btn.add_css_class("destructive-action")
            item_btn.connect(
                "clicked",
                lambda _b, pop=popover, cb=callback: (pop.popdown(), cb()),
            )
            menu_box.append(item_btn)

        _add_item(
            icons.EDIT,
            translate("ui.profiles.rename_tooltip"),
            lambda p_id=profile_id, p_name=profile_name: self._on_rename_clicked(p_id, p_name),
        )
        _add_item(
            icons.COPY,
            translate("ui.profiles.duplicate_tooltip"),
            lambda p_id=profile_id, p_name=profile_name: self._on_duplicate_clicked(p_id, p_name),
        )
        _add_item(
            icons.EXPORT_FILE,
            translate("ui.profiles.export_tooltip"),
            lambda p_id=profile_id, p_name=profile_name: self._on_export_clicked(p_id, p_name),
        )
        if can_delete:
            _add_item(
                icons.DELETE,
                translate("ui.profiles.delete_tooltip"),
                lambda p_id=profile_id, p_name=profile_name: self._on_delete_clicked(p_id, p_name),
                destructive=True,
            )

        popover.set_child(menu_box)
        menu_btn.set_popover(popover)
        return menu_btn

    def _on_view_clicked(self, profile_id: str, profile_name: str) -> None:
        """Switch MainWindow into viewing draft mode for this profile and close the dialog."""
        parent = getattr(self, "parent_window", None)
        if parent and hasattr(parent, "select_viewed_profile"):
            parent.select_viewed_profile(profile_id, profile_name)
        self.close()

    def _on_activate_clicked(self, profile_id: str, profile_name: str) -> None:
        """Activate profile with diff preview and UI locking."""
        confirm_and_switch_profile(
            self,
            self.game_name,
            profile_id,
            profile_name,
            self.manager,
            on_switched=self.on_profile_switched,
            on_complete=self.refresh_profiles,
        )

    def _on_rename_clicked(self, profile_id: str, profile_name: str) -> None:
        """Rename profile with dialog."""
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading=translate("ui.profiles.rename_dialog.heading"),
            body=translate("ui.profiles.rename_dialog.body", name=profile_name),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("rename", translate("ui.profiles.rename_dialog.rename_btn"))
        dialog.set_response_appearance("rename", Adw.ResponseAppearance.SUGGESTED)

        entry = Gtk.Entry()
        entry.set_text(profile_name)
        dialog.set_extra_child(entry)

        def _on_response(_d: Any, response: str) -> None:
            if self._closed:
                return
            if response == "rename":
                new_name = entry.get_text().strip()
                if not new_name or new_name == profile_name:
                    return
                target_game = self.game_name

                def _task() -> None:
                    self.manager.rename_profile(target_game, profile_id, new_name)

                def _success(_res: Any) -> None:
                    if self._closed:
                        return
                    self.show_toast(translate("ui.profiles.toasts.renamed_success", name=new_name))
                    self.refresh_profiles()
                    if self.on_profile_switched:
                        self.on_profile_switched()

                def _error(err: Any) -> None:
                    if self._closed:
                        return
                    self.show_toast(translate("ui.profiles.toasts.rename_failed", error=str(err)))

                run_in_background(_task, _success, _error)

        dialog.connect("response", _on_response)
        dialog.present()

    def _on_save_clicked(self, profile_id: str, profile_name: str) -> None:
        """Save current loadout or uncommitted draft into profile with confirmation."""
        parent: Any = getattr(self, "parent_window", None)
        if parent is not None and getattr(parent, "viewed_profile_id", None) == profile_id:
            if getattr(parent, "profile_draft_session", None):
                if hasattr(parent, "_on_save_viewed_profile_draft"):
                    parent._on_save_viewed_profile_draft(
                        on_saved=lambda: None if self._closed else self.refresh_profiles()
                    )
                return

        dialog = Adw.MessageDialog(
            transient_for=self,
            heading=translate("ui.profiles.overwrite_dialog.heading", name=profile_name),
            body=translate("ui.profiles.overwrite_dialog.body", name=profile_name),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("overwrite", translate("ui.profiles.overwrite_dialog.overwrite_btn"))
        dialog.set_response_appearance("overwrite", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_d: Any, response: str) -> None:
            if self._closed:
                return
            if response == "overwrite":
                self.set_sensitive(False)
                target_game = self.game_name

                def _task() -> None:
                    self.manager.save_current_loadout_to_profile(target_game, profile_id)

                def _success(_res: Any) -> None:
                    if self._closed:
                        return
                    self.set_sensitive(True)
                    self.show_toast(translate("ui.profiles.toasts.saved", name=profile_name))
                    self.refresh_profiles()

                def _error(err: Any) -> None:
                    if self._closed:
                        return
                    self.set_sensitive(True)
                    self.show_toast(translate("ui.profiles.toasts.save_failed", error=str(err)))

                run_in_background(_task, _success, _error)

        dialog.connect("response", _on_response)
        dialog.present()

    def _on_duplicate_clicked(self, profile_id: str, profile_name: str) -> None:
        """Prompt for new name and duplicate profile."""
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading=translate("ui.profiles.duplicate_dialog.heading"),
            body=translate("ui.profiles.duplicate_dialog.body", name=profile_name),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("duplicate", translate("ui.profiles.duplicate_dialog.duplicate_btn"))
        dialog.set_response_appearance("duplicate", Adw.ResponseAppearance.SUGGESTED)

        entry = Gtk.Entry()
        entry.set_text(translate("ui.profiles.duplicate_dialog.copy_suffix", name=profile_name))
        dialog.set_extra_child(entry)

        def _on_response(_d: Any, response: str):
            if self._closed:
                return
            if response == "duplicate":
                new_name = entry.get_text().strip()
                if not new_name:
                    return
                target_game = self.game_name

                def _task():
                    return self.manager.duplicate_profile(target_game, profile_id, new_name)

                def _success(new_pid):
                    if self._closed:
                        return
                    self.show_toast(
                        translate("ui.profiles.toasts.duplicated_success", name=new_name)
                    )
                    self.refresh_profiles()

                def _error(err):
                    if self._closed:
                        return
                    self.show_toast(
                        translate("ui.profiles.toasts.duplicate_failed", error=str(err))
                    )

                run_in_background(_task, _success, _error)

        dialog.connect("response", _on_response)
        dialog.present()

    def _on_export_clicked(self, profile_id: str, profile_name: str) -> None:
        """Export profile to user-selected file path."""
        file_dialog = getattr(Gtk, "FileDialog", None)
        default_filename = f"{profile_name.lower().replace(' ', '_')}_profile.json"

        if file_dialog:
            fd = Gtk.FileDialog.new()
            fd.set_initial_name(default_filename)
            fd.set_title(translate("ui.profiles.export_dialog_title"))

            def _on_save_finish(_fd: Any, task_res: Any):
                if self._closed:
                    return
                try:
                    gfile = fd.save_finish(task_res)
                    out_path = gfile.get_path() if gfile else None
                except Exception as e:
                    logger.error(f"Export cancelled or failed: {e}")
                    return

                if out_path:
                    target_game = self.game_name

                    def _task() -> str:
                        self.manager.export_profile(target_game, profile_id, out_path)
                        return Path(out_path).name

                    def _success(filename: str) -> None:
                        if self._closed:
                            return
                        self.show_toast(
                            translate(
                                "ui.profiles.toasts.exported_success",
                                path=filename,
                            )
                        )

                    def _error(err: Exception) -> None:
                        if self._closed:
                            return
                        logger.error("Export failed for profile %s: %s", profile_id, err)
                        if not self._closed:
                            self.show_toast(
                                translate("ui.profiles.toasts.export_failed", error=err)
                            )

                    run_in_background(_task, _success, _error)

            fd.save(self, None, _on_save_finish)
        else:
            # Fallback to home export path
            export_path = Path.home() / default_filename
            target_game = self.game_name

            def _task() -> Path:
                self.manager.export_profile(target_game, profile_id, export_path)
                return export_path

            def _success(saved_path: Path) -> None:
                if self._closed:
                    return
                self.show_toast(
                    translate(
                        "ui.profiles.toasts.exported_success",
                        path=str(saved_path),
                    )
                )

            def _error(err: Exception) -> None:
                if self._closed:
                    return
                logger.error("Export failed for profile %s: %s", profile_id, err)
                if not self._closed:
                    self.show_toast(translate("ui.profiles.toasts.export_failed", error=err))

            run_in_background(_task, _success, _error)

    def _on_import_clicked(self, _btn: Any) -> None:
        """Import profile from JSON, MO2 modlist, or archive."""
        file_dialog = getattr(Gtk, "FileDialog", None)

        if file_dialog:
            fd = Gtk.FileDialog.new()
            fd.set_title(translate("ui.profiles.import_dialog_title"))

            try:
                filters = Gio.ListStore.new(Gtk.FileFilter)

                f_all_supported = Gtk.FileFilter()
                f_all_supported.set_name(translate("ui.profiles.filter_all_supported"))
                f_all_supported.add_pattern("*.json")
                f_all_supported.add_pattern("*.txt")
                f_all_supported.add_pattern("*.zip")
                filters.append(f_all_supported)

                f_json = Gtk.FileFilter()
                f_json.set_name(translate("ui.profiles.filter_json"))
                f_json.add_pattern("*.json")
                filters.append(f_json)

                f_txt = Gtk.FileFilter()
                f_txt.set_name(translate("ui.profiles.filter_mo2"))
                f_txt.add_pattern("*.txt")
                filters.append(f_txt)

                f_zip = Gtk.FileFilter()
                f_zip.set_name(translate("ui.profiles.filter_archives"))
                f_zip.add_pattern("*.zip")
                filters.append(f_zip)

                f_all = Gtk.FileFilter()
                f_all.set_name(translate("ui.profiles.filter_all_files"))
                f_all.add_pattern("*")
                filters.append(f_all)

                fd.set_filters(filters)
                fd.set_default_filter(f_all_supported)
            except Exception as e:
                logger.debug("Could not configure FileDialog filters: %s", e)

            def _on_open_finish(_fd: Any, task_res: Any):
                if self._closed:
                    return
                try:
                    gfile = fd.open_finish(task_res)
                    if gfile and gfile.get_path():
                        in_path = gfile.get_path()
                        target_game = self.game_name

                        def _task():
                            return self.manager.import_profile_detailed(target_game, in_path)

                        def _success(res: Any):
                            if self._closed:
                                return
                            _new_pid, result = res
                            missing_str = ""
                            if result.unmatched_mods:
                                missing_str = translate(
                                    "ui.profiles.toasts.missing_count",
                                    count=len(result.unmatched_mods),
                                )
                            self.show_toast(
                                translate(
                                    "ui.profiles.toasts.imported_detailed",
                                    name=result.profile_name,
                                    matched=result.matched_count,
                                    missing=missing_str,
                                )
                            )
                            self.refresh_profiles()

                        def _error(err: Any):
                            if self._closed:
                                return
                            self.show_toast(
                                translate("ui.profiles.toasts.import_failed", error=err)
                            )

                        run_in_background(_task, _success, _error)
                except Exception as e:
                    logger.error(f"Import cancelled or failed: {e}")

            fd.open(self, None, _on_open_finish)
        else:
            self.show_toast(translate("ui.profiles.toasts.file_picker_not_supported"))

    def _on_import_text_clicked(self, _btn: Any) -> None:
        """Open dialog to import profile from URLs or freeform text."""
        dlg = UrlImportDialog(
            game_name=self.game_name,
            manager=self.manager,
            parent_window=self,
            on_imported=self._on_url_profile_imported,
        )
        dlg.present()

    def _on_url_profile_imported(self, res: Any) -> None:
        """Callback when URL profile is imported successfully."""
        if self._closed:
            return
        _new_pid, result = res
        missing_str = ""
        if result.unmatched_mods:
            missing_str = translate(
                "ui.profiles.toasts.missing_count",
                count=len(result.unmatched_mods),
            )
        self.show_toast(
            translate(
                "ui.profiles.toasts.imported_detailed",
                name=result.profile_name,
                matched=result.matched_count,
                missing=missing_str,
            )
        )
        self.refresh_profiles()

    def _on_new_profile_clicked(self, _btn: Any) -> None:
        """Create new profile snapshot or empty profile."""

        def _on_created(name: str) -> None:
            if self._closed:
                return
            self.show_toast(translate("ui.profiles.toasts.created_success", name=name))
            self.refresh_profiles()
            if self.on_profile_switched:
                self.on_profile_switched()

        prompt_create_profile(
            self,
            self.game_name,
            self.manager,
            on_created=_on_created,
        )

    def _on_delete_clicked(self, profile_id: str, profile_name: str) -> None:
        """Delete profile with confirmation."""
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading=translate("ui.profiles.delete_dialog.heading"),
            body=translate("ui.profiles.delete_dialog.body", name=profile_name),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("delete", translate("ui.profiles.delete_dialog.delete_btn"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_d: Any, response: str):
            if self._closed:
                return
            if response == "delete":
                target_game = self.game_name

                def _task():
                    self.manager.delete_profile(target_game, profile_id)

                def _success(_res):
                    if self._closed:
                        return
                    self.show_toast(
                        translate("ui.profiles.toasts.deleted_success", name=profile_name)
                    )
                    self.refresh_profiles()

                def _error(err):
                    if self._closed:
                        return
                    self.show_toast(translate("ui.profiles.toasts.delete_failed", error=str(err)))

                run_in_background(_task, _success, _error)

        dialog.connect("response", _on_response)
        dialog.present()


class UrlImportDialog(Adw.Window):
    """Dialog allowing users to paste URLs or freeform text to create a mod profile."""

    def __init__(
        self,
        game_name: str,
        manager: ModManager,
        parent_window: Gtk.Window,
        on_imported: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._closed = False
        self.connect("close-request", self._on_dialog_close)
        self.connect("destroy", self._on_dialog_close)
        self.game_name = game_name
        self.manager = manager
        self.on_imported = on_imported

        self.set_transient_for(parent_window)
        self.set_modal(True)
        self.set_title(translate("ui.profiles.url_import.title"))
        self.set_default_size(560, 480)
        self.set_size_request(440, 360)
        bind_escape_to_close(self)

        wrapper = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(wrapper)

        # Header Bar
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        header.set_show_start_title_buttons(False)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        t_lbl = Gtk.Label(label=translate("ui.profiles.url_import.title"))
        t_lbl.add_css_class("heading")
        s_lbl = Gtk.Label(label=game_name)
        s_lbl.add_css_class("caption")
        s_lbl.add_css_class("dim-label")
        title_box.append(t_lbl)
        title_box.append(s_lbl)
        header.set_title_widget(title_box)
        wrapper.append(header)

        # Main Box
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        main_box.set_margin_start(16)
        main_box.set_margin_end(16)
        main_box.set_margin_top(12)
        main_box.set_margin_bottom(16)
        wrapper.append(main_box)

        # Instructions
        desc_lbl = Gtk.Label(label=translate("ui.profiles.url_import.instructions"))
        desc_lbl.set_wrap(True)
        desc_lbl.set_xalign(0)
        desc_lbl.add_css_class("dim-label")
        desc_lbl.add_css_class("caption")
        main_box.append(desc_lbl)

        # Profile Name Entry
        name_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name_lbl = Gtk.Label(label=translate("ui.profiles.url_import.profile_name_label"))
        name_lbl.set_xalign(0)
        self.name_entry = Gtk.Entry()
        self.name_entry.set_hexpand(True)
        self.name_entry.set_text(translate("ui.profiles.url_import.default_name"))
        self.name_entry.set_placeholder_text(translate("ui.profiles.url_import.name_placeholder"))
        name_box.append(name_lbl)
        name_box.append(self.name_entry)
        main_box.append(name_box)

        # Text View in Scrolled Window
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_min_content_height(180)
        scrolled.add_css_class("card")

        self.text_view = Gtk.TextView()
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text_view.set_left_margin(8)
        self.text_view.set_right_margin(8)
        self.text_view.set_top_margin(8)
        self.text_view.set_bottom_margin(8)
        self.buffer = self.text_view.get_buffer()
        self.buffer.connect("changed", self._on_text_changed)
        scrolled.set_child(self.text_view)
        main_box.append(scrolled)

        # Counter & Action Bar
        bottom_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.status_lbl = Gtk.Label(
            label=translate_plural("ui.profiles.url_import.detected_count", count=0)
        )
        self.status_lbl.set_hexpand(True)
        self.status_lbl.set_xalign(0)
        self.status_lbl.add_css_class("caption")
        self.status_lbl.add_css_class("dim-label")

        self.btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        self.btn_cancel.connect("clicked", lambda _: self.close())

        self.btn_import = Gtk.Button(label=translate("ui.profiles.url_import.import_btn"))
        self.btn_import.add_css_class("suggested-action")
        self.btn_import.set_sensitive(False)
        self.btn_import.connect("clicked", self._on_do_import_clicked)

        bottom_box.append(self.status_lbl)
        bottom_box.append(self.btn_cancel)
        bottom_box.append(self.btn_import)
        main_box.append(bottom_box)

    def _get_text(self) -> str:
        start = self.buffer.get_start_iter()
        end = self.buffer.get_end_iter()
        return self.buffer.get_text(start, end, False)

    def _on_text_changed(self, _buf: Any) -> None:
        from dunamodmanager.core.models.enums import ModSourceType
        from dunamodmanager.core.parser import get_game_domain
        from dunamodmanager.core.utils.mod_url_parser import parse_mod_links

        # Limit synchronous preview work before copying or parsing the buffer.
        if self.buffer.get_char_count() > 256 * 1024:
            self.status_lbl.set_text(translate("ui.profiles.url_import.preview_limit"))
            self.btn_import.set_sensitive(False)
            return
        text = self._get_text()
        try:
            links = parse_mod_links(text, filter_game=None, max_matches=1000)
        except ValueError:
            self.status_lbl.set_text(translate("ui.profiles.url_import.preview_limit"))
            self.btn_import.set_sensitive(False)
            return
        count = len(links)
        target_domain = get_game_domain(self.game_name).lower().strip()
        game_links = [
            lnk
            for lnk in links
            if lnk.source != ModSourceType.NEXUS
            or not target_domain
            or lnk.game_domain == target_domain
        ]
        game_count = len(game_links)

        if count == 0:
            self.status_lbl.set_text(
                translate_plural("ui.profiles.url_import.detected_count", count=0)
            )
            self.btn_import.set_sensitive(False)
        elif game_count != count:
            txt = translate(
                "ui.profiles.url_import.detected_count_game_filtered",
                count=count,
                game_count=game_count,
                game_name=self.game_name,
            )
            self.status_lbl.set_text(txt)
            self.btn_import.set_sensitive(game_count > 0)
        else:
            txt = translate_plural("ui.profiles.url_import.detected_count", count=count)
            self.status_lbl.set_text(txt)
            self.btn_import.set_sensitive(True)

    def destroy(self) -> None:
        self._on_dialog_close()
        super().destroy()

    def _on_dialog_close(self, *_args: Any) -> bool:
        self._closed = True
        return False

    def _on_do_import_clicked(self, _btn: Any) -> None:
        text = self._get_text().strip()
        pname = self.name_entry.get_text().strip() or translate(
            "ui.profiles.url_import.default_name"
        )
        if not text:
            return

        self.btn_import.set_sensitive(False)
        self.btn_cancel.set_sensitive(False)
        self.status_lbl.set_text(translate("ui.profiles.importing_progress"))

        def _task() -> Any:
            return self.manager.import_profile_from_text(self.game_name, text, profile_name=pname)

        def _success(res: Any) -> None:
            if self._closed:
                return
            if self.on_imported:
                self.on_imported(res)
            self.close()

        def _error(err: Any) -> None:
            if self._closed:
                return
            self.btn_import.set_sensitive(True)
            self.btn_cancel.set_sensitive(True)
            self.status_lbl.set_text(translate("ui.profiles.import_error", error=err))

        run_in_background(_task, _success, _error)
