"""Bisection Scope Configuration View in GTK 4 / libadwaita."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.core.troubleshooting.bisector import BisectorStepInfo
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import safe_markup_escape

logger = logging.getLogger(__name__)


class ScopeConfigStepView(Gtk.Box):
    """
    Renders the Bisection Scope Configuration view before Stage 2:
    - Summary of mod roles: Always Include, Excluded, Suspect Candidates
    - Dependency conflict warning banners
    - 1-click action to refine scope in the library view
    - Primary action to begin Stage 2 bisection
    """

    def __init__(
        self,
        step_info: BisectorStepInfo,
        on_refine_scope: Callable[[], None],
        on_proceed_bisection: Callable[[bool], None],
        initial_conflict_check: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=20, **kwargs)
        self.step_info = step_info
        self.on_refine_scope = on_refine_scope
        self.on_proceed_bisection = on_proceed_bisection
        self.initial_conflict_check = initial_conflict_check

        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.START)
        self.set_margin_top(8)
        self.set_margin_bottom(16)

        self._build_header()
        self._build_dependency_warnings()
        self._build_roles_summary()
        self._build_options()
        self._build_actions()

    def _build_header(self) -> None:
        """Render header with title and description."""
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        title = Gtk.Label(label=translate("ui.troubleshooting.scope_config.title"))
        title.add_css_class("title-2")
        title.set_halign(Gtk.Align.START)
        title_box.append(title)

        subtitle = Gtk.Label()
        subtitle.set_wrap(True)
        subtitle.set_halign(Gtk.Align.START)
        subtitle.set_markup(
            safe_markup_escape(translate("ui.troubleshooting.scope_config.header_desc"))
        )
        title_box.append(subtitle)
        self.append(title_box)

    def _build_dependency_warnings(self) -> None:
        """Render dependency conflict warnings if any candidate requires an excluded mod."""
        conflicts = getattr(self.step_info, "dependency_conflicts", []) or []
        if not conflicts:
            return

        warning_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        warning_card.add_css_class("card")
        warning_card.set_margin_bottom(8)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        inner.set_margin_top(12)
        inner.set_margin_bottom(12)
        inner.set_margin_start(16)
        inner.set_margin_end(16)

        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        warn_icon = icons.create_symbolic_icon(icons.WARNING, css_classes=["warning"])
        header_box.append(warn_icon)

        warn_title = Gtk.Label(
            label=translate(
                "ui.troubleshooting.scope_config.conflicts_detected",
                count=len(conflicts),
            )
        )
        warn_title.add_css_class("heading")
        warn_title.set_halign(Gtk.Align.START)
        header_box.append(warn_title)
        inner.append(header_box)

        for conflict in conflicts[:5]:
            lbl = Gtk.Label()
            lbl.set_halign(Gtk.Align.START)
            lbl.set_wrap(True)
            lbl.set_markup(
                safe_markup_escape(
                    translate(
                        "ui.troubleshooting.scope_config.conflict_item",
                        conflict=conflict,
                    )
                )
            )
            inner.append(lbl)

        if len(conflicts) > 5:
            more_lbl = Gtk.Label(
                label=translate(
                    "ui.troubleshooting.scope_config.more_conflicts",
                    count=len(conflicts) - 5,
                )
            )
            more_lbl.add_css_class("dim-label")
            more_lbl.set_halign(Gtk.Align.START)
            inner.append(more_lbl)

        warning_card.append(inner)
        self.append(warning_card)

    def _build_roles_summary(self) -> None:
        """Render summary cards for the three mod roles."""
        grid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        grid.set_homogeneous(True)

        # 1. Suspect Candidates
        cand_count = self.step_info.candidate_pool_size
        cand_card = self._create_stat_card(
            title=translate("ui.troubleshooting.scope_config.suspect_candidates"),
            count_str=str(cand_count),
            desc=translate(
                "ui.troubleshooting.scope_config.bisected_rounds",
                rounds=self.step_info.total_steps,
            ),
            css_class="card",
        )
        grid.append(cand_card)

        # 2. Always Include
        pinned_count = len(self.step_info.deployed_mod_uids)
        pinned_card = self._create_stat_card(
            title=translate("ui.troubleshooting.scope_config.always_include"),
            count_str=str(pinned_count),
            desc=translate("ui.troubleshooting.scope_config.always_include_desc"),
            css_class="card",
        )
        grid.append(pinned_card)

        # 3. Excluded
        prereqs_count = len(getattr(self.step_info, "save_prereq_ids", []))
        group = Adw.PreferencesGroup()
        group.set_title(translate("ui.troubleshooting.scope_config.mod_roles_title"))
        group.set_description(
            translate_markup(
                "ui.troubleshooting.scope_config.save_prereqs_desc",
                count=prereqs_count,
            )
        )

        row_scope = Adw.ActionRow()
        row_scope.set_title(translate("ui.troubleshooting.scope_config.refine_scope_title"))
        row_scope.set_subtitle(translate("ui.troubleshooting.scope_config.refine_scope_subtitle"))

        btn_refine = Gtk.Button(
            label=translate("ui.troubleshooting.scope_config.refine_library_btn")
        )
        btn_refine.set_valign(Gtk.Align.CENTER)
        btn_refine.add_css_class("flat")
        btn_refine.connect("clicked", lambda _: self.on_refine_scope())
        row_scope.add_suffix(btn_refine)

        group.add(row_scope)

        self.append(grid)
        self.append(group)

    def _create_stat_card(
        self, title: str, count_str: str, desc: str, css_class: str = "card"
    ) -> Gtk.Box:
        """Create a compact card displaying candidate count and role description."""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class(css_class)
        card.set_margin_top(4)
        card.set_margin_bottom(4)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        inner.set_margin_top(12)
        inner.set_margin_bottom(12)
        inner.set_margin_start(16)
        inner.set_margin_end(16)

        lbl_title = Gtk.Label(label=title)
        lbl_title.add_css_class("heading")
        lbl_title.set_halign(Gtk.Align.START)
        inner.append(lbl_title)

        lbl_count = Gtk.Label(label=count_str)
        lbl_count.add_css_class("title-1")
        lbl_count.set_halign(Gtk.Align.START)
        inner.append(lbl_count)

        lbl_desc = Gtk.Label(label=desc)
        lbl_desc.add_css_class("dim-label")
        lbl_desc.add_css_class("caption")
        lbl_desc.set_halign(Gtk.Align.START)
        inner.append(lbl_desc)

        card.append(inner)
        return card

    def _build_options(self) -> None:
        """Render bisection configuration preferences."""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("card")
        card.set_margin_top(4)

        pref_group = Adw.PreferencesGroup()
        pref_group.set_title(translate("ui.troubleshooting.scope_config.bisection_strategy_title"))
        pref_group.set_description(
            translate("ui.troubleshooting.scope_config.bisection_strategy_desc")
        )

        self.switch_conflict_check = Adw.SwitchRow()
        self.switch_conflict_check.set_title(
            safe_markup_escape(translate("ui.troubleshooting.scope_config.conflict_check_title"))
        )
        self.switch_conflict_check.set_subtitle(
            safe_markup_escape(translate("ui.troubleshooting.scope_config.conflict_check_sub"))
        )
        self.switch_conflict_check.set_active(self.initial_conflict_check)
        pref_group.add(self.switch_conflict_check)

        card.append(pref_group)
        self.append(card)

    def _build_actions(self) -> None:
        """Construct bottom action bar."""
        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        actions_box.set_halign(Gtk.Align.END)
        actions_box.set_margin_top(12)

        btn_refine = Gtk.Button(label=translate("ui.troubleshooting.scope_config.refine_scope_btn"))
        btn_refine.add_css_class("flat")
        btn_refine.connect("clicked", lambda _: self.on_refine_scope())
        actions_box.append(btn_refine)

        btn_proceed = Gtk.Button(label=translate("ui.troubleshooting.scope_config.begin_bisection"))
        btn_proceed.add_css_class("suggested-action")
        btn_proceed.connect("clicked", self._handle_proceed)
        actions_box.append(btn_proceed)

        self.append(actions_box)

    def _handle_proceed(self, _button: Gtk.Button) -> None:
        """Pass conflict check configuration to bisection callback."""
        conflict_check = self.switch_conflict_check.get_active()
        self.on_proceed_bisection(conflict_check)
