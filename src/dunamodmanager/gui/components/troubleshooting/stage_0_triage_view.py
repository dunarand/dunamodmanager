"""Guided Triage View for Stage 0 Vanilla Baseline crash in GTK 4 / libadwaita."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.troubleshooting.bisector import BisectorStepInfo
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import safe_markup_escape

logger = logging.getLogger(__name__)


class Stage0TriageView(Gtk.Box):
    """
    Renders Stage 0 Vanilla Baseline crash triage options:
    - Option (a): Verify Game Files in Steam
    - Option (b): Menu + New Game test (Base Engine vs. Save File Dependency)
    - Option (c): Prerequisite Bisection (Minimal Bootable Set Discovery)
    """

    def __init__(
        self,
        step_info: BisectorStepInfo,
        on_verify_steam: Callable[[], None] | None = None,
        on_retest_vanilla: Callable[[], None] | None = None,
        on_new_game_outcome: Callable[[bool], None] | None = None,
        on_start_prereq_bisection: Callable[[], None] | None = None,
        on_launch_game: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=20, **kwargs)
        self.step_info = step_info
        self.on_verify_steam = on_verify_steam
        self.on_retest_vanilla = on_retest_vanilla
        self.on_new_game_outcome = on_new_game_outcome
        self.on_start_prereq_bisection = on_start_prereq_bisection
        self.on_launch_game = on_launch_game

        triage_data = getattr(step_info, "triage_data", {}) or {}
        self.save_dependent_confirmed = bool(triage_data.get("save_dependent_confirmed", False))

        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.START)
        self.set_margin_top(8)
        self.set_margin_bottom(16)

        self._build_header()
        self._build_options()

    def _build_header(self) -> None:
        """Construct alert header explaining the vanilla baseline failure."""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("card")
        card.set_margin_bottom(8)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        inner.set_margin_top(16)
        inner.set_margin_bottom(16)
        inner.set_margin_start(16)
        inner.set_margin_end(16)

        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        icon = icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"])
        icon.set_pixel_size(24)
        title_box.append(icon)

        title = Gtk.Label(label=translate("ui.troubleshooting.stage_0.title"))
        title.add_css_class("title-3")
        title.set_halign(Gtk.Align.START)
        title_box.append(title)
        inner.append(title_box)

        desc = Gtk.Label()
        desc.set_wrap(True)
        desc.set_halign(Gtk.Align.START)
        desc.set_markup(safe_markup_escape(translate("ui.troubleshooting.stage_0.header_desc")))
        inner.append(desc)
        card.append(inner)
        self.append(card)

    def _build_options(self) -> None:
        """Build preferences groups for Options (a), (b), and (c)."""
        # --- Option (a): Verify Files ---
        group_a = Adw.PreferencesGroup()
        group_a.set_title(translate("ui.troubleshooting.stage_0.option_a_title"))
        group_a.set_description(translate("ui.troubleshooting.stage_0.option_a_desc"))

        row_a = Adw.ActionRow()
        row_a.set_title(translate("ui.troubleshooting.stage_0.option_a_row"))
        row_a.set_subtitle(translate("ui.troubleshooting.stage_0.option_a_sub"))

        btn_verify = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.VERIFY_GAME_FILES, translate("ui.troubleshooting.stage_0.verify_files_steam")
            )
        )
        btn_verify.set_valign(Gtk.Align.CENTER)
        btn_verify.add_css_class("flat")
        btn_verify.connect("clicked", lambda _: self.on_verify_steam and self.on_verify_steam())
        row_a.add_suffix(btn_verify)

        btn_retest = Gtk.Button(label=translate("ui.troubleshooting.stage_0.retest_vanilla"))
        btn_retest.set_valign(Gtk.Align.CENTER)
        btn_retest.add_css_class("flat")
        btn_retest.connect("clicked", lambda _: self.on_retest_vanilla and self.on_retest_vanilla())
        row_a.add_suffix(btn_retest)

        group_a.add(row_a)
        self.append(group_a)

        # --- Option (b): Menu + New Game Test ---
        group_b = Adw.PreferencesGroup()
        group_b.set_title(translate("ui.troubleshooting.stage_0.option_b_title"))
        group_b.set_description(translate("ui.troubleshooting.stage_0.option_b_desc"))

        if self.on_launch_game:
            row_b_launch = Adw.ActionRow()
            row_b_launch.set_title(translate("ui.troubleshooting.stage_0.option_b_launch"))
            row_b_launch.set_subtitle(translate("ui.troubleshooting.stage_0.option_b_launch_sub"))
            btn_launch = Gtk.Button(label=translate("ui.troubleshooting.stage_0.launch_vanilla"))
            btn_launch.set_valign(Gtk.Align.CENTER)
            btn_launch.add_css_class("flat")
            btn_launch.connect("clicked", lambda _: self.on_launch_game and self.on_launch_game())
            row_b_launch.add_suffix(btn_launch)
            group_b.add(row_b_launch)

        row_b_result = Adw.ActionRow()
        row_b_result.set_title(
            translate(
                "ui.troubleshooting.stage_0.new_game_result_step"
                if self.on_launch_game
                else "ui.troubleshooting.stage_0.new_game_result"
            )
        )
        row_b_result.set_subtitle(translate("ui.troubleshooting.stage_0.new_game_result_sub"))

        result_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        result_box.set_valign(Gtk.Align.CENTER)

        btn_crashed = Gtk.Button(label=translate("ui.troubleshooting.stage_0.new_game_crashed"))
        btn_crashed.set_valign(Gtk.Align.CENTER)
        btn_crashed.add_css_class("destructive-action")
        btn_crashed.connect(
            "clicked", lambda _: self.on_new_game_outcome and self.on_new_game_outcome(True)
        )

        btn_worked = Gtk.Button(label=translate("ui.troubleshooting.stage_0.new_game_works"))
        btn_worked.set_valign(Gtk.Align.CENTER)
        btn_worked.add_css_class("suggested-action")
        btn_worked.connect(
            "clicked", lambda _: self.on_new_game_outcome and self.on_new_game_outcome(False)
        )

        size_group_b = Gtk.SizeGroup.new(Gtk.SizeGroupMode.HORIZONTAL)
        size_group_b.add_widget(btn_crashed)
        size_group_b.add_widget(btn_worked)

        result_box.append(btn_crashed)
        result_box.append(btn_worked)
        row_b_result.add_suffix(result_box)
        group_b.add(row_b_result)

        self.append(group_b)

        # --- Option (c): Save Prerequisite Discovery ---
        group_c = Adw.PreferencesGroup()
        group_c.set_title(translate("ui.troubleshooting.stage_0.option_c_title"))
        group_c.set_description(translate("ui.troubleshooting.stage_0.option_c_desc"))

        row_c = Adw.ActionRow()
        row_c.set_title(translate("ui.troubleshooting.stage_0.option_c_row"))
        if self.save_dependent_confirmed:
            row_c.set_subtitle(translate("ui.troubleshooting.stage_0.option_c_sub_confirmed"))
        else:
            row_c.set_subtitle(translate("ui.troubleshooting.stage_0.option_c_sub_unconfirmed"))

        btn_start_prereq = Gtk.Button(
            label=translate("ui.troubleshooting.stage_0.start_prereq_discovery")
        )
        btn_start_prereq.set_valign(Gtk.Align.CENTER)
        if self.save_dependent_confirmed:
            btn_start_prereq.add_css_class("suggested-action")
        else:
            btn_start_prereq.add_css_class("flat")

        btn_start_prereq.connect(
            "clicked",
            lambda _: self.on_start_prereq_bisection and self.on_start_prereq_bisection(),
        )
        row_c.add_suffix(btn_start_prereq)

        group_c.add(row_c)
        self.append(group_c)
