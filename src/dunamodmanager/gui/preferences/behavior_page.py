"""Behavior preferences page builder and event handlers."""

import logging
import time
import weakref
from collections.abc import Callable
from datetime import datetime
from typing import Any

from gi.repository import Adw, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import (
    make_plain_action_row,
    make_plain_preferences_group,
    make_plain_toast,
)

from .dialogs.ignored_updates import IgnoredUpdatesDialog
from .dialogs.keyword_rule import KeywordRuleDialog
from .persistence_feedback import save_settings_with_feedback

logger = logging.getLogger(__name__)


def _make_weak_window_ref(win: Any) -> Callable[[], Any]:
    try:
        return weakref.ref(win)
    except TypeError:
        return lambda: win


def _save_fetch_preferences(win: Any, on_revert: Callable[[], None] | None = None) -> None:
    manager = win.manager
    win_ref = _make_weak_window_ref(win)

    def save() -> None:
        if config.save_settings() is False:
            raise OSError("Failed to save settings")
        manager.configure_nexus_fetch_queue()

    def failed(error: Exception) -> None:
        logger.warning("Failed configuring Nexus download fetch queue: %s", error)
        live_win = win_ref()
        if live_win is None or getattr(live_win, "_closed", False):
            return
        if on_revert is not None:
            on_revert()
        if hasattr(live_win, "add_toast"):
            live_win.add_toast(
                make_plain_toast(translate("ui.downloads.fetch_queue.action_failed"))
            )

    run_in_background(save, on_error=failed)


def _build_nexus_fetch_preferences(win: Any, page: Adw.PreferencesPage) -> None:
    group = make_plain_preferences_group(
        title=translate("ui.preferences.behavior.nexus_fetch.title"),
        description=translate("ui.preferences.behavior.nexus_fetch.description"),
    )
    page.add(group)
    enabled = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.nexus_fetch.enabled"),
        subtitle=translate("ui.preferences.behavior.nexus_fetch.enabled_subtitle"),
    )
    enabled.set_active(config.nexus_download_fetch_queue_enabled)

    window_row = make_plain_action_row(
        title=translate("ui.preferences.behavior.nexus_fetch.window"),
        subtitle=translate("ui.preferences.behavior.nexus_fetch.window_subtitle"),
    )
    window_spin = Gtk.SpinButton.new_with_range(1, 60, 1)
    window_spin.set_valign(Gtk.Align.CENTER)
    window_spin.set_value(config.nexus_download_fetch_window_seconds / 60)
    window_row.add_suffix(window_spin)

    paused = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.nexus_fetch.start_paused"),
        subtitle=translate("ui.preferences.behavior.nexus_fetch.start_paused_subtitle"),
    )
    paused.set_active(config.nexus_download_fetch_start_paused)

    for row in (enabled, window_row, paused):
        group.add(row)

    is_enabled = enabled.get_active()
    window_row.set_sensitive(is_enabled)
    window_spin.set_sensitive(is_enabled)
    paused.set_sensitive(is_enabled)

    reverting = False

    def _on_enabled_changed(_row: Any, _pspec: Any = None) -> None:
        nonlocal reverting
        if reverting:
            return
        prev_enabled = config.nexus_download_fetch_queue_enabled
        active = enabled.get_active()
        config.nexus_download_fetch_queue_enabled = active
        window_row.set_sensitive(active)
        window_spin.set_sensitive(active)
        paused.set_sensitive(active)

        def _revert() -> None:
            nonlocal reverting
            reverting = True
            try:
                config.nexus_download_fetch_queue_enabled = prev_enabled
                enabled.set_active(prev_enabled)
                window_row.set_sensitive(prev_enabled)
                window_spin.set_sensitive(prev_enabled)
                paused.set_sensitive(prev_enabled)
            finally:
                reverting = False

        _save_fetch_preferences(win, on_revert=_revert)

    def _on_window_changed(_spin: Gtk.SpinButton) -> None:
        nonlocal reverting
        if reverting:
            return
        prev_window = config.nexus_download_fetch_window_seconds
        config.nexus_download_fetch_window_seconds = int(window_spin.get_value()) * 60

        def _revert() -> None:
            nonlocal reverting
            reverting = True
            try:
                config.nexus_download_fetch_window_seconds = prev_window
                window_spin.set_value(prev_window / 60)
            finally:
                reverting = False

        _save_fetch_preferences(win, on_revert=_revert)

    def _on_paused_changed(_row: Any, _pspec: Any = None) -> None:
        nonlocal reverting
        if reverting:
            return
        prev_paused = config.nexus_download_fetch_start_paused
        config.nexus_download_fetch_start_paused = paused.get_active()

        def _revert() -> None:
            nonlocal reverting
            reverting = True
            try:
                config.nexus_download_fetch_start_paused = prev_paused
                paused.set_active(prev_paused)
            finally:
                reverting = False

        _save_fetch_preferences(win, on_revert=_revert)

    enabled.connect("notify::active", _on_enabled_changed)
    window_spin.connect("value-changed", _on_window_changed)
    paused.connect("notify::active", _on_paused_changed)


