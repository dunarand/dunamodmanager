"""Non-intrusive onboarding card for framework-centric Proton games."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, cast

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import OverrideStatus, ProtonPrefixState
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.proton.environment import (
    OverrideEvaluationResult,
    ProtonEnvironmentService,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.adaptive_actions import AdaptiveActions
from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.constants import SPACING_COMPACT, SPACING_NORMAL
from dunamodmanager.gui.controllers.base import run_in_background
from dunamodmanager.gui.dialogs.override_detail_dialog import (
    OverrideDetailDialog,
    create_labeled_icon_button,
    format_override_status_source,
)
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.markup import safe_markup_escape

logger = logging.getLogger(__name__)


class FrameworkOnboardingCard(Gtk.Box):
    """Inline setup card guiding users through Proton DLL overrides and framework installation."""

    def __init__(
        self,
        parent_window: Gtk.Window | None = None,
        proton_service: ProtonEnvironmentService | None = None,
        on_toast: Callable[[str], None] | None = None,
        on_enable_mod: Callable[[str, OverrideEvaluationResult], bool] | None = None,
        has_disabled_framework_mod: Callable[[str, OverrideEvaluationResult], bool] | None = None,
    ) -> None:
        super().__init__(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=SPACING_NORMAL,
            visible=False,
            margin_top=SPACING_NORMAL,
            margin_bottom=SPACING_NORMAL,
            margin_start=SPACING_NORMAL,
            margin_end=SPACING_NORMAL,
        )
        self.parent_window = parent_window
        self.proton_service = proton_service or ProtonEnvironmentService()
        self.on_toast = on_toast
        self.on_enable_mod = on_enable_mod
        self.has_disabled_framework_mod = has_disabled_framework_mod

        self.game_id: str | None = None
        self.evaluations: list[OverrideEvaluationResult] = []
        self._signal_connections: list[tuple[Any, int]] = []
        self._active_rows: list[Gtk.Widget] = []
        self._refresh_generation: int = 0
        self._destroyed = False

        self.preferences_group = Adw.PreferencesGroup()
        header_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACING_COMPACT)
        self._heading = Gtk.Label(xalign=0, wrap=True, use_markup=True)
        self._heading.add_css_class("heading")
        self._description = Gtk.Label(xalign=0, wrap=True, use_markup=True)
        self._description.add_css_class("dim-label")
        header_text.append(self._heading)
        header_text.append(self._description)

        header_suffix = CompactWrapBox(spacing=SPACING_COMPACT)

        self.btn_recheck = icons.create_symbolic_button(
            icons.REFRESH,
            tooltip_text=translate("ui.framework_onboarding.recheck_tooltip"),
        )
        self.btn_recheck.set_valign(Gtk.Align.CENTER)
        hid_recheck = self.btn_recheck.connect("clicked", self._on_recheck_clicked)
        self._signal_connections.append((self.btn_recheck, hid_recheck))
        header_suffix.append(self.btn_recheck)

        self.btn_dismiss = Gtk.Button(
            label=translate("ui.framework_onboarding.dismiss_button"),
            tooltip_text=translate("ui.framework_onboarding.dismiss_tooltip"),
            valign=Gtk.Align.CENTER,
        )
        self.btn_dismiss.add_css_class("flat")
        hid_dismiss = self.btn_dismiss.connect("clicked", self._on_dismiss_clicked)
        self._signal_connections.append((self.btn_dismiss, hid_dismiss))
        header_suffix.append(self.btn_dismiss)
        self.append(AdaptiveActions(header_text, header_suffix))
        self.append(self.preferences_group)

        # Primary check widget references for direct inspection
        self.dll_override_row: Adw.ActionRow | None = None
        self.core_files_row: Adw.ActionRow | None = None
        self.btn_details: Gtk.Button | None = None
        self.btn_copy_steam_option: Gtk.Button | None = None
        self.btn_apply_prefix: Gtk.Button | None = None
        self.btn_core_action: Gtk.Button | None = None

        self.connect("destroy", self._on_destroy)

    def refresh_for_game(self, game_id: str | None) -> None:
        """Asynchronously evaluate onboarding state for a game and update card visibility."""
        self._refresh_generation += 1
        current_gen = self._refresh_generation
        self.game_id = game_id

        if not game_id:
            self.set_visible(False)
            return

        def _task() -> tuple[str, str, list[OverrideEvaluationResult]]:
            plugin = plugin_registry.find_plugin(game_id)
            if (
                plugin is None
                or not plugin.is_configured
                or not plugin.framework_onboarding.enabled
                or plugin.dismissed_framework_onboarding
            ):
                return "", "", []

            platform = self.proton_service.detect_installed_binary_platform(plugin)
            if platform != "linux" and not self.proton_service.is_proton_environment_applicable(
                plugin
            ):
                return "", "", []

            ev = self.proton_service.evaluate_framework_onboarding(plugin)
            if ev is None:
                return "", "", []

            # Auto-hide once the check is installed and its override is satisfied
            if (
                ev.all_probes_present
                and ev.is_satisfied
                and ev.linux_loader_executable
                and not ev.unmanaged_windows_dlls
            ):
                return "", "", []

            framework_name = (
                getattr(plugin.framework_onboarding, "framework_name", "")
                or ev.rule.name
                or plugin.framework_onboarding.title
                or plugin.framework_onboarding.rule_id
            )
            return (
                plugin.game_id,
                framework_name,
                [ev],
            )

        def _on_success(result: tuple[str, str, list[OverrideEvaluationResult]]) -> None:
            if self._destroyed or current_gen != self._refresh_generation:
                return
            resolved_game_id, framework_name, evals = result
            if not evals:
                self.evaluations = []
                self.set_visible(False)
                return
            self.game_id = resolved_game_id
            self.evaluations = evals
            self._render_evaluations(framework_name, evals)
            self.set_visible(True)

        def _on_error(exc: Exception) -> None:
            logger.debug("Framework onboarding evaluation failed: %s", exc)
            if not self._destroyed and current_gen == self._refresh_generation:
                self.set_visible(False)

        run_in_background(_task, _on_success, _on_error)

    def _clear_rows(self) -> None:
        for row in self._active_rows:
            try:
                self.preferences_group.remove(row)
            except Exception as e:
                logger.debug("Row removal skipped: %s", e)
        self._active_rows.clear()
        self.dll_override_row = None
        self.core_files_row = None
        self.btn_details = None
        self.btn_copy_steam_option = None
        self.btn_apply_prefix = None
        self.btn_core_action = None

    def _render_evaluations(
        self,
        framework_name: str,
        evals: list[OverrideEvaluationResult],
    ) -> None:
        self._clear_rows()
        self._heading.set_label(
            safe_markup_escape(
                translate(
                    "ui.framework_onboarding.group_title",
                    framework_name=framework_name,
                )
            )
        )
        is_linux_native = any(ev.is_linux_native for ev in evals)
        self._description.set_label(
            safe_markup_escape(
                translate(
                    "ui.framework_onboarding.group_description_linux"
                    if is_linux_native
                    else "ui.framework_onboarding.group_description",
                    framework_name=framework_name,
                )
            )
        )

        for idx, ev in enumerate(evals):
            dll_row, details_btn, copy_btn, apply_btn = self._build_dll_override_row(ev)
            core_row, core_btn = self._build_core_files_row(ev)

            for row in (dll_row, core_row):
                self.preferences_group.add(row)
                self._active_rows.append(row)

            if idx == 0:
                self.dll_override_row = cast(Adw.ActionRow, dll_row.text)
                self.core_files_row = cast(Adw.ActionRow, core_row.text)
                self.btn_details = details_btn
                self.btn_copy_steam_option = copy_btn
                self.btn_apply_prefix = apply_btn
                self.btn_core_action = core_btn

    def _build_dll_override_row(
        self,
        ev: OverrideEvaluationResult,
    ) -> tuple[AdaptiveActions, Gtk.Button, Gtk.Button, Gtk.Button]:
        rule = ev.rule
        if ev.is_linux_native:
            wrapper_name = ev.linux_wrapper_name
            if not wrapper_name:
                row = Adw.ActionRow(
                    title=safe_markup_escape(
                        translate("ui.framework_onboarding.linux_launch_wrapper_title_pending")
                    )
                )
                subtitle = translate(
                    "ui.framework_onboarding.linux_launch_wrapper_subtitle_pending",
                    name=rule.name,
                )
                row.add_prefix(icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"]))
            else:
                wrapper_cmd = f"./{wrapper_name} %command%"
                row = Adw.ActionRow(
                    title=safe_markup_escape(
                        translate(
                            "ui.framework_onboarding.linux_launch_wrapper_title",
                            wrapper=wrapper_name,
                        )
                    )
                )
                if ev.status in (
                    OverrideStatus.SATISFIED_STEAM,
                    OverrideStatus.SATISFIED_BOTH,
                ):
                    if ev.linux_loader_executable:
                        subtitle = translate(
                            "ui.framework_onboarding.linux_launch_wrapper_subtitle_configured",
                            cmd=wrapper_cmd,
                        )
                        row.add_prefix(
                            icons.create_symbolic_icon(icons.BADGE_CHECK, css_classes=["success"])
                        )
                    else:
                        subtitle = translate("ui.framework_onboarding.linux_not_executable_warning")
                        row.add_prefix(
                            icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"])
                        )
                else:
                    subtitle = translate(
                        "ui.framework_onboarding.linux_launch_wrapper_subtitle_missing",
                        cmd=wrapper_cmd,
                    )
                    row.add_prefix(
                        icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"])
                    )
        else:
            row = Adw.ActionRow(
                title=safe_markup_escape(
                    translate(
                        "ui.framework_onboarding.dll_override_title",
                        dll=rule.target_dll,
                    )
                )
            )
            if ev.status in (
                OverrideStatus.SATISFIED_PREFIX,
                OverrideStatus.SATISFIED_STEAM,
                OverrideStatus.SATISFIED_BOTH,
            ):
                source_label = format_override_status_source(ev.status)
                subtitle = translate(
                    "ui.framework_onboarding.dll_override_subtitle_configured",
                    source=source_label,
                    dll=rule.target_dll,
                    override_type=rule.override_type,
                )
                row.add_prefix(
                    icons.create_symbolic_icon(icons.BADGE_CHECK, css_classes=["success"])
                )
            elif ev.prefix_state == ProtonPrefixState.UNINITIALIZED:
                subtitle = translate("ui.framework_onboarding.dll_override_subtitle_uninitialized")
                row.add_prefix(icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"]))
            elif ev.prefix_state == ProtonPrefixState.BUSY:
                subtitle = translate("ui.framework_onboarding.dll_override_subtitle_prefix_busy")
                row.add_prefix(icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"]))
            else:
                subtitle = translate(
                    "ui.framework_onboarding.dll_override_subtitle_missing",
                    dll=rule.target_dll,
                )
                row.add_prefix(icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"]))

        row.set_subtitle(safe_markup_escape(subtitle))

        actions_box = CompactWrapBox(spacing=SPACING_COMPACT)

        btn_details = create_labeled_icon_button(
            icons.INFORMATION,
            label=translate("ui.framework_onboarding.details_button"),
            tooltip=translate("ui.framework_onboarding.details_tooltip"),
        )
        btn_details.connect("clicked", lambda _b, item=ev: self._on_details_clicked(item))
        actions_box.append(btn_details)

        btn_copy = create_labeled_icon_button(
            icons.COPY,
            label=translate("ui.framework_onboarding.copy_steam_option_button"),
            tooltip=translate(
                "ui.framework_onboarding.linux_copy_steam_option_tooltip"
                if ev.is_linux_native
                else "ui.framework_onboarding.copy_steam_option_tooltip"
            ),
        )
        if ev.is_linux_native and not ev.linux_wrapper_name:
            btn_copy.set_sensitive(False)
        btn_copy.connect("clicked", lambda _b, item=ev: self._on_copy_clicked(item))
        actions_box.append(btn_copy)

        btn_apply = Gtk.Button(
            label=translate("ui.framework_onboarding.apply_prefix_button"),
            tooltip_text=translate("ui.framework_onboarding.apply_prefix_tooltip"),
            valign=Gtk.Align.CENTER,
        )
        btn_apply.add_css_class("suggested-action")

        if ev.is_linux_native:
            btn_details.set_visible(False)
            if not ev.linux_loader_executable:
                btn_apply.set_label(
                    translate("ui.framework_onboarding.linux_make_executable_button")
                )
                btn_apply.set_tooltip_text(
                    translate("ui.framework_onboarding.linux_make_executable_tooltip")
                )
                btn_apply.set_sensitive(True)
                btn_apply.connect(
                    "clicked",
                    lambda b, item=ev: self._on_make_executable_clicked(b, item),
                )
            else:
                btn_apply.set_visible(False)
        else:
            can_apply = ev.prefix_state == ProtonPrefixState.READY and ev.status not in (
                OverrideStatus.SATISFIED_PREFIX,
                OverrideStatus.SATISFIED_BOTH,
            )
            btn_apply.set_sensitive(can_apply)
            btn_apply.connect(
                "clicked",
                lambda b, item=ev: self._on_apply_prefix_clicked(b, item),
            )

        actions_box.append(btn_apply)
        return AdaptiveActions(row, actions_box), btn_details, btn_copy, btn_apply

    def _build_core_files_row(
        self,
        ev: OverrideEvaluationResult,
    ) -> tuple[AdaptiveActions, Gtk.Button]:
        actions = CompactWrapBox(spacing=SPACING_COMPACT)
        rule = ev.rule
        row = Adw.ActionRow(
            title=safe_markup_escape(
                translate("ui.framework_onboarding.core_files_title", name=rule.name)
            )
        )

        if ev.all_probes_present:
            if ev.is_linux_native and ev.unmanaged_windows_dlls:
                row.set_subtitle(
                    safe_markup_escape(
                        translate("ui.framework_onboarding.linux_unmanaged_dll_warning")
                    )
                )
                row.add_prefix(icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"]))
                status_lbl = Gtk.Label(
                    label=translate("ui.framework_onboarding.core_files_installed"),
                    valign=Gtk.Align.CENTER,
                )
                status_lbl.add_css_class("warning")
                status_lbl.add_css_class("caption")
                actions.append(status_lbl)
                btn_action = Gtk.Button(
                    label=translate("ui.framework_onboarding.core_files_installed"),
                    sensitive=False,
                    visible=False,
                )
                actions.append(btn_action)
                return AdaptiveActions(row, actions), btn_action

            row.set_subtitle(
                safe_markup_escape(
                    translate("ui.framework_onboarding.core_files_subtitle_installed")
                )
            )
            row.add_prefix(icons.create_symbolic_icon(icons.BADGE_CHECK, css_classes=["success"]))
            status_lbl = Gtk.Label(
                label=translate("ui.framework_onboarding.core_files_installed"),
                valign=Gtk.Align.CENTER,
            )
            status_lbl.add_css_class("success")
            status_lbl.add_css_class("caption")
            actions.append(status_lbl)
            btn_action = Gtk.Button(
                label=translate("ui.framework_onboarding.core_files_installed"),
                sensitive=False,
                visible=False,
            )
            actions.append(btn_action)
            return AdaptiveActions(row, actions), btn_action

        row.set_subtitle(
            safe_markup_escape(
                translate(
                    "ui.framework_onboarding.core_files_subtitle_missing",
                    name=rule.name,
                )
            )
        )
        row.add_prefix(icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"]))

        has_local_disabled = bool(
            self.game_id
            and self.has_disabled_framework_mod is not None
            and self.has_disabled_framework_mod(self.game_id, ev)
        )
        if has_local_disabled:
            btn_action = Gtk.Button(
                label=translate("ui.framework_onboarding.enable_mod_button"),
                valign=Gtk.Align.CENTER,
            )
            btn_action.add_css_class("suggested-action")
            btn_action.connect(
                "clicked",
                lambda _b, item=ev: self._on_enable_mod_clicked(item),
            )
        else:
            btn_action = create_labeled_icon_button(
                icons.OPEN_IN_BROWSER,
                label=translate("ui.framework_onboarding.download_button"),
            )
            btn_action.set_valign(Gtk.Align.CENTER)
            target_url = self._resolve_download_url(ev)
            btn_action.set_sensitive(bool(target_url))
            btn_action.connect(
                "clicked",
                lambda _b, url=target_url: open_url(url) if url else None,
            )

        actions.append(btn_action)
        return AdaptiveActions(row, actions), btn_action

    def _resolve_download_url(self, ev: OverrideEvaluationResult) -> str:
        if ev.rule.url:
            return ev.rule.url
        if self.game_id:
            plugin = plugin_registry.find_plugin(self.game_id)
            if plugin and plugin.framework_onboarding.docs_url:
                return plugin.framework_onboarding.docs_url
        return ""

    def _on_details_clicked(self, ev: OverrideEvaluationResult) -> None:
        if not self.game_id:
            return
        dialog = OverrideDetailDialog(
            parent=self.parent_window,
            game_id=self.game_id,
            evaluation=ev,
            proton_service=self.proton_service,
            on_changed=lambda: self.refresh_for_game(self.game_id),
        )
        dialog.present()

    def _on_copy_clicked(self, ev: OverrideEvaluationResult) -> None:
        display = Gdk.Display.get_default()
        if display is not None:
            clipboard = display.get_clipboard()
            clipboard.set(ev.merged_launch_options)
        if self.on_toast is not None:
            self.on_toast(translate("ui.proton_overrides.copied_launch_options_toast"))

    def _on_make_executable_clicked(
        self,
        btn: Gtk.Button,
        ev: OverrideEvaluationResult,
    ) -> None:
        if self._destroyed or not self.game_id:
            return
        game_id = self.game_id
        loader_name = ev.linux_wrapper_name
        btn.set_sensitive(False)

        def _task() -> bool:
            plugin = plugin_registry.find_plugin(game_id)
            if plugin is None:
                return False
            return self.proton_service.ensure_loader_executable(plugin, loader_name)

        def _on_success(ok: bool) -> None:
            if self._destroyed or self.game_id != game_id:
                return
            if ok and self.on_toast is not None:
                self.on_toast(translate("ui.framework_onboarding.linux_made_executable_toast"))
            if not ok and self.on_toast is not None:
                self.on_toast(translate("ui.framework_onboarding.linux_executable_error_toast"))
            self.refresh_for_game(game_id)

        def _on_error(exc: Exception) -> None:
            if self._destroyed or self.game_id != game_id:
                return
            logger.debug("Failed setting executable permissions: %s", exc)
            if self.on_toast is not None:
                self.on_toast(translate("ui.framework_onboarding.linux_executable_error_toast"))
            self.refresh_for_game(game_id)

        run_in_background(_task, _on_success, _on_error)

    def _on_apply_prefix_clicked(
        self,
        btn: Gtk.Button,
        ev: OverrideEvaluationResult,
    ) -> None:
        if self._destroyed or not self.game_id:
            return
        game_id = self.game_id
        rule = ev.rule
        btn.set_sensitive(False)

        def _task() -> bool:
            plugin = plugin_registry.find_plugin(game_id)
            if plugin is None:
                return False
            return self.proton_service.apply_prefix_override(
                plugin,
                rule.target_dll,
                rule.override_type,
                prefix_dir=ev.prefix_path,
            )

        def _on_success(ok: bool) -> None:
            if self._destroyed or self.game_id != game_id:
                return
            if ok:
                if self.on_toast is not None:
                    self.on_toast(
                        translate(
                            "ui.proton_overrides.applied_toast",
                            dll=rule.target_dll,
                            override_type=rule.override_type,
                        )
                    )
            else:
                if self.on_toast is not None:
                    self.on_toast(translate("ui.proton_overrides.apply_error_toast"))
            self.refresh_for_game(game_id)

        def _on_error(exc: Exception) -> None:
            if self._destroyed or self.game_id != game_id:
                return
            logger.error("Failed to apply Proton DLL override from onboarding card: %s", exc)
            if self.on_toast is not None:
                self.on_toast(translate("ui.proton_overrides.apply_error_toast"))
            self.refresh_for_game(game_id)

        run_in_background(_task, _on_success, _on_error)

    def _on_enable_mod_clicked(self, ev: OverrideEvaluationResult) -> None:
        if not self.game_id or self.on_enable_mod is None:
            return
        self.on_enable_mod(self.game_id, ev)

    def _on_recheck_clicked(self, _btn: Gtk.Button) -> None:
        if self._destroyed or not self.game_id:
            return
        self.refresh_for_game(self.game_id)

    def _on_dismiss_clicked(self, _btn: Gtk.Button) -> None:
        if not self.game_id:
            return
        game_id = self.game_id
        self.set_visible(False)

        def _task() -> bool:
            self.proton_service.dismiss_framework_onboarding(game_id, True)
            return True

        def _on_done(_ok: bool) -> None:
            pass

        def _on_error(exc: Exception) -> None:
            logger.debug("Failed to persist onboarding dismissal: %s", exc)

        run_in_background(_task, _on_done, _on_error)

    def _on_destroy(self, *_args: Any) -> None:
        self._destroyed = True
        self._refresh_generation += 1
        for obj, hid in self._signal_connections:
            try:
                obj.disconnect(hid)
            except Exception as e:
                logger.debug("Signal disconnect skipped: %s", e)
        self._signal_connections.clear()
