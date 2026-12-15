"""Pre-bisection orientation guide and scope configuration view."""

from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from dunamodmanager.core.i18n import (
    translate,
    translate_markup,
    translate_plural,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import safe_markup_escape


class PreBisectionView(Gtk.Box):
    """Orientation guide presenting bisection methodology, scoping, and start options."""

    def __init__(
        self,
        on_start_full: Callable[[bool], None],
        on_configure_scope: Callable[[], None],
        on_skip_to_bisection: Callable[[bool], None],
        candidate_count: int = 0,
        pinned_mods: list[tuple[str, str]] | None = None,
        excluded_mods: list[tuple[str, str]] | None = None,
        initial_conflict_check: bool = True,
        mode: str = "culprit",
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16, **kwargs)
        self.on_start_full = on_start_full
        self.on_configure_scope = on_configure_scope
        self.on_skip_to_bisection = on_skip_to_bisection
        self.candidate_count = candidate_count
        self.pinned_mods = pinned_mods or []
        self.excluded_mods = excluded_mods or []
        self.initial_conflict_check = initial_conflict_check
        self.mode = mode

        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.START)
        self.set_margin_top(8)
        self.set_margin_bottom(16)

        # Header Box
        header_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        header_box.set_halign(Gtk.Align.FILL)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        badge = Gtk.Label(label=f" {translate('ui.troubleshooting.pre_bisection.title')} ")
        badge.add_css_class("accent")
        badge.add_css_class("caption")
        top_row.append(badge)

        self.candidate_info = Gtk.Label()
        if candidate_count > 0:
            self.candidate_info.set_label(
                translate_plural(
                    "ui.troubleshooting.pre_bisection.candidate_count",
                    count=candidate_count,
                )
            )
            self.candidate_info.add_css_class("dim-label")
            top_row.append(self.candidate_info)
        header_box.append(top_row)

        title_label = Gtk.Label()
        if self.mode == "conflict":
            title_label.set_markup(translate_markup("ui.troubleshooting.conflict.heading"))
        else:
            title_label.set_markup(translate_markup("ui.troubleshooting.pre_bisection.heading"))
        title_label.set_halign(Gtk.Align.START)
        header_box.append(title_label)

        if self.mode == "conflict":
            desc_text = translate("ui.troubleshooting.conflict.description")
        else:
            desc_text = translate("ui.troubleshooting.pre_bisection.description")
        desc_label = Gtk.Label(label=desc_text)
        desc_label.add_css_class("dim-label")
        desc_label.set_halign(Gtk.Align.START)
        desc_label.set_hexpand(True)
        desc_label.set_wrap(True)
        desc_label.set_wrap_mode(Pango.WrapMode.WORD)
        header_box.append(desc_label)
        self.append(header_box)

        # Methodology & Scope Explanation Card
        guide_group = Adw.PreferencesGroup()
        guide_group.set_title(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.guidelines_title"))
        )

        scope_notice_row = Adw.ActionRow()
        scope_notice_row.set_title(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.scope_notice_title"))
        )
        scope_notice_row.set_subtitle(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.scope_notice_sub"))
        )
        scope_notice_row.set_subtitle_lines(0)
        scope_icon = icons.create_symbolic_icon(icons.CHECKED)
        scope_icon.add_css_class("accent")
        scope_notice_row.add_prefix(scope_icon)
        guide_group.add(scope_notice_row)

        # Warning / Info banner row
        warn_row = Adw.ActionRow()
        warn_row.set_title(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.pinning_rules_title"))
        )
        warn_row.set_subtitle(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.pinning_rules_sub"))
        )
        warn_row.set_subtitle_lines(0)
        warn_icon = icons.create_symbolic_icon(icons.WARNING)
        warn_icon.add_css_class("warning")
        warn_row.add_prefix(warn_icon)
        guide_group.add(warn_row)

        # How it works row
        how_row = Adw.ActionRow()
        how_row.set_title(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.how_works_title"))
        )
        how_row.set_subtitle(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.how_works_sub"))
        )
        how_row.set_subtitle_lines(0)
        how_icon = icons.create_symbolic_icon(icons.SEARCH)
        how_icon.add_css_class("accent")
        how_row.add_prefix(how_icon)
        guide_group.add(how_row)

        # Ground Truth Protocol row (Testing Do's and Don'ts)
        dos_row = Adw.ActionRow()
        dos_row.set_title(
            safe_markup_escape(translate("ui.troubleshooting.conflict.dos_and_donts_title"))
        )
        dos_row.set_subtitle(
            safe_markup_escape(translate("ui.troubleshooting.conflict.dos_and_donts_sub"))
        )
        dos_row.set_subtitle_lines(0)
        dos_icon = icons.create_symbolic_icon(icons.INFORMATION)
        dos_icon.add_css_class("accent")
        dos_row.add_prefix(dos_icon)
        guide_group.add(dos_row)

        self.append(guide_group)

        # Execution Options Group
        actions_group = Adw.PreferencesGroup()
        actions_group.set_title(translate("ui.troubleshooting.pre_bisection.choose_proceed"))

        if self.mode == "conflict":
            row_conflict = Adw.ActionRow()
            row_conflict.set_title(
                safe_markup_escape(translate("ui.troubleshooting.conflict.start_conflict_btn"))
            )
            row_conflict.set_subtitle(
                safe_markup_escape(translate("ui.troubleshooting.conflict.start_conflict_sub"))
            )
            row_conflict.set_subtitle_lines(0)
            row_conflict.add_prefix(icons.create_symbolic_icon(icons.TROUBLESHOOTER))
            self.btn_start = Gtk.Button(
                label=translate("ui.troubleshooting.conflict.start_conflict_btn")
            )
            self.btn_start.add_css_class("suggested-action")
            self.btn_start.set_valign(Gtk.Align.CENTER)
            self.btn_start.connect("clicked", lambda *_: self._handle_start_full())
            row_conflict.add_suffix(self.btn_start)
            actions_group.add(row_conflict)
        else:
            # Conflict verification toggle on initial batch
            self.switch_conflict_check = Adw.SwitchRow()
            self.switch_conflict_check.set_title(
                safe_markup_escape(
                    translate("ui.troubleshooting.pre_bisection.conflict_check_title")
                )
            )
            self.switch_conflict_check.set_subtitle(
                safe_markup_escape(translate("ui.troubleshooting.pre_bisection.conflict_check_sub"))
            )
            self.switch_conflict_check.set_subtitle_lines(0)
            switch_icon = icons.create_symbolic_icon(icons.SEARCH)
            switch_icon.add_css_class("accent")
            self.switch_conflict_check.add_prefix(switch_icon)
            self.switch_conflict_check.set_active(self.initial_conflict_check)
            actions_group.add(self.switch_conflict_check)

            # Option 1: Start Full Diagnostic (Recommended)
            row_full = Adw.ActionRow()
            row_full.set_title(
                safe_markup_escape(translate("ui.troubleshooting.pre_bisection.start_full"))
            )
            row_full.set_subtitle(
                safe_markup_escape(translate("ui.troubleshooting.pre_bisection.start_full_sub"))
            )
            row_full.set_subtitle_lines(0)
            row_full.add_prefix(icons.create_symbolic_icon(icons.TROUBLESHOOTER))
            self.btn_start = Gtk.Button(
                label=translate("ui.troubleshooting.pre_bisection.start_full")
            )
            self.btn_start.add_css_class("suggested-action")
            self.btn_start.set_valign(Gtk.Align.CENTER)
            self.btn_start.connect("clicked", lambda *_: self._handle_start_full())
            row_full.add_suffix(self.btn_start)
            actions_group.add(row_full)

            row_skip = Adw.ActionRow()
            row_skip.set_title(
                safe_markup_escape(translate("ui.troubleshooting.pre_bisection.skip_baseline"))
            )
            row_skip.set_subtitle(
                safe_markup_escape(translate("ui.troubleshooting.pre_bisection.skip_baseline_sub"))
            )
            row_skip.set_subtitle_lines(0)
            row_skip.add_prefix(icons.create_symbolic_icon(icons.SKIP_BASELINE))
            self.btn_skip = Gtk.Button(
                label=translate("ui.troubleshooting.pre_bisection.skip_baseline")
            )
            self.btn_skip.add_css_class("flat")
            self.btn_skip.set_valign(Gtk.Align.CENTER)
            self.btn_skip.connect("clicked", lambda *_: self._handle_skip())
            row_skip.add_suffix(self.btn_skip)
            actions_group.add(row_skip)

        row_scope = Adw.ActionRow()
        row_scope.set_title(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.configure_scope"))
        )
        row_scope.set_subtitle(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.configure_scope_sub"))
        )
        row_scope.set_subtitle_lines(0)
        row_scope.add_prefix(icons.create_symbolic_icon(icons.TARGET))
        self.btn_scope = Gtk.Button(
            label=translate("ui.troubleshooting.pre_bisection.configure_scope")
        )
        self.btn_scope.add_css_class("flat")
        self.btn_scope.set_valign(Gtk.Align.CENTER)
        self.btn_scope.connect("clicked", lambda *_: self._handle_configure_scope())
        row_scope.add_suffix(self.btn_scope)
        actions_group.add(row_scope)

        pinned_count = len(self.pinned_mods)
        excluded_count = len(self.excluded_mods)
        self.scope_expander = Adw.ExpanderRow()
        self.scope_expander.set_title(
            safe_markup_escape(
                translate(
                    "ui.troubleshooting.pre_bisection.pinned_excluded_title",
                    pinned=pinned_count,
                    excluded=excluded_count,
                )
            )
        )
        self.scope_expander.set_subtitle(
            safe_markup_escape(translate("ui.troubleshooting.pre_bisection.pinned_excluded_sub"))
        )
        self.scope_expander.add_prefix(icons.create_symbolic_icon(icons.LIST_CHECKS))

        if not self.pinned_mods and not self.excluded_mods:
            empty_row = Adw.ActionRow()
            empty_row.set_title(
                safe_markup_escape(translate("ui.troubleshooting.pre_bisection.no_pinned_excluded"))
            )
            empty_row.set_subtitle(
                safe_markup_escape(
                    translate("ui.troubleshooting.pre_bisection.no_pinned_excluded_sub")
                )
            )
            empty_row.add_prefix(icons.create_symbolic_icon(icons.INFORMATION))
            self.scope_expander.add_row(empty_row)
        else:
            for mid, title in self.pinned_mods:
                p_row = Adw.ActionRow()
                p_row.set_title(safe_markup_escape(title))
                p_row.set_subtitle(
                    safe_markup_escape(
                        translate(
                            "ui.troubleshooting.pre_bisection.pinned_item_sub",
                            mod_id=mid,
                        )
                    )
                )
                p_icon = icons.create_symbolic_icon(icons.PIN)
                p_icon.add_css_class("accent")
                p_row.add_prefix(p_icon)
                self.scope_expander.add_row(p_row)

            for mid, title in self.excluded_mods:
                e_row = Adw.ActionRow()
                e_row.set_title(safe_markup_escape(title))
                e_row.set_subtitle(
                    safe_markup_escape(
                        translate(
                            "ui.troubleshooting.pre_bisection.excluded_item_sub",
                            mod_id=mid,
                        )
                    )
                )
                e_icon = icons.create_symbolic_icon(icons.HIDE)
                e_icon.add_css_class("error")
                e_row.add_prefix(e_icon)
                self.scope_expander.add_row(e_row)

        actions_group.add(self.scope_expander)
        self.append(actions_group)

    def _handle_start_full(self) -> None:
        """Handle starting full diagnostic."""
        conflict_check = (
            self.switch_conflict_check.get_active()
            if hasattr(self, "switch_conflict_check")
            else True
        )
        if self.on_start_full:
            self.on_start_full(conflict_check)

    def _handle_configure_scope(self) -> None:
        """Handle opening scoping banner."""
        if self.on_configure_scope:
            self.on_configure_scope()

    def _handle_skip(self) -> None:
        """Handle skipping straight to bisection."""
        conflict_check = (
            self.switch_conflict_check.get_active()
            if hasattr(self, "switch_conflict_check")
            else True
        )
        if self.on_skip_to_bisection:
            self.on_skip_to_bisection(conflict_check)