def build_behavior_page(win: Any) -> None:
    """Builds the Behavior preferences page lazily."""
    if getattr(win, "_behavior_built", False):
        return
    win._behavior_built = True
    win._keyword_child_rows = []
    behavior_page = win.behavior_page

    # General Behavior
    behavior_group = make_plain_preferences_group(
        title=translate("ui.preferences.behavior.general.title"),
        description=translate("ui.preferences.behavior.general.description"),
    )
    behavior_page.add(behavior_group)

    win.focus_downloads_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.general.focus_downloads_title"),
        subtitle=translate("ui.preferences.behavior.general.focus_downloads_subtitle"),
    )
    win.focus_downloads_switch.set_active(config.focus_downloads_on_start)
    win.focus_downloads_switch.connect("notify::active", win.on_focus_downloads_changed)
    behavior_group.add(win.focus_downloads_switch)

    win.dep_check_combo = Adw.ComboRow(
        title=translate("ui.preferences.behavior.general.dep_check_title"),
        subtitle=translate("ui.preferences.behavior.general.dep_check_subtitle"),
    )
    dep_model = Gtk.StringList.new(
        [
            translate("ui.preferences.behavior.general.dep_check_warn"),
            translate("ui.preferences.behavior.general.dep_check_strict"),
            translate("ui.preferences.behavior.general.dep_check_disabled"),
        ]
    )
    win.dep_check_combo.set_model(dep_model)
    val = config.dependency_check_on_deploy.lower()
    if val == "strict":
        win.dep_check_combo.set_selected(1)
    elif val == "off":
        win.dep_check_combo.set_selected(2)
    else:
        win.dep_check_combo.set_selected(0)

    def _on_dep_check_changed(combo: Adw.ComboRow, _pspec: Any) -> None:
        idx = combo.get_selected()
        if idx == 1:
            config.dependency_check_on_deploy = "strict"
        elif idx == 2:
            config.dependency_check_on_deploy = "off"
        else:
            config.dependency_check_on_deploy = "warn"
        save_settings_with_feedback(win)

    win.dep_check_combo.connect("notify::selected", _on_dep_check_changed)
    behavior_group.add(win.dep_check_combo)

    win.preserve_status_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.general.preserve_status_title"),
        subtitle=translate("ui.preferences.behavior.general.preserve_status_subtitle"),
    )
    win.preserve_status_switch.set_active(
        getattr(config, "preserve_status_on_version_change", True)
    )

    def _on_preserve_status_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.preserve_status_on_version_change = switch.get_active()
        save_settings_with_feedback(win)

    win.preserve_status_switch.connect("notify::active", _on_preserve_status_changed)
    behavior_group.add(win.preserve_status_switch)

    win.unstage_previous_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.general.unstage_previous_title"),
        subtitle=translate("ui.preferences.behavior.general.unstage_previous_subtitle"),
    )
    win.unstage_previous_switch.set_active(
        getattr(config, "unstage_previous_version_on_change", True)
    )

    def _on_unstage_previous_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.unstage_previous_version_on_change = switch.get_active()
        save_settings_with_feedback(win)

    win.unstage_previous_switch.connect("notify::active", _on_unstage_previous_changed)
    behavior_group.add(win.unstage_previous_switch)

    win.auto_switch_update_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.general.auto_switch_update_title"),
        subtitle=translate("ui.preferences.behavior.general.auto_switch_update_subtitle"),
    )
    win.auto_switch_update_switch.set_active(
        getattr(config, "auto_switch_version_on_update", False)
    )

    def _on_auto_switch_update_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.auto_switch_version_on_update = switch.get_active()
        save_settings_with_feedback(win)

    win.auto_switch_update_switch.connect("notify::active", _on_auto_switch_update_changed)
    behavior_group.add(win.auto_switch_update_switch)

    # Updates / Smart Update Check
    smart_group = make_plain_preferences_group(
        title=translate("ui.preferences.behavior.updates.title"),
        description=translate("ui.preferences.behavior.updates.description"),
    )
    behavior_page.add(smart_group)

    win.smart_update_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.updates.smart_update_title"),
        subtitle=translate("ui.preferences.behavior.updates.smart_update_subtitle"),
    )
    win.smart_update_switch.set_active(config.smart_update_enabled)
    win.smart_update_switch.connect("notify::active", win.on_smart_update_switch_changed)
    smart_group.add(win.smart_update_switch)

    win.smart_time_row = make_plain_action_row(
        title=translate("ui.preferences.behavior.updates.smart_time_title"),
        subtitle=translate("ui.preferences.behavior.updates.smart_time_subtitle"),
    )

    controls_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    controls_box.set_valign(Gtk.Align.CENTER)

    win.smart_spin = Gtk.SpinButton.new_with_range(1, 100, 1)
    win.smart_spin.set_valign(Gtk.Align.CENTER)
    win.smart_spin.set_value(float(config.smart_update_value))
    win.smart_spin.connect("value-changed", win.on_smart_update_value_changed)
    controls_box.append(win.smart_spin)

    win.units_list = ["days", "weeks", "months", "years"]
    translated_units = [
        translate("ui.preferences.behavior.updates.unit_" + u) for u in win.units_list
    ]
    win.smart_unit_drop = Gtk.DropDown.new_from_strings(translated_units)
    win.smart_unit_drop.set_valign(Gtk.Align.CENTER)
    current_unit = config.smart_update_unit.lower()
    if current_unit in win.units_list:
        win.smart_unit_drop.set_selected(win.units_list.index(current_unit))
    win.smart_unit_drop.connect("notify::selected", win.on_smart_update_unit_changed)
    controls_box.append(win.smart_unit_drop)

    win.smart_time_row.add_suffix(controls_box)
    win.smart_time_row.set_sensitive(config.smart_update_enabled)
    smart_group.add(win.smart_time_row)

    # Scheduled update checks
    win.smart_scheduled_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.updates.scheduled_switch_title"),
        subtitle=translate("ui.preferences.behavior.updates.scheduled_switch_subtitle"),
    )
    win.smart_scheduled_switch.set_active(config.smart_update_scheduled_enabled)
    win.smart_scheduled_switch.connect("notify::active", win.on_smart_scheduled_switch_changed)
    smart_group.add(win.smart_scheduled_switch)

    win.smart_interval_row = make_plain_action_row(
        title=translate("ui.preferences.behavior.updates.interval_title"),
        subtitle=translate("ui.preferences.behavior.updates.interval_subtitle"),
    )
    interval_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    interval_box.set_valign(Gtk.Align.CENTER)
    win.smart_interval_spin = Gtk.SpinButton.new_with_range(1, 168, 1)
    win.smart_interval_spin.set_valign(Gtk.Align.CENTER)
    win.smart_interval_spin.set_value(float(config.smart_update_schedule_interval_hours))
    win.smart_interval_spin.connect("value-changed", win.on_smart_interval_value_changed)
    interval_box.append(win.smart_interval_spin)
    hours_lbl = Gtk.Label(label=translate("ui.preferences.behavior.updates.interval_hours_label"))
    hours_lbl.add_css_class("dim-label")
    hours_lbl.set_valign(Gtk.Align.CENTER)
    interval_box.append(hours_lbl)
    win.smart_interval_row.add_suffix(interval_box)
    win.smart_interval_row.set_sensitive(config.smart_update_scheduled_enabled)
    win._update_scheduled_interval_subtitle()
    smart_group.add(win.smart_interval_row)

    # Skip older pinned versions
    win.smart_skip_older_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.updates.skip_older_title"),
        subtitle=translate("ui.preferences.behavior.updates.skip_older_subtitle"),
    )
    win.smart_skip_older_switch.set_active(config.smart_update_skip_older_versions)
    win.smart_skip_older_switch.connect("notify::active", win.on_smart_skip_older_switch_changed)
    smart_group.add(win.smart_skip_older_switch)

    # Skip unstaged / inactive mods
    win.smart_skip_unstaged_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.updates.skip_unstaged_title"),
        subtitle=translate("ui.preferences.behavior.updates.skip_unstaged_subtitle"),
    )
    win.smart_skip_unstaged_switch.set_active(config.smart_update_skip_unstaged)
    win.smart_skip_unstaged_switch.connect(
        "notify::active", win.on_smart_skip_unstaged_switch_changed
    )
    smart_group.add(win.smart_skip_unstaged_switch)

    # Filter updates after check
    win.auto_filter_updates_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.updates.filter_updates_title"),
        subtitle=translate("ui.preferences.behavior.updates.filter_updates_subtitle"),
    )
    win.auto_filter_updates_switch.set_active(
        getattr(config, "auto_filter_updates_on_check", False)
    )

    def _on_auto_filter_updates_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.auto_filter_updates_on_check = switch.get_active()
        save_settings_with_feedback(win)

    win.auto_filter_updates_switch.connect("notify::active", _on_auto_filter_updates_changed)
    smart_group.add(win.auto_filter_updates_switch)

    # Open Nexus updates in browser vs direct background download
    win.open_nexus_updates_in_browser_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.updates.open_nexus_browser_title"),
        subtitle=translate("ui.preferences.behavior.updates.open_nexus_browser_subtitle"),
    )
    win.open_nexus_updates_in_browser_switch.set_active(
        getattr(config, "open_nexus_updates_in_browser", True)
    )

    def _on_open_nexus_updates_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.open_nexus_updates_in_browser = switch.get_active()
        save_settings_with_feedback(win)

    win.open_nexus_updates_in_browser_switch.connect(
        "notify::active", _on_open_nexus_updates_changed
    )
    smart_group.add(win.open_nexus_updates_in_browser_switch)

    # Open GitHub updates in browser vs direct background download
    win.open_github_updates_in_browser_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.updates.open_github_browser_title"),
        subtitle=translate("ui.preferences.behavior.updates.open_github_browser_subtitle"),
    )
    win.open_github_updates_in_browser_switch.set_active(
        getattr(config, "open_github_updates_in_browser", True)
    )

    def _on_open_github_updates_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.open_github_updates_in_browser = switch.get_active()
        save_settings_with_feedback(win)

    win.open_github_updates_in_browser_switch.connect(
        "notify::active", _on_open_github_updates_changed
    )
    smart_group.add(win.open_github_updates_in_browser_switch)

    # Open Thunderstore updates in browser vs direct background download
    win.open_thunderstore_updates_in_browser_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.updates.open_thunderstore_browser_title"),
        subtitle=translate("ui.preferences.behavior.updates.open_thunderstore_browser_subtitle"),
    )
    win.open_thunderstore_updates_in_browser_switch.set_active(
        getattr(config, "open_thunderstore_updates_in_browser", False)
    )

    def _on_open_thunderstore_updates_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.open_thunderstore_updates_in_browser = switch.get_active()
        save_settings_with_feedback(win)

    win.open_thunderstore_updates_in_browser_switch.connect(
        "notify::active", _on_open_thunderstore_updates_changed
    )
    smart_group.add(win.open_thunderstore_updates_in_browser_switch)

    win.ignored_updates_row = make_plain_action_row(
        title=translate("ui.preferences.behavior.updates.ignored_updates_title"),
        subtitle=translate("ui.preferences.behavior.updates.ignored_updates_subtitle"),
    )
    win.ignored_updates_btn = icons.create_symbolic_button(
        icons.CHEVRON_RIGHT,
        tooltip_text=translate("ui.preferences.behavior.updates.manage_ignored_button"),
    )
    win.ignored_updates_btn.set_valign(Gtk.Align.CENTER)
    win.ignored_updates_btn.connect("clicked", win._on_manage_ignored_updates_clicked)
    win.ignored_updates_row.add_suffix(win.ignored_updates_btn)
    win.ignored_updates_row.set_activatable_widget(win.ignored_updates_btn)
    smart_group.add(win.ignored_updates_row)

    win.activity_history_limit_row = make_plain_action_row(
        title=translate("ui.preferences.behavior.updates.activity_history_limit_title"),
        subtitle=translate("ui.preferences.behavior.updates.activity_history_limit_subtitle"),
    )
    win.activity_history_limit_spin = Gtk.SpinButton.new_with_range(50, 5000, 50)
    win.activity_history_limit_spin.set_valign(Gtk.Align.CENTER)
    win.activity_history_limit_spin.set_value(
        float(getattr(config, "activity_feed_history_limit", 500))
    )

    def _on_activity_history_limit_changed(spin: Gtk.SpinButton) -> None:
        config.activity_feed_history_limit = int(spin.get_value())
        save_settings_with_feedback(win)

    win.activity_history_limit_spin.connect("value-changed", _on_activity_history_limit_changed)
    win.activity_history_limit_row.add_suffix(win.activity_history_limit_spin)
    smart_group.add(win.activity_history_limit_row)
    # Dependency Management
    dep_group = make_plain_preferences_group(
        title=translate("ui.preferences.behavior.dependencies.title"),
        description=translate("ui.preferences.behavior.dependencies.description"),
    )
    behavior_page.add(dep_group)

    win.auto_fetch_download_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.dependencies.auto_fetch_download_title"),
        subtitle=translate("ui.preferences.behavior.dependencies.auto_fetch_download_subtitle"),
    )
    win.auto_fetch_download_switch.set_active(
        getattr(config, "auto_fetch_requirements_on_download", True)
    )

    reverting_auto_fetch = False

    def _on_auto_fetch_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        nonlocal reverting_auto_fetch
        if reverting_auto_fetch:
            return
        prev_val = getattr(config, "auto_fetch_requirements_on_download", True)
        config.auto_fetch_requirements_on_download = switch.get_active()

        def _revert() -> None:
            nonlocal reverting_auto_fetch
            reverting_auto_fetch = True
            try:
                config.auto_fetch_requirements_on_download = prev_val
                switch.set_active(prev_val)
            finally:
                reverting_auto_fetch = False

        _save_fetch_preferences(win, on_revert=_revert)

    win.auto_fetch_download_switch.connect("notify::active", _on_auto_fetch_changed)
    dep_group.add(win.auto_fetch_download_switch)

    _build_nexus_fetch_preferences(win, behavior_page)

    win.refetch_update_switch = Adw.SwitchRow(
        title=translate("ui.preferences.behavior.dependencies.refetch_update_title"),
        subtitle=translate("ui.preferences.behavior.dependencies.refetch_update_subtitle"),
    )
    win.refetch_update_switch.set_active(getattr(config, "refetch_requirements_on_update", True))

    reverting_refetch = False

    def _on_refetch_update_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        nonlocal reverting_refetch
        if reverting_refetch:
            return
        prev_val = getattr(config, "refetch_requirements_on_update", True)
        config.refetch_requirements_on_update = switch.get_active()

        def _revert() -> None:
            nonlocal reverting_refetch
            reverting_refetch = True
            try:
                config.refetch_requirements_on_update = prev_val
                switch.set_active(prev_val)
            finally:
                reverting_refetch = False

        _save_fetch_preferences(win, on_revert=_revert)

    win.refetch_update_switch.connect("notify::active", _on_refetch_update_changed)
    dep_group.add(win.refetch_update_switch)

    win.fetch_missing_row = make_plain_action_row(
        title=translate("ui.preferences.behavior.dependencies.fetch_missing_title"),
        subtitle=translate("ui.preferences.behavior.dependencies.fetch_missing_subtitle"),
    )
    win.fetch_missing_btn = Gtk.Button(
        label=translate("ui.preferences.behavior.dependencies.fetch_missing_button")
    )
    win.fetch_missing_btn.set_valign(Gtk.Align.CENTER)
    win.fetch_missing_btn.connect("clicked", win.on_fetch_missing_requirements)
    win.fetch_missing_row.add_suffix(win.fetch_missing_btn)
    dep_group.add(win.fetch_missing_row)

    win.fetch_all_row = make_plain_action_row(
        title=translate("ui.preferences.behavior.dependencies.fetch_all_title"),
        subtitle=translate("ui.preferences.behavior.dependencies.fetch_all_subtitle"),
    )
    win.fetch_all_btn = Gtk.Button(
        label=translate("ui.preferences.behavior.dependencies.fetch_all_button")
    )
    win.fetch_all_btn.set_valign(Gtk.Align.CENTER)
    win.fetch_all_btn.connect("clicked", win.on_fetch_all_requirements)
    win.fetch_all_row.add_suffix(win.fetch_all_btn)
    dep_group.add(win.fetch_all_row)

    # Keyword rules expander row
    win.keywords_expander = Adw.ExpanderRow()
    win.keywords_expander.set_use_markup(False)
    win.keywords_expander.set_title(
        translate("ui.preferences.behavior.dependencies.keywords_expander_title")
    )
    win.keywords_expander.set_subtitle(
        translate_plural(
            "ui.preferences.behavior.dependencies.keywords_expander_subtitle",
            len(config.optional_dependency_keywords),
        )
    )
    dep_group.add(win.keywords_expander)
    win._keywords_populated = False

    def _on_keywords_expanded(exp: Adw.ExpanderRow, _pspec: Any) -> None:
        if exp.get_expanded() and not getattr(win, "_keywords_populated", False):
            win._rebuild_keyword_rows()

    win.keywords_expander.connect("notify::expanded", _on_keywords_expanded)


