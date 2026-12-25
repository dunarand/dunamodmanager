"""Educational and actionable detail dialog for Proton DLL overrides."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import OverrideStatus, ProtonPrefixState
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.proton.environment import (
    OverrideEvaluationResult,
    ProtonEnvironmentService,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.constants import (
    DIALOG_SIZE_STANDARD,
    SPACING_COMPACT,
    SPACING_LARGE,
    SPACING_NORMAL,
)
from dunamodmanager.gui.controllers.base import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape

logger = logging.getLogger(__name__)


def format_override_status_source(status: OverrideStatus) -> str:
    """Format an OverrideStatus value into a localized source description."""
    if status == OverrideStatus.SATISFIED_BOTH:
        return translate("ui.framework_onboarding.source_both")
    if status == OverrideStatus.SATISFIED_PREFIX:
        return translate("ui.framework_onboarding.source_proton_reg")
    if status == OverrideStatus.SATISFIED_STEAM:
        return translate("ui.framework_onboarding.source_steam_vdf")
    return ""


def create_labeled_icon_button(
    icon_name: str,
    label: str,
    tooltip: str | None = None,
) -> Gtk.Button:
    """Create a button with a symbolic icon and a visible action label."""
    btn = Gtk.Button(child=icons.create_symbolic_button_content(icon_name, label))
    if tooltip:
        btn.set_tooltip_text(tooltip)
    return btn


class OverrideDetailDialog(Adw.Window):
    """Modal window explaining what a Proton DLL override does and how to apply it."""

    def __init__(
        self,
        parent: Gtk.Window | None,
        game_id: str,
        evaluation: OverrideEvaluationResult,
        proton_service: ProtonEnvironmentService | None = None,
        on_changed: Callable[[], None] | None = None,
        show_ignore_button: bool = False,
    ) -> None:
        super().__init__(
            title=translate(
                "ui.proton_overrides.detail_dialog.title",
                name=evaluation.rule.name,
            ),
            modal=True,
            default_width=DIALOG_SIZE_STANDARD[0],
            default_height=DIALOG_SIZE_STANDARD[1],
        )
        if parent is not None and isinstance(parent, Gtk.Window):
            self.set_transient_for(parent)

        self.game_id = game_id
        self.evaluation = evaluation
        self.proton_service = proton_service or ProtonEnvironmentService()
        self.on_changed = on_changed
        self.show_ignore_button = show_ignore_button
        self._closed = False
        self._signal_connections: list[tuple[Any, int]] = []
        bind_escape_to_close(self)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        toolbar_view = Adw.ToolbarView()
        self.toast_overlay.set_child(toolbar_view)

        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            vexpand=True,
        )
        toolbar_view.set_content(scrolled)

        clamp = Adw.Clamp(
            maximum_size=560,
            margin_top=SPACING_LARGE,
            margin_bottom=SPACING_LARGE,
            margin_start=SPACING_LARGE,
            margin_end=SPACING_LARGE,
        )
        scrolled.set_child(clamp)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACING_LARGE)
        clamp.set_child(content_box)

        # 1. Explanation & Current Status Group
        rule = self.evaluation.rule
        explanation_group = Adw.PreferencesGroup(
            title=safe_markup_escape(
                translate("ui.proton_overrides.detail_dialog.explanation_title")
            ),
            description=safe_markup_escape(
                translate(
                    "ui.proton_overrides.detail_dialog.explanation_body",
                    dll=rule.target_dll,
                )
            ),
        )
        content_box.append(explanation_group)

        self.status_row = Adw.ActionRow(
            title=safe_markup_escape(translate("ui.proton_overrides.detail_dialog.status_title"))
        )
        self._status_icon_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            valign=Gtk.Align.CENTER,
        )
        self.status_row.add_prefix(self._status_icon_box)
        explanation_group.add(self.status_row)

        # 2. Option 1: Automatic Proton Prefix Configuration
        prefix_group = Adw.PreferencesGroup(
            title=safe_markup_escape(translate("ui.proton_overrides.detail_dialog.prefix_title"))
        )
        content_box.append(prefix_group)

        user_reg_path = (
            str(self.evaluation.prefix_path / "user.reg")
            if self.evaluation.prefix_path is not None
            else translate("ui.proton_overrides.detail_dialog.prefix_path_unavailable")
        )
        self.prefix_path_row = Adw.ActionRow(
            title=safe_markup_escape(
                translate("ui.proton_overrides.detail_dialog.prefix_path_title")
            ),
            subtitle=safe_markup_escape(user_reg_path),
        )
        self.prefix_path_row.set_subtitle_selectable(True)
        self.prefix_path_row.add_prefix(icons.create_symbolic_icon(icons.PROTON_PREFIX))
        prefix_group.add(self.prefix_path_row)

        self.prefix_section_row = Adw.ActionRow(
            title=safe_markup_escape(
                translate("ui.proton_overrides.detail_dialog.prefix_section_title")
            ),
            subtitle=safe_markup_escape("[Software\\\\Wine\\\\DllOverrides]"),
        )
        self.prefix_section_row.set_subtitle_selectable(True)
        prefix_group.add(self.prefix_section_row)

        entry_literal = f'"{rule.target_dll}"="{rule.override_type}"'
        self.prefix_entry_row = Adw.ActionRow(
            title=safe_markup_escape(
                translate("ui.proton_overrides.detail_dialog.prefix_entry_title")
            ),
            subtitle=safe_markup_escape(entry_literal),
        )
        self.prefix_entry_row.set_subtitle_selectable(True)
        self.prefix_entry_row.add_prefix(icons.create_symbolic_icon(icons.PROTON_DLL))

        self.btn_apply_prefix = Gtk.Button(
            label=translate("ui.proton_overrides.detail_dialog.apply_button"),
            valign=Gtk.Align.CENTER,
        )
        self.btn_apply_prefix.add_css_class("suggested-action")
        hid_apply = self.btn_apply_prefix.connect("clicked", self._on_apply_clicked)
        self._signal_connections.append((self.btn_apply_prefix, hid_apply))
        self.prefix_entry_row.add_suffix(self.btn_apply_prefix)
        prefix_group.add(self.prefix_entry_row)

        self.prefix_warning_label = Gtk.Label(
            xalign=0.0,
            wrap=True,
            visible=False,
        )
        self.prefix_warning_label.add_css_class("warning")
        self.prefix_warning_label.add_css_class("caption")
        content_box.append(self.prefix_warning_label)

        # 3. Option 2: Steam Launch Options
        launch_group = Adw.PreferencesGroup(
            title=safe_markup_escape(
                translate("ui.proton_overrides.detail_dialog.launch_options_title")
            ),
            description=safe_markup_escape(
                translate("ui.proton_overrides.detail_dialog.launch_options_description")
            ),
        )
        content_box.append(launch_group)

        launch_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=SPACING_COMPACT,
        )
        # Use a selectable monospace Gtk.Label rather than a read-only Gtk.Entry
        # so long launch options wrap cleanly and avoid Gtk.Text's touch magnifier
        # popover positioning/controller issues on touchscreens.
        self.launch_options_entry = Gtk.Label(
            label=self.evaluation.merged_launch_options,
            selectable=True,
            wrap=True,
            wrap_mode=Pango.WrapMode.CHAR,
            xalign=0.0,
            hexpand=True,
            valign=Gtk.Align.CENTER,
        )
        self.launch_options_entry.add_css_class("monospace")
        launch_box.append(self.launch_options_entry)

        self.btn_copy_launch_options = create_labeled_icon_button(
            icons.COPY,
            label=translate("ui.proton_overrides.detail_dialog.copy_button"),
            tooltip=translate("ui.framework_onboarding.copy_steam_option_tooltip"),
        )
        self.btn_copy_launch_options.set_valign(Gtk.Align.CENTER)
        hid_copy = self.btn_copy_launch_options.connect("clicked", self._on_copy_clicked)
        self._signal_connections.append((self.btn_copy_launch_options, hid_copy))
        launch_box.append(self.btn_copy_launch_options)

        launch_row = Adw.PreferencesRow(activatable=False)
        launch_row_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            margin_top=SPACING_NORMAL,
            margin_bottom=SPACING_NORMAL,
            margin_start=SPACING_NORMAL,
            margin_end=SPACING_NORMAL,
        )
        launch_row_box.append(launch_box)
        launch_row.set_child(launch_row_box)
        launch_group.add(launch_row)

        # 4. Bottom Action Bar
        footer_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=SPACING_NORMAL,
            halign=Gtk.Align.END,
        )
        content_box.append(footer_box)

        self.btn_ignore = Gtk.Button(
            label=translate("ui.proton_overrides.detail_dialog.ignore_button"),
            visible=self.show_ignore_button,
        )
        hid_ignore = self.btn_ignore.connect("clicked", self._on_ignore_clicked)
        self._signal_connections.append((self.btn_ignore, hid_ignore))
        footer_box.append(self.btn_ignore)

        self.btn_close = Gtk.Button(
            label=translate("ui.proton_overrides.detail_dialog.close_button"),
        )
        hid_close = self.btn_close.connect("clicked", lambda *_: self.close())
        self._signal_connections.append((self.btn_close, hid_close))
        footer_box.append(self.btn_close)

        self.connect("close-request", self._on_close_request)
        self._refresh_state_widgets()

    def _refresh_state_widgets(self) -> None:
        """Synchronize status labels and button sensitivity with current evaluation."""
        child = self._status_icon_box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self._status_icon_box.remove(child)
            child = next_child

        if self.evaluation.status in (
            OverrideStatus.SATISFIED_PREFIX,
            OverrideStatus.SATISFIED_STEAM,
            OverrideStatus.SATISFIED_BOTH,
        ):
            source_label = format_override_status_source(self.evaluation.status)
            self.status_row.set_subtitle(
                safe_markup_escape(
                    translate(
                        "ui.proton_overrides.detail_dialog.status_configured",
                        source=source_label,
                    )
                )
            )
            icon = icons.create_symbolic_icon(icons.BADGE_CHECK, css_classes=["success"])
            self._status_icon_box.append(icon)
        else:
            self.status_row.set_subtitle(
                safe_markup_escape(translate("ui.proton_overrides.detail_dialog.status_missing"))
            )
            icon = icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"])
            self._status_icon_box.append(icon)

        prefix_state = self.evaluation.prefix_state
        if prefix_state == ProtonPrefixState.UNINITIALIZED:
            self.btn_apply_prefix.set_sensitive(False)
            self.prefix_warning_label.set_text(
                translate("ui.proton_overrides.detail_dialog.prefix_uninitialized_warning")
            )
            self.prefix_warning_label.set_visible(True)
        elif prefix_state == ProtonPrefixState.BUSY:
            self.btn_apply_prefix.set_sensitive(False)
            self.prefix_warning_label.set_text(
                translate("ui.proton_overrides.detail_dialog.prefix_busy_warning")
            )
            self.prefix_warning_label.set_visible(True)
        else:
            already_in_reg = self.evaluation.status in (
                OverrideStatus.SATISFIED_PREFIX,
                OverrideStatus.SATISFIED_BOTH,
            )
            self.btn_apply_prefix.set_sensitive(not already_in_reg)
            self.prefix_warning_label.set_visible(False)

        self.launch_options_entry.set_text(self.evaluation.merged_launch_options)

    def _on_apply_clicked(self, _btn: Gtk.Button) -> None:
        self.btn_apply_prefix.set_sensitive(False)
        rule = self.evaluation.rule

        def _task() -> tuple[bool, OverrideEvaluationResult | None]:
            plugin = plugin_registry.find_plugin(self.game_id)
            if plugin is None:
                return False, None
            ok = self.proton_service.apply_prefix_override(
                plugin,
                rule.target_dll,
                rule.override_type,
                prefix_dir=self.evaluation.prefix_path,
            )
            updated_eval: OverrideEvaluationResult | None = None
            evals = self.proton_service.evaluate_game_overrides(
                plugin,
                prefix_dir=self.evaluation.prefix_path,
                include_inactive_onboarding=True,
            )
            for ev in evals:
                if ev.rule.id == rule.id:
                    updated_eval = ev
                    break
            return ok, updated_eval

        def _on_success(result: tuple[bool, OverrideEvaluationResult | None]) -> None:
            if self._closed:
                return
            ok, updated_eval = result
            if updated_eval is not None:
                self.evaluation = updated_eval
            self._refresh_state_widgets()
            if ok:
                self.toast_overlay.add_toast(
                    make_plain_toast(
                        translate(
                            "ui.proton_overrides.applied_toast",
                            dll=rule.target_dll,
                            override_type=rule.override_type,
                        )
                    )
                )
                if self.on_changed is not None:
                    self.on_changed()
            else:
                if self.evaluation.prefix_state == ProtonPrefixState.UNINITIALIZED:
                    msg = translate("ui.proton_overrides.apply_error_uninitialized_toast")
                elif self.evaluation.prefix_state == ProtonPrefixState.BUSY:
                    msg = translate("ui.proton_overrides.apply_error_busy_toast")
                else:
                    msg = translate("ui.proton_overrides.apply_error_toast")
                self.toast_overlay.add_toast(make_plain_toast(msg))

        def _on_error(exc: Exception) -> None:
            if self._closed:
                return
            logger.error("Failed to apply Proton DLL override in detail dialog: %s", exc)
            self._refresh_state_widgets()
            self.toast_overlay.add_toast(
                Adw.Toast.new(translate("ui.proton_overrides.apply_error_toast"))
            )

        run_in_background(_task, _on_success, _on_error)

    def _on_copy_clicked(self, _btn: Gtk.Button) -> None:
        text = self.launch_options_entry.get_text()
        display = Gdk.Display.get_default()
        if display is not None:
            clipboard = display.get_clipboard()
            clipboard.set(text)
        self.toast_overlay.add_toast(
            Adw.Toast.new(translate("ui.proton_overrides.copied_launch_options_toast"))
        )

    def _on_ignore_clicked(self, _btn: Gtk.Button) -> None:
        target_dll = self.evaluation.rule.target_dll

        def _task() -> bool:
            self.proton_service.ignore_dll_override(self.game_id, target_dll, True)
            return True

        def _on_done(_ok: bool) -> None:
            if self._closed:
                return
            if self.on_changed is not None:
                self.on_changed()
            self.close()

        def _on_error(exc: Exception) -> None:
            if self._closed:
                return
            logger.debug("Failed to ignore DLL override: %s", exc)
            self.close()

        run_in_background(_task, _on_done, _on_error)

    def _on_close_request(self, *_args: Any) -> bool:
        self._closed = True
        for obj, hid in self._signal_connections:
            try:
                if _is_signal_connected(obj, hid):
                    obj.disconnect(hid)
            except Exception as e:
                logger.debug("Signal disconnect skipped: %s", e)
        self._signal_connections.clear()
        return False


def _is_signal_connected(obj: Any, handler_id: int) -> bool:
    """Safely check whether a GObject signal handler ID is still connected."""
    try:
        from gi.repository import GObject

        return bool(GObject.signal_handler_is_connected(obj, handler_id))
    except Exception as e:
        logger.debug("signal_handler_is_connected check failed: %s", e)
        return False
