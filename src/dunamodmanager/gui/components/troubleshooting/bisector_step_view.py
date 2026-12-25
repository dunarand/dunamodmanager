"""Bisector step view rendering binary search rounds, mod status, and test controls."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.troubleshooting.bisector import BisectorStepInfo
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import safe_markup, safe_markup_escape

logger = logging.getLogger(__name__)


class BisectorStepView(Gtk.Box):
    """View rendering an active bisection iteration and capturing user test feedback."""

    def __init__(
        self,
        step_info: BisectorStepInfo,
        on_outcome: Callable[[bool], None],
        on_launch_game: Callable[[], None] | None = None,
        on_skip_to_bisection: Callable[[], None] | None = None,
        on_apply_deployment: Callable[[], None] | None = None,
        on_configure_scope: Callable[[], None] | None = None,
        on_select_mod: Callable[[str], None] | None = None,
        on_previous_step: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16, **kwargs)
        self.step_info = step_info
        self.on_outcome = on_outcome
        self.on_launch_game = on_launch_game
        self.on_skip_to_bisection = on_skip_to_bisection
        self.on_apply_deployment = on_apply_deployment
        self.on_configure_scope = on_configure_scope
        self.on_select_mod = on_select_mod
        self.on_previous_step = on_previous_step

        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.START)
        self.set_margin_top(8)
        self.set_margin_bottom(16)

        # Stage Badge & Title
        stage_str = step_info.stage.value
        if stage_str.startswith("stage_"):
            parts = stage_str.split("_")
            if len(parts) > 1 and parts[1].isdigit():
                badge_text = f"Stage {parts[1]}"
            else:
                badge_text = stage_str.replace("_", " ").title()
        else:
            badge_text = stage_str.replace("_", " ").title()

        # Clean title to avoid redundantly repeating 'Stage X:'
        clean_title = step_info.prompt_title
        if re.match(r"^Stage\s+\d+:\s*", clean_title, re.IGNORECASE):
            clean_title = re.sub(r"^Stage\s+\d+:\s*", "", clean_title, flags=re.IGNORECASE)

        header_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        header_box.set_halign(Gtk.Align.FILL)
        header_box.set_hexpand(True)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        badge = Gtk.Label(label=f" {badge_text} ")
        badge.add_css_class("accent")
        badge.add_css_class("caption")
        top_row.append(badge)

        step_counter = Gtk.Label(
            label=translate(
                "ui.troubleshooting.bisector.step_progress",
                step=step_info.step_number,
                total=step_info.total_steps,
            )
        )
        step_counter.add_css_class("dim-label")
        top_row.append(step_counter)
        header_box.append(top_row)

        title_label = Gtk.Label()
        title_label.set_markup(
            safe_markup(
                "<span size='large' weight='bold'>{title}</span>",
                title=clean_title,
            )
        )
        title_label.set_halign(Gtk.Align.START)
        title_label.set_wrap(True)
        title_label.set_wrap_mode(Pango.WrapMode.WORD)
        title_label.set_hexpand(True)
        header_box.append(title_label)

        desc_label = Gtk.Label(label=step_info.prompt_message)
        desc_label.add_css_class("dim-label")
        desc_label.set_halign(Gtk.Align.START)
        desc_label.set_wrap(True)
        desc_label.set_wrap_mode(Pango.WrapMode.WORD)
        desc_label.set_hexpand(True)
        header_box.append(desc_label)
        self.append(header_box)

        # Deployed / Staged Mods Expander
        group = Adw.PreferencesGroup()
        if step_info.is_deployed:
            group.set_title(translate("ui.troubleshooting.bisector.active_deployment"))
            expander_title = translate(
                "ui.troubleshooting.bisector.deployed_mods",
                count=len(step_info.deployed_mod_uids),
            )
        else:
            group.set_title(translate("ui.troubleshooting.bisector.staged_loadout"))
            expander_title = translate(
                "ui.troubleshooting.bisector.mods_not_applied",
                count=len(step_info.deployed_mod_uids),
            )

        expander = Adw.ExpanderRow()
        expander.set_title(expander_title)
        if not step_info.is_deployed:
            expander.set_subtitle(
                safe_markup_escape(
                    translate(
                        "ui.troubleshooting.bisector.enable_disable_counts",
                        enable=step_info.to_enable_count,
                        disable=step_info.to_disable_count,
                    )
                )
            )
        expander.set_subtitle_lines(1)
        expander.set_title_lines(1)

        # Build (mod_uid, title) entries
        entries: list[tuple[str, str]] = []
        if step_info.deployed_mod_entries:
            entries = step_info.deployed_mod_entries
        elif step_info.deployed_mod_uids and step_info.deployed_mod_names:
            sorted_ids = sorted(list(step_info.deployed_mod_uids))
            if len(sorted_ids) == len(step_info.deployed_mod_names):
                entries = list(zip(sorted_ids, step_info.deployed_mod_names))
            else:
                entries = [("", name) for name in step_info.deployed_mod_names]
        elif step_info.deployed_mod_names:
            entries = [("", name) for name in step_info.deployed_mod_names]

        if entries:
            for mod_uid, name in entries:
                item_row = Adw.ActionRow()
                item_row.set_title(safe_markup_escape(name))
                if mod_uid and self.on_select_mod:
                    item_row.set_activatable(True)
                    item_row.add_suffix(icons.create_symbolic_icon(icons.JUMP_TO_MOD))
                    item_row.set_tooltip_text(
                        translate("ui.troubleshooting.bisector.focus_mod_tooltip", name=name)
                    )
                    item_row.connect(
                        "activated",
                        lambda *_, mid=mod_uid: self.on_select_mod and self.on_select_mod(mid),
                    )
                expander.add_row(item_row)
        else:
            empty_row = Adw.ActionRow()
            empty_row.set_title(translate("ui.troubleshooting.bisector.no_mods_deployed"))
            expander.add_row(empty_row)

        group.add(expander)
        self.append(group)

        # Alternating Primary Action Box (Apply Loadout <-> Launch Game)
        action_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        action_box.set_halign(Gtk.Align.CENTER)
        action_box.set_margin_top(4)

        status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        status_box.set_halign(Gtk.Align.CENTER)
        self.status_label = Gtk.Label()
        if step_info.deployment_drifted:
            self.status_label.set_label(translate("ui.troubleshooting.bisector.loadout_drifted"))
            self.status_label.add_css_class("warning")
        elif not step_info.is_deployed:
            self.status_label.set_label(
                translate("ui.troubleshooting.bisector.loadout_not_applied")
            )
            self.status_label.add_css_class("warning")
        else:
            self.status_label.set_label(translate("ui.troubleshooting.bisector.loadout_applied"))
            self.status_label.add_css_class("dim-label")
        status_box.append(self.status_label)
        action_box.append(status_box)

        self.btn_action = Gtk.Button()
        self.btn_action.set_halign(Gtk.Align.CENTER)
        btn_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_content.set_halign(Gtk.Align.CENTER)
        self.action_spinner = Gtk.Spinner()
        self.action_spinner.set_size_request(16, 16)
        self.action_spinner.set_visible(False)
        self.action_label = Gtk.Label()
        btn_content.append(self.action_spinner)
        btn_content.append(self.action_label)
        self.btn_action.set_child(btn_content)

        if step_info.deployment_drifted:
            self.action_label.set_label(translate("ui.troubleshooting.bisector.apply_loadout"))
            self.btn_action.set_sensitive(False)
            self.btn_action.set_tooltip_text(
                translate("ui.troubleshooting.bisector.drifted_tooltip")
            )
        elif not step_info.is_deployed:
            self.action_label.set_label(translate("ui.troubleshooting.bisector.apply_loadout"))
            self.btn_action.add_css_class("suggested-action")
            self.btn_action.set_tooltip_text(translate("ui.troubleshooting.bisector.apply_tooltip"))
        else:
            self.action_label.set_label(translate("ui.troubleshooting.bisector.launch_game"))
            if not self.on_launch_game:
                self.btn_action.set_sensitive(False)
                self.btn_action.set_tooltip_text(
                    translate("ui.troubleshooting.bisector.launch_not_configured")
                )
            else:
                self.btn_action.set_tooltip_text(
                    translate("ui.troubleshooting.bisector.launch_tooltip")
                )

        self.btn_action.connect("clicked", lambda *_: self._handle_primary_action())
        action_box.append(self.btn_action)
        self.append(action_box)

        # Feedback Controls
        controls_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        controls_box.set_margin_top(8)

        feedback_label = Gtk.Label(label=translate("ui.troubleshooting.bisector.did_issue_occur"))
        feedback_label.add_css_class("heading")
        feedback_label.set_halign(Gtk.Align.CENTER)
        controls_box.append(feedback_label)

        buttons_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        buttons_row.set_halign(Gtk.Align.CENTER)

        self.btn_crash = Gtk.Button(label=translate("ui.troubleshooting.bisector.issue_occurred"))
        self.btn_crash.add_css_class("destructive-action")
        if not step_info.is_deployed:
            self.btn_crash.set_sensitive(False)
            self.btn_crash.set_tooltip_text(
                translate("ui.troubleshooting.bisector.test_before_recording")
            )
        self.btn_crash.connect("clicked", lambda *_: self._handle_outcome(True))
        buttons_row.append(self.btn_crash)

        self.btn_clean = Gtk.Button(label=translate("ui.troubleshooting.bisector.issue_resolved"))
        self.btn_clean.add_css_class("suggested-action")
        if not step_info.is_deployed:
            self.btn_clean.set_sensitive(False)
            self.btn_clean.set_tooltip_text(
                translate("ui.troubleshooting.bisector.test_before_recording")
            )
        self.btn_clean.connect("clicked", lambda *_: self._handle_outcome(False))
        buttons_row.append(self.btn_clean)

        if step_info.can_go_back and self.on_previous_step:
            prev_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            prev_box.append(icons.create_symbolic_icon(icons.GO_BACK))
            prev_box.append(Gtk.Label(label=translate("ui.troubleshooting.bisector.prev_step")))
            self.btn_previous = Gtk.Button(child=prev_box)
            self.btn_previous.add_css_class("flat")
            self.btn_previous.set_tooltip_text(
                translate("ui.troubleshooting.bisector.undo_tooltip")
            )
            self.btn_previous.connect("clicked", lambda *_: self._handle_previous_step())
            buttons_row.append(self.btn_previous)

        self.outcome_group = Gtk.SizeGroup.new(Gtk.SizeGroupMode.HORIZONTAL)
        self.outcome_group.add_widget(self.btn_crash)
        self.outcome_group.add_widget(self.btn_clean)
        if hasattr(self, "btn_previous"):
            self.outcome_group.add_widget(self.btn_previous)

        controls_box.append(buttons_row)
        self.append(controls_box)

    def set_busy(self, busy: bool, message: str = "") -> None:
        """Update in-place controls to reflect background busy state."""
        if hasattr(self, "btn_action") and hasattr(self, "action_spinner"):
            if busy:
                self.action_spinner.set_visible(True)
                self.action_spinner.start()
                if message:
                    self.action_label.set_label(message)
                self.btn_action.set_sensitive(False)
            else:
                self.action_spinner.stop()
                self.action_spinner.set_visible(False)
                if self.step_info.deployment_drifted:
                    self.action_label.set_label(
                        translate("ui.troubleshooting.bisector.apply_loadout")
                    )
                    self.btn_action.set_sensitive(False)
                elif not self.step_info.is_deployed:
                    self.action_label.set_label(
                        translate("ui.troubleshooting.bisector.apply_loadout")
                    )
                    self.btn_action.set_sensitive(True)
                else:
                    self.action_label.set_label(
                        translate("ui.troubleshooting.bisector.launch_game")
                    )
                    self.btn_action.set_sensitive(bool(self.on_launch_game))
        if hasattr(self, "btn_crash"):
            self.btn_crash.set_sensitive(
                not busy and self.step_info.is_deployed and not self.step_info.deployment_drifted
            )
        if hasattr(self, "btn_clean"):
            self.btn_clean.set_sensitive(
                not busy and self.step_info.is_deployed and not self.step_info.deployment_drifted
            )

    def _handle_primary_action(self) -> None:
        """Handle alternating primary button action (Apply or Launch)."""
        if not self.step_info.is_deployed:
            self._handle_apply()
        else:
            self._handle_launch()

    def _handle_apply(self) -> None:
        """Handle applying current loadout to game directory."""
        if self.on_apply_deployment:
            try:
                self.set_busy(True, "Applying...")
                self.on_apply_deployment()
            except Exception as e:
                self.set_busy(False)
                logger.error("Error applying bisection loadout: %s", e)

    def _handle_launch(self) -> None:
        """Handle launching the game."""
        if self.on_launch_game:
            try:
                self.on_launch_game()
            except Exception as e:
                logger.error("Error launching game: %s", e)

    def _handle_outcome(self, crashed: bool) -> None:
        """Handle reporting outcome."""
        try:
            self.set_busy(True, "Calculating...")
            self.on_outcome(crashed)
        except Exception as e:
            self.set_busy(False)
            logger.error("Error submitting bisection outcome: %s", e)

    def _handle_configure_scope(self) -> None:
        """Handle opening mod list to pin or exclude mods from bisection."""
        if self.on_configure_scope:
            try:
                self.on_configure_scope()
            except Exception as e:
                logger.error("Error opening bisection scope configuration: %s", e)

    def _handle_skip(self) -> None:
        """Handle skipping baseline phase."""
        if self.on_skip_to_bisection:
            try:
                self.on_skip_to_bisection()
            except Exception as e:
                logger.error("Error skipping to bisection: %s", e)

    def _handle_previous_step(self) -> None:
        """Handle returning to previous bisection step."""
        if self.on_previous_step:
            try:
                self.on_previous_step()
            except Exception as e:
                logger.error("Error returning to previous step: %s", e)