def on_focus_downloads_changed(win: Any, switch: Any, param: Any) -> None:
    config.focus_downloads_on_start = switch.get_active()
    save_settings_with_feedback(win)


def on_smart_update_switch_changed(win: Any, switch: Adw.SwitchRow, param: object) -> None:
    active = switch.get_active()
    config.smart_update_enabled = active
    save_settings_with_feedback(win)
    win.smart_time_row.set_sensitive(active)


def on_smart_update_value_changed(win: Any, spin: Gtk.SpinButton) -> None:
    config.smart_update_value = int(spin.get_value())
    save_settings_with_feedback(win)


def on_smart_update_unit_changed(win: Any, dropdown: Gtk.DropDown, param: object) -> None:
    idx = dropdown.get_selected()
    if 0 <= idx < len(win.units_list):
        config.smart_update_unit = win.units_list[idx]
        save_settings_with_feedback(win)


def update_scheduled_interval_subtitle(win: Any) -> None:
    """Update subtitle on check interval row displaying calculated next check time."""
    if not getattr(config, "smart_update_scheduled_enabled", False):
        win.smart_interval_row.set_subtitle(
            translate("ui.preferences.behavior.updates.interval_subtitle_disabled")
        )
        return

    interval_hours = getattr(config, "smart_update_schedule_interval_hours", 24)
    last_check = getattr(config, "last_update_check_timestamp", 0.0)
    now = time.time()

    if last_check <= 0:
        next_ts = now + (interval_hours * 3600)
    else:
        next_ts = last_check + (interval_hours * 3600)
        if next_ts <= now:
            win.smart_interval_row.set_subtitle(
                translate("ui.preferences.behavior.updates.interval_subtitle_due")
            )
            return

    dt = datetime.fromtimestamp(next_ts)
    formatted_dt = dt.strftime("%Y-%m-%d %H:%M")
    diff_secs = max(0, int(next_ts - now))
    hours = diff_secs // 3600
    mins = (diff_secs % 3600) // 60
    remaining_str = f"in {hours}h {mins}m" if hours > 0 else f"in {mins}m"

    win.smart_interval_row.set_subtitle(
        translate(
            "ui.preferences.behavior.updates.interval_subtitle_next_calc",
            time=formatted_dt,
            remaining=remaining_str,
        )
    )


def on_smart_scheduled_switch_changed(win: Any, switch: Adw.SwitchRow, param: object) -> None:
    active = switch.get_active()
    config.smart_update_scheduled_enabled = active
    save_settings_with_feedback(win)
    win.smart_interval_row.set_sensitive(active)
    win._update_scheduled_interval_subtitle()


def on_smart_interval_value_changed(win: Any, spin: Gtk.SpinButton) -> None:
    config.smart_update_schedule_interval_hours = int(spin.get_value())
    save_settings_with_feedback(win)
    win._update_scheduled_interval_subtitle()


def on_smart_skip_older_switch_changed(win: Any, switch: Adw.SwitchRow, param: object) -> None:
    config.smart_update_skip_older_versions = switch.get_active()
    save_settings_with_feedback(win)


def on_smart_skip_unstaged_switch_changed(win: Any, switch: Adw.SwitchRow, param: object) -> None:
    config.smart_update_skip_unstaged = switch.get_active()
    save_settings_with_feedback(win)


def on_fetch_missing_requirements(win: Any, btn: Gtk.Button) -> None:
    """Scan local mods and fetch requirements for mods without cached."""
    btn.set_sensitive(False)
    win.add_toast(Adw.Toast.new(translate("ui.preferences.behavior.dependencies.fetching_missing")))

    def _task():
        manager = win.manager
        game_name = config.get_active_game_id()
        return manager.fetch_missing_requirements(game_name)

    def _success(result: tuple[int, int, list[str]]):
        if win._closed:
            return
        btn.set_sensitive(True)
        success_count, failed_count, _failed = result
        if success_count == 0 and failed_count == 0:
            win.add_toast(
                Adw.Toast.new(translate("ui.preferences.behavior.dependencies.already_synced"))
            )
        else:
            win.add_toast(
                Adw.Toast.new(
                    translate(
                        "ui.preferences.behavior.dependencies.fetched_partial",
                        default=(
                            f"Fetched requirements for {success_count} mod(s) "
                            f"({failed_count} failed)."
                        ),
                        success=success_count,
                        failed=failed_count,
                    )
                )
            )

    def _error(err: Exception):
        if win._closed:
            return
        btn.set_sensitive(True)
        win.add_toast(
            make_plain_toast(
                translate(
                    "ui.preferences.behavior.dependencies.fetch_failed",
                    default=f"Failed to fetch requirements: {err}",
                    error=str(err),
                )
            )
        )

    run_in_background(_task, _success, _error)


def on_fetch_all_requirements(win: Any, btn: Gtk.Button) -> None:
    """Re-fetch and update all mod requirements for active game."""
    btn.set_sensitive(False)
    win.add_toast(Adw.Toast.new(translate("ui.preferences.behavior.dependencies.fetching_all")))

    def _task():
        manager = win.manager
        game_name = config.get_active_game_id()
        return manager.fetch_all_requirements(game_name)

    def _success(result: tuple[int, int, list[str]]):
        if win._closed:
            return
        btn.set_sensitive(True)
        success_count, failed_count, _failed = result
        win.add_toast(
            Adw.Toast.new(
                translate(
                    "ui.preferences.behavior.dependencies.sync_complete",
                    default=(
                        f"Requirements sync complete: {success_count} updated "
                        f"({failed_count} failed)."
                    ),
                    success=success_count,
                    failed=failed_count,
                )
            )
        )

    def _error(err: Exception):
        if win._closed:
            return
        btn.set_sensitive(True)
        win.add_toast(
            make_plain_toast(
                translate(
                    "ui.preferences.behavior.dependencies.fetch_failed",
                    default=f"Failed to fetch requirements: {err}",
                    error=str(err),
                )
            )
        )

    run_in_background(_task, _success, _error)


def rebuild_keyword_rows(win: Any) -> None:
    """Rebuilds dynamic keyword rows inside the expander."""
    win._keywords_populated = True
    for r in win._keyword_child_rows:
        win.keywords_expander.remove(r)
    win._keyword_child_rows.clear()

    # New keyword input row
    new_row = Adw.EntryRow(
        title=translate("ui.preferences.behavior.dependencies.add_keyword_title")
    )
    add_btn = icons.create_symbolic_button(
        icons.ADD,
        tooltip_text=translate("ui.preferences.behavior.dependencies.add_keyword_tooltip"),
    )
    add_btn.set_valign(Gtk.Align.CENTER)

    def _on_add_pattern(_btn: Gtk.Button) -> None:
        text = new_row.get_text().strip().lower()
        if text and text not in config.optional_dependency_keywords:
            config.optional_dependency_keywords.append(text)
            save_settings_with_feedback(win)
            logger.info("Added auto-optional keyword rule: '%s'", text)
            new_row.set_text("")
            win._update_keyword_subtitle()
            win._rebuild_keyword_rows()

    add_btn.connect("clicked", _on_add_pattern)
    new_row.connect("apply", lambda _: _on_add_pattern(add_btn))
    new_row.add_suffix(add_btn)
    win.keywords_expander.add_row(new_row)
    win._keyword_child_rows.append(new_row)

    for pat in config.optional_dependency_keywords:
        row = make_plain_action_row(title=pat)

        edit_btn = icons.create_symbolic_button(
            icons.EDIT,
            tooltip_text=translate(
                "ui.preferences.behavior.dependencies.edit_keyword_tooltip", pattern=pat
            ),
        )
        edit_btn.set_valign(Gtk.Align.CENTER)
        edit_btn.connect("clicked", lambda _btn, p=pat: win._on_edit_keyword_dialog(p))
        row.add_suffix(edit_btn)

        del_btn = icons.create_symbolic_button(
            icons.DELETE,
            css_classes=["destructive-action"],
            tooltip_text=translate(
                "ui.preferences.behavior.dependencies.remove_keyword_tooltip", pattern=pat
            ),
        )
        del_btn.set_valign(Gtk.Align.CENTER)

        def _on_del(_btn: Gtk.Button, p=pat):
            if p in config.optional_dependency_keywords:
                config.optional_dependency_keywords.remove(p)
                save_settings_with_feedback(win)
                logger.info("Removed auto-optional keyword rule: '%s'", p)
                win._update_keyword_subtitle()
                win._rebuild_keyword_rows()
                win._notify_graph_and_main_windows()

        del_btn.connect("clicked", _on_del)
        row.add_suffix(del_btn)
        win.keywords_expander.add_row(row)
        win._keyword_child_rows.append(row)

    # Reset defaults row
    reset_row = make_plain_action_row(
        title=translate("ui.preferences.behavior.dependencies.restore_defaults_title")
    )
    reset_btn = Gtk.Button(
        label=translate("ui.preferences.behavior.dependencies.reset_defaults_button")
    )
    reset_btn.set_valign(Gtk.Align.CENTER)

    def _execute_reset_defaults() -> None:
        config.optional_dependency_keywords = [
            "optional",
            "not required",
            "only required if",
            "recommended",
            "if using",
            "if you want",
            "not mandatory",
            "for vr",
        ]
        save_settings_with_feedback(win)
        logger.info("Reset auto-optional keyword rules to defaults")
        win._update_keyword_subtitle()
        win._rebuild_keyword_rows()
        win._notify_graph_and_main_windows()

    def _on_reset_defaults(_btn: Gtk.Button) -> None:
        dialog = Adw.AlertDialog.new(
            translate("ui.preferences.behavior.dependencies.reset_keywords_confirm_heading"),
            translate("ui.preferences.behavior.dependencies.reset_keywords_confirm_body"),
        )
        dialog.set_body_use_markup(False)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response(
            "reset",
            translate("ui.preferences.behavior.dependencies.reset_defaults_button"),
        )
        dialog.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Any, response: str) -> None:
            if response == "reset":
                _execute_reset_defaults()

        dialog.connect("response", _on_response)
        dialog.present(win)

    reset_btn.connect("clicked", _on_reset_defaults)
    reset_row.add_suffix(reset_btn)
    win.keywords_expander.add_row(reset_row)
    win._keyword_child_rows.append(reset_row)


def update_keyword_subtitle(win: Any) -> None:
    win.keywords_expander.set_subtitle(
        translate_plural(
            "ui.preferences.behavior.dependencies.keywords_expander_subtitle",
            len(config.optional_dependency_keywords),
        )
    )


def notify_graph_and_main_windows(win: Any) -> None:
    """Notify dependency graph and main window when settings change."""
    from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

    if DependencyGraphWindow._instance:
        DependencyGraphWindow._instance._refresh_graph()
    parent = win.get_transient_for()
    if parent and hasattr(parent, "load_mods_from_db"):
        parent.load_mods_from_db(immediate=True)
    elif parent and hasattr(parent, "_build_filter_panel_content"):
        parent._build_filter_panel_content()


def on_edit_keyword_dialog(win: Any, old_pat: str) -> None:
    """Open dialog to edit an existing keyword rule."""
    dlg = KeywordRuleDialog(
        parent=win,
        old_pat=old_pat,
        on_saved=lambda: (
            win._update_keyword_subtitle(),
            win._rebuild_keyword_rows(),
            win._notify_graph_and_main_windows(),
        ),
    )
    dlg.present()


def on_manage_ignored_updates_clicked(win: Any, _btn: Gtk.Button) -> None:
    game_name = config.get_active_game_id()
    manager = win.manager
    dlg = IgnoredUpdatesDialog(
        parent=win,
        manager=manager,
        game_name=game_name,
        on_changed=win._notify_graph_and_main_windows,
    )
    dlg.present()
