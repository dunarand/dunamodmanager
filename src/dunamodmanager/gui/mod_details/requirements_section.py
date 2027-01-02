from __future__ import annotations

import logging
import weakref
from typing import TYPE_CHECKING, Any, Callable

from gi.repository import Adw, Gdk, GLib, Graphene, Gtk, Pango

from dunamodmanager.core.config import config
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.utils.strings import is_thunderstore_url
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.search_picker import SearchPickerDialog
from dunamodmanager.gui.constants import LOADING_INDICATOR_DELAY_MS
from dunamodmanager.gui.utils.async_helpers import DebounceTimer, run_in_background
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.markup import safe_markup_escape, sanitize_display_text
from dunamodmanager.gui.utils.text_overflow import configure_action_row_overflow

if TYPE_CHECKING:
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.gui.models import ModItem

logger = logging.getLogger(__name__)


def _make_requirement_badge(label: str, css_class: str, icon_name: str | None = None) -> Gtk.Box:
    badge = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
    badge.set_valign(Gtk.Align.CENTER)
    badge.add_css_class("requirement-badge")
    badge.add_css_class(css_class)
    if icon_name is not None:
        icon = icons.create_symbolic_icon(icon_name)
        icon.set_pixel_size(12)
        badge.append(icon)

    text = Gtk.Label(label=label, xalign=0.0)
    text.add_css_class("caption")
    badge.append(text)
    return badge


def _make_weak_owner(owner: Any) -> Callable[[], Any]:
    """Return a weak reference to owner when supported, avoiding C-to-Python cycles."""
    try:
        return weakref.ref(owner)
    except TypeError:
        return lambda: owner


class RequirementCardRow(Gtk.ListBoxRow):
    """Compact two-row requirement card for narrow sidebar widths (~280-300px)."""

    def __init__(self, title: str, subtitle: str = "") -> None:
        super().__init__()
        self.set_selectable(False)
        self.set_activatable(False)
        self._cleaned_up: bool = False
        self._signal_connections: list[tuple[Any, int]] = []
        clean_title = sanitize_display_text(title)
        clean_subtitle = sanitize_display_text(subtitle)
        self._title_text = clean_title
        self._subtitle_text = clean_subtitle

        card_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        card_box.set_margin_top(6)
        card_box.set_margin_bottom(6)
        card_box.set_margin_start(10)
        card_box.set_margin_end(8)
        card_box.set_hexpand(True)

        # Row 1: Title (left, ellipsized) + Action buttons (right)
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        header_box.set_hexpand(True)

        self.title_label = Gtk.Label(xalign=0.0)
        self.title_label.set_markup(f"<b>{safe_markup_escape(clean_title)}</b>")
        self.title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.title_label.set_hexpand(True)
        self.title_label.set_valign(Gtk.Align.CENTER)
        self.title_label.set_tooltip_text(clean_title)
        header_box.append(self.title_label)

        self.actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self.actions_box.set_halign(Gtk.Align.END)
        self.actions_box.set_valign(Gtk.Align.CENTER)
        header_box.append(self.actions_box)

        card_box.append(header_box)

        # Row 2: Subtitle (full width, ellipsized)
        self.subtitle_label = Gtk.Label(label=clean_subtitle, xalign=0.0)
        self.subtitle_label.add_css_class("caption")
        self.subtitle_label.add_css_class("dim-label")
        self.subtitle_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.subtitle_label.set_hexpand(True)
        self.subtitle_label.set_visible(bool(clean_subtitle))
        if clean_subtitle:
            self.subtitle_label.set_tooltip_text(clean_subtitle)
        card_box.append(self.subtitle_label)

        # Row 3: Status badges/pills (full width, wrapping FlowBox)
        self.pills_box = Gtk.FlowBox()
        self.pills_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self.pills_box.set_valign(Gtk.Align.CENTER)
        # GTK 4.14 reports a single child's width as the FlowBox's natural width.
        # Fill the row so wrapping uses the full available width.
        self.pills_box.set_halign(Gtk.Align.FILL)
        self.pills_box.set_max_children_per_line(10)
        self.pills_box.set_min_children_per_line(1)
        self.pills_box.set_homogeneous(False)
        self.pills_box.set_row_spacing(2)
        self.pills_box.set_column_spacing(6)
        card_box.append(self.pills_box)

        self.set_child(card_box)

        self.btn_enable: Gtk.Button | None = None
        self.btn_jump: Gtk.Button | None = None
        self.btn_install_ts: Gtk.Button | None = None
        self.btn_link: Gtk.Button | None = None
        self.btn_more: Gtk.Button | None = None
        self._destroy_handler_id: int = self.connect("destroy", self._on_destroy)
        if self.get_mapped():
            self._start_pending_updates()

    @property
    def is_cleaned_up(self) -> bool:
        return self._cleaned_up

    def _on_destroy(self, *_args: Any) -> None:
        if not self.__dict__ or self._cleaned_up:
            return
        self._cleaned_up = True
        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            if handler_id and hash(owner) != 0 and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._destroy_handler_id = 0
        self.btn_enable = None
        self.btn_jump = None
        self.btn_install_ts = None
        self.btn_link = None
        self.btn_more = None

    def connect_owned_signal(
        self, owner: Any, signal_name: str, callback: Callable[..., Any]
    ) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def cleanup(self) -> None:
        """Idempotently disconnect owned handlers on card teardown."""
        if self._cleaned_up:
            return
        self._cleaned_up = True

        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)

        if self._destroy_handler_id and self.handler_is_connected(self._destroy_handler_id):
            self.disconnect(self._destroy_handler_id)
        self._destroy_handler_id = 0

        self.btn_enable = None
        self.btn_jump = None
        self.btn_install_ts = None
        self.btn_link = None
        self.btn_more = None

    def get_title(self) -> str:
        return self._title_text

    def get_subtitle(self) -> str:
        return self._subtitle_text


class ModRequirementsSection(Gtk.Box):
    """Encapsulated requirements boxed list, actions toolbar, and dynamic status rows."""

    def __init__(
        self,
        manager: ModManager,
        get_current_item: Callable[[], ModItem | None],
        get_root_window: Callable[[], Gtk.Window | None],
        on_reqs_updated: Callable[[int], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.manager = manager
        self._get_current_item = get_current_item
        self._get_root_window = get_root_window
        self._on_reqs_updated = on_reqs_updated

        self._cleaned_up: bool = False
        self._signal_connections: list[tuple[Any, int]] = []
        self._quick_actions_popover: Gtk.Popover | None = None
        self._quick_actions_box: Gtk.Box | None = None
        self._quick_actions_signals: list[tuple[Any, int]] = []
        self._reqs_expanded: bool = True
        self._reqs_total: int = 0
        self._bind_generation: int = 0
        self._fetch_task: Any = None
        self._loading_delay = DebounceTimer(LOADING_INDICATOR_DELAY_MS)
        self._displayed_for: tuple[str, str] | None = None
        self._syncing_for: tuple[str, str] | None = None
        self._pending_timer_id = 0
        self._pending_base_subtitle = translate("ui.mod_details.status_not_fetched")
        self._connect_child_signal(self, "map", "_start_pending_updates")
        self._connect_child_signal(self, "unmap", "_stop_pending_updates")

        # Header Boxed List
        self._req_header_box = Gtk.ListBox()
        self._req_header_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._req_header_box.add_css_class("boxed-list")

        self._req_header = Adw.ActionRow(
            title=translate("ui.mod_details.requirements_header"),
            subtitle=translate("ui.mod_details.status_not_fetched"),
        )

        self._btn_add_req = Gtk.Button()
        self._btn_add_req.set_child(icons.create_symbolic_icon(icons.ADD_DEPENDENCY))
        self._btn_add_req.add_css_class("flat")
        self._btn_add_req.add_css_class("header-icon-btn")
        self._btn_add_req.set_valign(Gtk.Align.CENTER)
        self._btn_add_req.set_tooltip_text(translate("ui.mod_details.add_custom_requirement"))
        self._connect_child_signal(self._btn_add_req, "clicked", "_on_add_custom_req_clicked")
        self._req_header.add_suffix(self._btn_add_req)

        self._btn_sync = Gtk.Button()
        self._btn_sync.set_child(icons.create_symbolic_icon(icons.SYNC_REQUIREMENTS))
        self._btn_sync.add_css_class("flat")
        self._btn_sync.add_css_class("header-icon-btn")
        self._btn_sync.set_valign(Gtk.Align.CENTER)
        self._btn_sync.set_tooltip_text(translate("ui.mod_details.sync_requirements"))
        self._connect_child_signal(self._btn_sync, "clicked", "_on_sync_requirements_clicked")
        self._req_header.add_suffix(self._btn_sync)

        self._btn_toggle_reqs = Gtk.Button()
        self._btn_toggle_reqs.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
        self._btn_toggle_reqs.add_css_class("flat")
        self._btn_toggle_reqs.add_css_class("header-icon-btn")
        self._btn_toggle_reqs.set_valign(Gtk.Align.CENTER)
        self._btn_toggle_reqs.set_tooltip_text(translate("ui.mod_details.collapse_all"))
        self._connect_child_signal(self._btn_toggle_reqs, "clicked", "_on_toggle_reqs_clicked")
        self._req_header.add_suffix(self._btn_toggle_reqs)

        self._req_header_box.append(self._req_header)

        # Action buttons toolbar row inside requirements boxed list
        self._req_actions_row = Gtk.ListBoxRow()
        self._req_actions_row.set_selectable(False)
        req_act_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        req_act_box.set_homogeneous(True)
        req_act_box.set_margin_start(8)
        req_act_box.set_margin_end(8)
        req_act_box.set_margin_top(4)
        req_act_box.set_margin_bottom(4)

        self._btn_manage_deps = Gtk.Button()
        self._btn_manage_deps.set_child(icons.create_symbolic_icon(icons.DEPENDENCY_ANALYZER))
        self._btn_manage_deps.add_css_class("flat")
        self._btn_manage_deps.add_css_class("header-icon-btn")
        self._btn_manage_deps.set_hexpand(True)
        self._btn_manage_deps.set_tooltip_text(translate("ui.mod_details.manage_dependencies"))
        self._connect_child_signal(self._btn_manage_deps, "clicked", "_on_manage_deps_clicked")
        req_act_box.append(self._btn_manage_deps)

        self._btn_graph = Gtk.Button()
        self._btn_graph.set_child(icons.create_symbolic_icon(icons.DEPENDENCY_GRAPH))
        self._btn_graph.add_css_class("flat")
        self._btn_graph.add_css_class("header-icon-btn")
        self._btn_graph.set_hexpand(True)
        self._btn_graph.set_tooltip_text(translate("ui.mod_details.view_graph"))
        self._connect_child_signal(self._btn_graph, "clicked", "_on_graph_clicked")
        req_act_box.append(self._btn_graph)

        self._btn_show_dependents = Gtk.Button()
        self._btn_show_dependents.set_child(icons.create_symbolic_icon(icons.SHOW_DEPENDENTS))
        self._btn_show_dependents.add_css_class("flat")
        self._btn_show_dependents.add_css_class("header-icon-btn")
        self._btn_show_dependents.set_hexpand(True)
        self._btn_show_dependents.set_tooltip_text(translate("ui.mod_details.show_dependents"))
        self._connect_child_signal(
            self._btn_show_dependents, "clicked", "_on_show_dependents_clicked"
        )
        req_act_box.append(self._btn_show_dependents)

        self._btn_remove_reqs = Gtk.Button()
        self._btn_remove_reqs.set_child(icons.create_symbolic_icon(icons.DELETE))
        self._btn_remove_reqs.add_css_class("flat")
        self._btn_remove_reqs.add_css_class("header-icon-btn")
        self._btn_remove_reqs.set_hexpand(True)
        self._btn_remove_reqs.set_tooltip_text(translate("ui.mod_details.remove_requirements"))
        self._connect_child_signal(
            self._btn_remove_reqs, "clicked", "_on_remove_requirements_clicked"
        )
        req_act_box.append(self._btn_remove_reqs)

        self._req_actions_row.set_child(req_act_box)
        self._req_header_box.append(self._req_actions_row)
        self.append(self._req_header_box)

        # Dynamic requirements rows
        self._req_items_list = Gtk.ListBox()
        self._req_items_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._req_items_list.add_css_class("boxed-list")
        self.append(self._req_items_list)

        self._destroy_handler_id: int = self.connect("destroy", self._on_destroy)
        if self.get_mapped():
            self._start_pending_updates()

    @property
    def is_cleaned_up(self) -> bool:
        return self._cleaned_up

    def _start_pending_updates(self, *_args: Any) -> None:
        if not self._cleaned_up and not self._pending_timer_id:
            self._pending_timer_id = GLib.timeout_add_seconds(1, self._refresh_pending_status)

    def _stop_pending_updates(self, *_args: Any) -> None:
        if self._pending_timer_id:
            GLib.source_remove(self._pending_timer_id)
            self._pending_timer_id = 0

    def _refresh_pending_status(self) -> bool:
        if self._cleaned_up:
            self._pending_timer_id = 0
            return False
        if self._displayed_for is not None and self._displayed_for != self._syncing_for:
            game, uid = self._displayed_for
            queue = self.manager.nexus_fetch_queue
            pending = queue is not None and "requirements" in queue.portions(
                get_game_domain(game), uid
            )
            text = self._pending_base_subtitle
            if pending:
                pending_text = translate("ui.downloads.fetch_queue.requirements_pending")
                text = f"{pending_text} · {text}" if self._reqs_total else pending_text
            self._req_header.set_subtitle(text)
        return True

    def _cancel_fetch_task(self) -> None:
        task = getattr(self, "_fetch_task", None)
        if task is not None:
            self._fetch_task = None
            cancel = getattr(task, "cancel", None)
            if callable(cancel):
                cancel()

    def _on_destroy(self, *_args: Any) -> None:
        if not self.__dict__ or self._cleaned_up:
            return
        self._cleaned_up = True
        self._cancel_fetch_task()
        self._stop_pending_updates()
        self._bind_generation += 1
        self._loading_delay.cancel()
        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            if handler_id and hash(owner) != 0 and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._release_quick_actions_popover()
        self._destroy_handler_id = 0
        self._reqs_total = 0
        self._get_current_item = lambda: None
        self._get_root_window = lambda: None
        self._on_reqs_updated = None

    def _connect_child_signal(self, owner: Any, signal_name: str, method_name: str) -> int:
        section_ref = weakref.ref(self)

        def _dispatch(*args: Any) -> Any:
            live = section_ref()
            if live is None or live._cleaned_up:
                return None
            return getattr(live, method_name)(*args)

        handler_id = owner.connect(signal_name, _dispatch)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def _dismiss_quick_actions_popover(self) -> None:
        """Hide the retained quick-actions popover without destroying its native surface."""
        popover = self._quick_actions_popover
        if popover is not None:
            try:
                popover.popdown()
            except Exception as e:
                logger.debug("Failed dismissing requirement quick-actions popover: %s", e)

    def _clear_quick_actions_buttons(self) -> None:
        signals = self._quick_actions_signals
        self._quick_actions_signals = []
        for owner, handler_id in signals:
            if handler_id and hash(owner) != 0 and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        box = self._quick_actions_box
        if box is not None:
            child = box.get_first_child()
            while child is not None:
                next_child = child.get_next_sibling()
                box.remove(child)
                child = next_child

    def _release_quick_actions_popover(self) -> None:
        """Disconnect handlers and unparent the retained quick-actions popover on teardown."""
        self._clear_quick_actions_buttons()
        popover = self._quick_actions_popover
        self._quick_actions_popover = None
        self._quick_actions_box = None
        if popover is not None:
            try:
                popover.popdown()
                popover.set_child(None)
                if popover.get_parent() is not None:
                    popover.unparent()
            except Exception as e:
                logger.debug("Failed releasing requirement quick-actions popover: %s", e)

    def _open_quick_actions_popover(
        self,
        anchor_btn: Gtk.Widget,
        *,
        req_id: str,
        orig_name: str,
        is_aliased: bool,
        effective_id: str,
        is_custom: bool,
    ) -> Gtk.Popover | None:
        """Populate and present the section-owned quick-actions popover for a requirement card."""
        if self._cleaned_up:
            return None
        if self._quick_actions_popover is None or self._quick_actions_box is None:
            popover = Gtk.Popover()
            pop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            pop_box.set_margin_top(4)
            pop_box.set_margin_bottom(4)
            pop_box.set_margin_start(4)
            pop_box.set_margin_end(4)
            popover.set_child(pop_box)
            popover.set_parent(self)
            self._quick_actions_popover = popover
            self._quick_actions_box = pop_box
        else:
            popover = self._quick_actions_popover
            pop_box = self._quick_actions_box
            if popover.get_parent() is None:
                popover.set_parent(self)

        self._clear_quick_actions_buttons()
        section_ref = _make_weak_owner(self)
        popover_ref = weakref.ref(popover)

        def _make_pop_btn(
            label_text: str,
            callback: Callable[[Any], None],
            destructive: bool = False,
        ) -> Gtk.Button:
            b = Gtk.Button(label=label_text)
            b.add_css_class("flat")
            if destructive:
                b.add_css_class("destructive-action")
            lbl_child = b.get_child()
            if isinstance(lbl_child, Gtk.Label):
                lbl_child.set_xalign(0.0)

            def _clicked(_btn: Gtk.Button) -> None:
                owner = section_ref()
                if owner is None or owner._cleaned_up:
                    return
                pop = popover_ref()
                if pop is not None:
                    pop.popdown()
                callback(owner)

            handler_id = b.connect("clicked", _clicked)
            self._quick_actions_signals.append((b, handler_id))
            return b

        pop_box.append(
            _make_pop_btn(
                translate("ui.mod_details.quick_actions.rule_required"),
                lambda owner, rid=req_id: owner._set_req_rule(
                    rid, is_ignored=False, is_optional=False
                ),
            )
        )
        pop_box.append(
            _make_pop_btn(
                translate("ui.mod_details.quick_actions.rule_optional"),
                lambda owner, rid=req_id: owner._set_req_rule(
                    rid, is_ignored=False, is_optional=True
                ),
            )
        )
        pop_box.append(
            _make_pop_btn(
                translate("ui.mod_details.quick_actions.rule_ignored"),
                lambda owner, rid=req_id: owner._set_req_rule(
                    rid, is_ignored=True, is_optional=False
                ),
            )
        )
        pop_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        pop_box.append(
            _make_pop_btn(
                translate("ui.mod_details.quick_actions.fulfill_with"),
                lambda owner, rid=req_id, rname=orig_name: owner._on_fulfill_req_clicked(
                    rid, rname
                ),
            )
        )
        if is_aliased:
            pop_box.append(
                _make_pop_btn(
                    translate("ui.mod_details.quick_actions.clear_alias"),
                    lambda owner, rid=req_id, tid=effective_id: owner._on_clear_req_alias(rid, tid),
                )
            )
        pop_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        pop_box.append(
            _make_pop_btn(
                translate("ui.mod_details.quick_actions.remove_req"),
                lambda owner, rid=req_id, cust=is_custom: owner._on_delete_single_req(rid, cust),
                destructive=True,
            )
        )

        ok, point = anchor_btn.compute_point(self, Graphene.Point().init(0.0, 0.0))
        if ok:
            rect = Gdk.Rectangle()
            rect.x = int(point.x)
            rect.y = int(point.y)
            rect.width = max(1, anchor_btn.get_width())
            rect.height = max(1, anchor_btn.get_height())
            popover.set_pointing_to(rect)
        else:
            popover.set_pointing_to(None)

        if self.get_mapped():
            popover.popup()
        return popover

    def _clear_requirement_rows(self) -> None:
        self._dismiss_quick_actions_popover()
        child = self._req_items_list.get_first_child()
        while child is not None:
            next_c = child.get_next_sibling()
            if isinstance(child, RequirementCardRow):
                child.cleanup()
            self._req_items_list.remove(child)
            child = next_c

    def cleanup(self) -> None:
        """Idempotently disconnect owned handlers, clear rows/popovers, and cancel updates."""
        if self._cleaned_up:
            self._release_quick_actions_popover()
            return
        self._cleaned_up = True
        self._cancel_fetch_task()
        self._stop_pending_updates()
        self._bind_generation += 1
        if hasattr(self, "_loading_delay"):
            self._loading_delay.cancel()
        self._clear_requirement_rows()
        self._release_quick_actions_popover()

        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)

        if self._destroy_handler_id and self.handler_is_connected(self._destroy_handler_id):
            self.disconnect(self._destroy_handler_id)
        self._destroy_handler_id = 0

        self._reqs_total = 0
        self._get_current_item = lambda: None
        self._get_root_window = lambda: None
        self._on_reqs_updated = None

    @property
    def btn_sync(self) -> Gtk.Button:
        return self._btn_sync

    @property
    def req_actions_row(self) -> Gtk.ListBoxRow:
        return self._req_actions_row

    @property
    def btn_manage_deps(self) -> Gtk.Button:
        return self._btn_manage_deps

    @property
    def btn_graph(self) -> Gtk.Button:
        return self._btn_graph

    @property
    def btn_show_dependents(self) -> Gtk.Button:
        return self._btn_show_dependents

    @property
    def reqs_total(self) -> int:
        return self._reqs_total

    def reset_to_empty(self) -> None:
        """Reset state when no requirements exist or records are removed."""
        if self._cleaned_up:
            return
        self._cancel_fetch_task()
        self._bind_generation += 1
        self._loading_delay.cancel()
        self._displayed_for = None
        self._syncing_for = None
        self._reqs_total = 0
        self._pending_base_subtitle = translate("ui.mod_details.status_not_fetched")
        self._req_header.set_subtitle(self._pending_base_subtitle)
        self._btn_add_req.set_sensitive(False)
        self._btn_sync.set_visible(True)
        self._btn_sync.set_sensitive(True)
        self._btn_sync.set_tooltip_text(translate("ui.mod_details.sync_requirements"))
        self._btn_remove_reqs.set_visible(False)
        self._btn_remove_reqs.set_sensitive(False)
        self._btn_remove_reqs.set_tooltip_text(
            translate("ui.mod_details.no_requirements_stored_tooltip")
        )
        self._btn_toggle_reqs.set_sensitive(False)
        self._clear_requirement_rows()
        self._req_items_list.set_visible(False)
        if self._on_reqs_updated:
            self._on_reqs_updated(0)

    def bind_item(self, item: ModItem, g_name: str) -> None:
        """Evaluate and render requirements for the specified active mod item."""
        if self._cleaned_up:
            return
        self._cancel_fetch_task()
        self._bind_generation += 1
        gen = self._bind_generation
        self._syncing_for = None
        self._loading_delay.cancel()
        self._btn_add_req.set_sensitive(True)
        self._req_actions_row.set_sensitive(True)
        self._btn_manage_deps.set_sensitive(True)
        self._btn_graph.set_sensitive(True)
        self._btn_show_dependents.set_sensitive(True)

        if item.cached_requirements is not None:
            cached_reqs = item.cached_requirements
            has_synced = bool(cached_reqs[0] or cached_reqs[1]) or bool(
                item.has_requirements_synced
            )
            item.has_requirements_synced = has_synced
            self.populate_requirements(cached_reqs, item, g_name, has_synced)
            return

        m_id = str(item.mod_uid)
        keep_rows = self._displayed_for == (g_name, m_id)
        self._req_items_list.set_sensitive(False)
        if not keep_rows:
            self._displayed_for = None
            self._req_header.set_subtitle("")
            self._reqs_total = 0
            self._btn_sync.set_visible(False)
            self._btn_remove_reqs.set_visible(False)
            self._btn_toggle_reqs.set_sensitive(False)
            self._clear_requirement_rows()
            self._req_items_list.set_visible(False)
            if self._on_reqs_updated:
                self._on_reqs_updated(0)
            self._loading_delay.start(self._req_header.set_subtitle, translate("ui.common.loading"))

        def _is_current() -> bool:
            curr = self._get_current_item()
            return (
                not self._cleaned_up
                and self._bind_generation == gen
                and curr is not None
                and str(curr.mod_uid) == m_id
            )

        def _fetch_reqs() -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
            has_s = bool(self.manager.has_mod_requirements_synced(g_name, m_id))
            r = self.manager.get_dependency_status(g_name, m_id)
            d = self.manager.get_mod_dlc_requirements(g_name, m_id)
            return r, d, has_s

        def _on_loaded(
            res: tuple[list[dict[str, Any]], list[dict[str, Any]], bool],
        ) -> None:
            if not _is_current():
                return
            r, d, has_s = res
            item.cached_requirements = (r, d)
            item.has_requirements_synced = has_s
            self.populate_requirements((r, d), item, g_name, has_s)

        def _on_failed(_error: Exception) -> None:
            if _is_current():
                self._loading_delay.cancel()
                self._req_items_list.set_sensitive(True)
                if not keep_rows:
                    self._req_header.set_subtitle(translate("ui.common.error"))

        self._fetch_task = run_in_background(
            _fetch_reqs, on_success=_on_loaded, on_error=_on_failed
        )

    def _reload_current_item_requirements(self) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        item.invalidate_requirements_cache()
        g_name = config.get_active_game_id()
        self.bind_item(item, g_name)

    def update_requirements(
        self,
        reqs_data: tuple[list[dict[str, Any]], list[dict[str, Any]]],
        item: ModItem | None = None,
    ) -> None:
        """Dynamically update rendered requirements without full pane rebuild."""
        if self._cleaned_up:
            return
        active_item = item or self._get_current_item()
        if not active_item:
            return
        self._bind_generation += 1
        active_item.cached_requirements = reqs_data
        g_name = config.get_active_game_id()
        has_synced = bool(reqs_data[0] or reqs_data[1]) or bool(active_item.has_requirements_synced)
        active_item.has_requirements_synced = has_synced
        self.populate_requirements(reqs_data, active_item, g_name, has_synced)

    def _create_requirement_card(
        self,
        r: dict[str, Any],
        item: ModItem,
        g_name: str,
    ) -> RequirementCardRow:
        """Build a compact two-row card for a single requirement entry."""
        req_id = str(r.get("req_mod_uid") or "")
        disp_id = str(r.get("provider_mod_id") or req_id)
        is_aliased = bool(r.get("is_aliased"))
        is_custom = bool(r.get("is_custom"))
        orig_name = str(r.get("req_mod_name") or f"Mod #{disp_id}")
        effective_id = str(r.get("effective_req_uid") or r.get("replacement_mod_uid") or req_id)

        if is_aliased:
            disp_title = str(r.get("local_mod_title") or r.get("replacement_mod_name") or orig_name)
            base_notes = str(r.get("notes") or "")
            alias_info = translate(
                "ui.mod_details.satisfied_by_alias",
                orig_name=orig_name,
            )
            disp_subtitle = f"{alias_info} • {base_notes}" if base_notes else alias_info
        else:
            disp_title = orig_name
            disp_subtitle = str(r.get("notes") or "")

        card = RequirementCardRow(title=disp_title, subtitle=disp_subtitle)
        section_ref = _make_weak_owner(self)
        card_ref = weakref.ref(card)

        def _live_section() -> Any | None:
            live_card = card_ref()
            if live_card is None or live_card.is_cleaned_up:
                return None
            owner = section_ref()
            if owner is None or getattr(owner, "_cleaned_up", False):
                return None
            return owner

        st = str(r.get("status") or "missing")
        is_ignored = st == "ignored" or bool(r.get("is_ignored"))
        is_optional = (
            st == "missing_optional"
            or bool(r.get("is_optional"))
            or bool(r.get("is_optional_override"))
        )

        # Row 3: Status & Rule Badges (FlowBox)
        if is_ignored:
            rule_badge = _make_requirement_badge(
                translate("ui.mod_details.badges.ignored"), "badge-muted", icons.IGNORED_DEPENDENCY
            )
        elif is_optional:
            rule_badge = _make_requirement_badge(
                translate("ui.mod_details.badges.optional"),
                "badge-muted",
                icons.OPTIONAL_DEPENDENCY,
            )
        else:
            rule_badge = _make_requirement_badge(
                translate("ui.mod_details.badges.required"),
                "badge-required",
                icons.REQUIRED_DEPENDENCY,
            )
        card.pills_box.append(rule_badge)

        if not is_ignored:
            if st == "enabled":
                status_badge = _make_requirement_badge(
                    translate("ui.mod_details.badges.enabled"), "badge-success", icons.ENABLED
                )
            elif st in ("disabled", "staged", "installed_disabled"):
                status_badge = _make_requirement_badge(
                    translate("ui.mod_details.badges.disabled"), "badge-muted", icons.DISABLED
                )
            elif st == "downloaded":
                status_badge = _make_requirement_badge(
                    translate("ui.mod_details.badges.downloaded"), "badge-muted", icons.DOWNLOADED
                )
            elif st == "external":
                status_badge = _make_requirement_badge(
                    translate("ui.mod_details.badges.offsite"),
                    "badge-accent",
                    icons.OPEN_IN_BROWSER,
                )
            else:
                status_badge = _make_requirement_badge(
                    translate("ui.mod_details.badges.missing"),
                    "badge-warning",
                    icons.MISSING_DEPENDENCY,
                )
            card.pills_box.append(status_badge)

        if is_aliased:
            alias_badge = _make_requirement_badge(
                translate("ui.mod_details.badges.alias"), "badge-accent", icons.DEPENDENCY_ALIAS
            )
            card.pills_box.append(alias_badge)

        # Row 2 Right: Compact inline action buttons
        is_in_lib = st in (
            "enabled",
            "disabled",
            "staged",
            "installed_disabled",
            "downloaded",
        ) or bool(r.get("is_installed"))
        target_jump_id = effective_id if effective_id else None
        enable_target_id = str(r.get("group_id") or "") or target_jump_id

        # 1. [Enable] button if disabled or downloaded
        if st in ("disabled", "staged", "installed_disabled", "downloaded") and enable_target_id:
            btn_enable = icons.create_symbolic_button(
                icons.APPLY,
                css_classes=["header-icon-btn", "suggested-action"],
                tooltip_text=translate("ui.mod_details.enable_req_tooltip"),
            )
            btn_enable.set_valign(Gtk.Align.CENTER)

            def _on_enable(
                _btn: Gtk.Button, tid: str = enable_target_id, tname: str = disp_title
            ) -> None:
                owner = _live_section()
                if owner is not None:
                    owner._on_enable_req_mod(tid, tname)

            card.connect_owned_signal(btn_enable, "clicked", _on_enable)
            card.actions_box.append(btn_enable)
            card.btn_enable = btn_enable

        # 2. [Jump] button if in library
        if is_in_lib and target_jump_id:
            btn_jump = icons.create_symbolic_button(
                icons.JUMP_TO_MOD,
                css_classes=("header-icon-btn",),
                tooltip_text=translate("ui.mod_details.properties_window.jump_to_mod_tooltip"),
            )
            btn_jump.set_valign(Gtk.Align.CENTER)

            def _on_jump(_btn: Gtk.Button, target_id: str = target_jump_id) -> None:
                owner = _live_section()
                if owner is None:
                    return
                root_win = owner._get_root_window()
                if root_win and hasattr(root_win, "select_mod_by_id"):
                    root_win.select_mod_by_id(target_id)

            card.connect_owned_signal(btn_jump, "clicked", _on_jump)
            card.actions_box.append(btn_jump)
            card.btn_jump = btn_jump

        is_ts_req = bool(r.get("source") == "thunderstore" or is_thunderstore_url(r.get("url")))

        # 2b. [Install from Thunderstore] button if missing from library
        if not is_in_lib and is_ts_req:
            btn_install_ts = icons.create_symbolic_button(
                icons.DOWNLOAD,
                css_classes=["header-icon-btn", "suggested-action"],
                tooltip_text=translate("ui.mod_details.install_req_thunderstore_tooltip"),
            )
            btn_install_ts.set_valign(Gtk.Align.CENTER)

            def _on_install_ts(
                btn: Gtk.Button,
                target_r: dict[str, Any] = r,
                target_title: str = disp_title,
            ) -> None:
                owner = _live_section()
                if owner is None:
                    return
                btn.set_sensitive(False)
                btn_ref = weakref.ref(btn)
                ts_url_or_slug = target_r.get("url") or ""
                ts_ver = target_r.get("version") or None
                root_win = owner._get_root_window()
                manager = (
                    getattr(root_win, "manager", None)
                    or getattr(getattr(owner, "_controller", None), "manager", None)
                    or getattr(owner, "manager", None)
                )
                if not manager:
                    btn.set_sensitive(True)
                    return

                window_ref = _make_weak_owner(root_win)
                finished = False

                def _restore_button() -> None:
                    live_btn = btn_ref()
                    if live_btn is not None and _live_section() is not None:
                        live_btn.set_sensitive(True)

                def _finish(error: str | None = None) -> bool:
                    nonlocal finished
                    if finished:
                        return GLib.SOURCE_REMOVE
                    finished = True
                    _restore_button()
                    if error is None:
                        if live_owner := _live_section():
                            live_owner._reload_current_item_requirements()
                        return GLib.SOURCE_REMOVE

                    window = window_ref()
                    if (
                        hasattr(window, "show_toast")
                        and getattr(window, "_subscriptions_cleaned", False) is not True
                    ):
                        window.show_toast(
                            translate(
                                "ui.mod_details.install_req_thunderstore_failed",
                                name=target_title,
                                error=error,
                            )
                        )
                    return GLib.SOURCE_REMOVE

                def _dl_task() -> str:
                    return manager.download_thunderstore_package(
                        g_name,
                        str(ts_url_or_slug),
                        version=ts_ver,
                        custom_name=target_title,
                        on_complete=lambda _job: GLib.idle_add(_finish),
                        on_error=lambda error: GLib.idle_add(_finish, str(error)),
                    )

                def _on_queue_success(_result: str) -> None:
                    if _live_section() is None:
                        return
                    window = window_ref()
                    if getattr(window, "_subscriptions_cleaned", False) is True:
                        return
                    if window and hasattr(window, "show_toast"):
                        window.show_toast(
                            translate(
                                "ui.mod_details.installing_req_thunderstore",
                                name=target_title,
                            )
                        )
                    if config.focus_downloads_on_start and hasattr(window, "switch_to_downloads"):
                        window.switch_to_downloads()

                def _on_queue_error(error: Exception) -> None:
                    _finish(str(error))

                run_in_background(_dl_task, _on_queue_success, _on_queue_error)

            card.connect_owned_signal(btn_install_ts, "clicked", _on_install_ts)
            card.actions_box.append(btn_install_ts)
            card.btn_install_ts = btn_install_ts

        # 3. [External link] button
        link_url = r.get("url")
        if link_url:
            btn_link = Gtk.Button()
            btn_link.set_child(icons.create_symbolic_icon(icons.OPEN_IN_BROWSER))
            btn_link.add_css_class("flat")
            btn_link.add_css_class("header-icon-btn")
            btn_link.set_valign(Gtk.Align.CENTER)
            btn_link.set_tooltip_text(
                translate("ui.mod_details.description_window.open_on_thunderstore")
                if is_ts_req
                else translate("ui.mod_details.open_nexus_tooltip")
            )

            def _on_open_link(_btn: Gtk.Button, url: str = str(link_url)) -> None:
                live_card = card_ref()
                if live_card is None or live_card.is_cleaned_up:
                    return
                open_url(url)

            card.connect_owned_signal(btn_link, "clicked", _on_open_link)
            card.actions_box.append(btn_link)
            card.btn_link = btn_link

        # 4. [⋯] Quick-Actions Popover Button (opens section-owned retained popover)
        if req_id:
            tooltip = translate("ui.mod_details.quick_actions_tooltip")
            btn_more = icons.create_symbolic_button(
                icons.MORE_ACTIONS,
                css_classes=["header-icon-btn"],
                tooltip_text=tooltip,
            )
            btn_more.set_valign(Gtk.Align.CENTER)

            def _on_more_clicked(
                button: Gtk.Button,
                rid: str = req_id,
                rname: str = orig_name,
                aliased: bool = is_aliased,
                tid: str = effective_id,
                cust: bool = is_custom,
            ) -> None:
                owner = _live_section()
                if owner is not None:
                    owner._open_quick_actions_popover(
                        button,
                        req_id=rid,
                        orig_name=rname,
                        is_aliased=aliased,
                        effective_id=tid,
                        is_custom=cust,
                    )

            card.connect_owned_signal(btn_more, "clicked", _on_more_clicked)
            card.actions_box.append(btn_more)
            card.btn_more = btn_more

        return card

    def populate_requirements(
        self,
        reqs_data: tuple[list[dict[str, Any]], list[dict[str, Any]]],
        item: ModItem,
        g_name: str,
        has_synced: bool,
    ) -> None:
        """Populate the requirements UI list and status rows."""
        if self._cleaned_up:
            return
        self._loading_delay.cancel()
        self._displayed_for = (g_name, str(item.mod_uid))
        self._req_items_list.set_sensitive(True)
        reqs, dlc_reqs = reqs_data
        tot = len(reqs) + len(dlc_reqs)
        self._reqs_total = tot
        if self._on_reqs_updated:
            self._on_reqs_updated(tot)

        has_rec = has_synced or (tot > 0)
        is_offsite = (
            bool(getattr(item, "is_offsite", False))
            or bool(getattr(item, "is_github", False))
            or item.is_offsite
            or item.is_github
        )
        self._btn_sync.set_visible(not has_rec and not is_offsite)
        self._btn_sync.set_sensitive(not has_rec and not is_offsite)
        self._btn_sync.set_tooltip_text(
            translate("ui.mod_details.sync_requirements")
            if not has_rec
            else translate("ui.mod_details.requirements_recorded_tooltip")
        )
        self._btn_remove_reqs.set_visible(has_rec)
        self._btn_remove_reqs.set_sensitive(has_rec)
        self._btn_remove_reqs.set_tooltip_text(
            translate("ui.mod_details.remove_requirements")
            if has_rec
            else translate("ui.mod_details.no_requirements_stored_tooltip")
        )
        sub_text = (
            translate("ui.mod_details.reqs_summary", mods=len(reqs), dlcs=len(dlc_reqs))
            if tot > 0
            else (
                translate("ui.mod_details.status_no_reqs")
                if has_rec
                else (
                    translate("ui.mod_details.status_offsite", default="Offsite mod")
                    if is_offsite
                    else translate("ui.mod_details.status_not_fetched")
                )
            )
        )

        self._pending_base_subtitle = sub_text
        self._refresh_pending_status()
        self._btn_toggle_reqs.set_sensitive(tot > 0)
        self._req_items_list.set_visible(tot > 0 and self._reqs_expanded)

        # Clear existing items in-place, disposing row signal/popover ownership first
        self._clear_requirement_rows()

        for r in reqs:
            card = self._create_requirement_card(r, item, g_name)
            self._req_items_list.append(card)

        for d in dlc_reqs:
            dlc_title = translate(
                "ui.mod_details.properties_window.dlc_item_title",
                name=d.get("dlc_name"),
            )
            row = Adw.ActionRow()
            configure_action_row_overflow(
                row,
                title=dlc_title,
                subtitle=str(d.get("notes") or ""),
                title_lines=1,
                subtitle_lines=1,
            )
            row.add_suffix(
                _make_requirement_badge(
                    translate("ui.mod_details.badges.dlc"), "badge-accent", icons.DLC
                )
            )
            self._req_items_list.append(row)

    def _on_enable_req_mod(self, target_mod_uid: str, mod_name: str = "") -> None:
        if self._cleaned_up or not target_mod_uid:
            return
        root_win = self._get_root_window()
        if root_win and hasattr(root_win, "on_enable_mod"):
            param = GLib.Variant.new_string(str(target_mod_uid))
            root_win.on_enable_mod(None, param)
            self._reload_current_item_requirements()

    def _set_req_rule(self, req_id: str, is_ignored: bool, is_optional: bool) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        m_id = str(item.mod_uid)
        g_name = config.get_active_game_id()
        gen = self._bind_generation

        def _worker() -> None:
            self.manager.set_requirement_override(g_name, m_id, req_id, is_ignored, is_optional)

        def _on_saved(_res: Any) -> None:
            if self._cleaned_up or self._bind_generation != gen:
                return
            self._reload_current_item_requirements()

        run_in_background(_worker, on_success=_on_saved)

    def _on_fulfill_req_clicked(self, req_id: str, req_name: str) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        g_name = config.get_active_game_id()
        gen = self._bind_generation

        def _load_candidates() -> list[dict[str, Any]]:
            local_mods = self.manager.get_local_mods(g_name)
            seen: set[str] = set()
            candidates: list[dict[str, Any]] = []
            for m in local_mods:
                m_id = str(m.get("mod_uid") or "")
                if m_id and m_id != req_id and m_id not in seen:
                    seen.add(m_id)
                    candidates.append(m)
            return candidates

        def _present_picker(candidates: list[dict[str, Any]]) -> None:
            if self._cleaned_up or self._bind_generation != gen:
                return

            def _on_selected(selected: dict[str, Any]) -> None:
                if self._cleaned_up:
                    return
                target_id = str(selected.get("mod_uid") or "")
                disp_target_id = str(selected.get("provider_mod_id") or target_id)
                target_name = str(
                    selected.get("name") or selected.get("title") or f"Mod #{disp_target_id}"
                )
                if not target_id:
                    return

                def _save_alias() -> None:
                    self.manager.set_dependency_alias(
                        g_name,
                        source_mod_uid=req_id,
                        target_mod_uid=target_id,
                        target_mod_name=target_name,
                        is_global=True,
                        notes=req_name,
                    )

                def _on_alias_saved(_res: Any) -> None:
                    if not self._cleaned_up:
                        self._reload_current_item_requirements()

                run_in_background(_save_alias, on_success=_on_alias_saved)

            root_win = self._get_root_window()
            parent = root_win if isinstance(root_win, Gtk.Window) else None
            dlg = SearchPickerDialog(
                parent=parent,
                title=translate(
                    "ui.mod_details.properties_window.fulfill_dialog_title",
                    name=req_name,
                ),
                items=candidates,
                on_selected=_on_selected,
            )
            dlg.present(parent or self)

        run_in_background(_load_candidates, on_success=_present_picker)

    def _on_clear_req_alias(self, req_id: str, target_id: str) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        m_id = str(item.mod_uid)
        g_name = config.get_active_game_id()
        gen = self._bind_generation

        def _worker() -> None:
            self.manager.remove_dependency_alias(
                g_name,
                req_id,
                is_global=True,
                target_mod_uid=target_id or None,
            )
            self.manager.remove_dependency_alias(
                g_name,
                req_id,
                is_global=False,
                scoped_mod_uid=m_id,
                target_mod_uid=target_id or None,
            )

        def _on_cleared(_res: Any) -> None:
            if self._cleaned_up or self._bind_generation != gen:
                return
            self._reload_current_item_requirements()

        run_in_background(_worker, on_success=_on_cleared)

    def _on_delete_single_req(self, req_id: str, is_custom: bool) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        m_id = str(item.mod_uid)
        g_name = config.get_active_game_id()
        gen = self._bind_generation

        def _worker() -> None:
            if is_custom:
                self.manager.remove_custom_mod_requirement(g_name, m_id, req_id)
            else:
                self.manager.delete_mod_requirement(g_name, m_id, req_id)

        def _on_deleted(_res: Any) -> None:
            if self._cleaned_up or self._bind_generation != gen:
                return
            self._reload_current_item_requirements()

        run_in_background(_worker, on_success=_on_deleted)

    def _on_add_custom_req_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        m_id = str(item.mod_uid)
        g_name = config.get_active_game_id()
        gen = self._bind_generation

        def _load_candidates() -> list[dict[str, Any]]:
            local_mods = self.manager.get_local_mods(g_name)
            seen: set[str] = set()
            candidates: list[dict[str, Any]] = []
            for m in local_mods:
                cand_id = str(m.get("mod_uid") or "")
                if cand_id and cand_id != m_id and cand_id not in seen:
                    seen.add(cand_id)
                    candidates.append(m)
            return candidates

        def _present_picker(candidates: list[dict[str, Any]]) -> None:
            if self._cleaned_up or self._bind_generation != gen:
                return

            def _on_selected(selected: dict[str, Any]) -> None:
                if self._cleaned_up:
                    return
                req_id = str(selected.get("mod_uid") or "")
                disp_req_id = str(selected.get("provider_mod_id") or req_id)
                req_name = str(
                    selected.get("name") or selected.get("title") or f"Mod #{disp_req_id}"
                )
                if not req_id:
                    return

                def _save_custom() -> None:
                    self.manager.add_custom_mod_requirement(
                        g_name,
                        m_id,
                        req_id,
                        req_mod_name=req_name,
                    )

                def _on_custom_saved(_res: Any) -> None:
                    if not self._cleaned_up:
                        self._reload_current_item_requirements()

                run_in_background(_save_custom, on_success=_on_custom_saved)

            root_win = self._get_root_window()
            parent = root_win if isinstance(root_win, Gtk.Window) else None
            dlg = SearchPickerDialog(
                parent=parent,
                title=translate("ui.mod_details.add_custom_requirement"),
                items=candidates,
                on_selected=_on_selected,
            )
            dlg.present(parent or self)

        run_in_background(_load_candidates, on_success=_present_picker)

    def _on_toggle_reqs_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up:
            return
        if self._reqs_expanded:
            self._req_items_list.set_visible(False)
            self._reqs_expanded = False
            self._btn_toggle_reqs.set_child(icons.create_symbolic_icon(icons.CHEVRON_DOWN))
            self._btn_toggle_reqs.set_tooltip_text(translate("ui.mod_details.expand_requirements"))
        else:
            self._req_items_list.set_visible(self._reqs_total > 0)
            self._reqs_expanded = True
            self._btn_toggle_reqs.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
            self._btn_toggle_reqs.set_tooltip_text(
                translate("ui.mod_details.collapse_requirements")
            )

    def _on_manage_deps_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item:
            return

        root_win = self._get_root_window()
        transient = root_win if isinstance(root_win, Gtk.Window) else None
        from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow

        ModPropertiesWindow.open(
            item,
            transient_for=transient,
            default_tab="dependencies",
        )

    def _on_graph_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

        g_name = config.get_active_game_id()
        DependencyGraphWindow.open(g_name, self.manager, focus_mod_uid=item.mod_uid)

    def _on_sync_requirements_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid or item.is_offsite or item.is_github:
            return
        m_id = str(item.mod_uid)
        m_title = str(item.title or "")
        g_name = config.get_active_game_id()
        sync_key = (g_name, m_id)
        self._syncing_for = sync_key
        self._btn_sync.set_sensitive(False)
        self._req_header.set_subtitle(translate("ui.mod_details.status_fetching"))

        def _worker():
            self.manager.fetch_and_store_mod_requirements(g_name, m_id)
            has_s = bool(self.manager.has_mod_requirements_synced(g_name, m_id))
            r = self.manager.get_dependency_status(g_name, m_id)
            d = self.manager.get_mod_dlc_requirements(g_name, m_id)
            return r, d, has_s

        def _on_sync_done(res):
            if self._cleaned_up:
                return
            if self._syncing_for == sync_key:
                self._syncing_for = None
            r, d, has_s = res
            curr = self._get_current_item()
            if curr and str(curr.mod_uid) == m_id:
                curr.has_requirements_synced = has_s
                self.update_requirements((r, d), curr)
            root_win = self._get_root_window()
            if root_win and hasattr(root_win, "show_toast"):
                root_win.show_toast(
                    translate("ui.mod_details.toasts.fetched_requirements", title=m_title)
                )

        def _on_sync_error(err: Exception) -> None:
            logger.error("Failed to fetch requirements for mod %s: %s", m_id, err, exc_info=True)
            if self._cleaned_up:
                return
            if self._syncing_for == sync_key:
                self._syncing_for = None
            curr = self._get_current_item()
            if curr and str(curr.mod_uid) == m_id:
                self._btn_sync.set_sensitive(True)
                self._pending_base_subtitle = translate("ui.mod_details.status_not_fetched")
                self._req_header.set_subtitle(self._pending_base_subtitle)
                self._refresh_pending_status()
            root_win = self._get_root_window()
            if (
                root_win
                and hasattr(root_win, "show_toast")
                and getattr(root_win, "_subscriptions_cleaned", False) is not True
            ):
                root_win.show_toast(
                    translate(
                        "ui.mod_details.toasts.fetch_requirements_failed",
                        title=m_title,
                        error=str(err),
                    )
                )

        run_in_background(_worker, on_success=_on_sync_done, on_error=_on_sync_error)

    def _on_remove_requirements_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        m_id = str(item.mod_uid)
        m_title = str(item.title or "")
        g_name = config.get_active_game_id()
        gen = self._bind_generation
        self._btn_remove_reqs.set_sensitive(False)

        def _worker():
            self.manager.delete_mod_requirements(g_name, m_id)

        def _on_remove_done(_res):
            if self._cleaned_up:
                return
            self._btn_remove_reqs.set_sensitive(True)
            if config.get_active_game_id() != g_name:
                return
            curr = self._get_current_item()
            if self._bind_generation == gen and curr and str(curr.mod_uid) == m_id:
                curr.invalidate_requirements_cache()
                curr.has_requirements_synced = False
                self.reset_to_empty()
            root_win = self._get_root_window()
            if root_win and hasattr(root_win, "show_toast"):
                root_win.show_toast(
                    translate("ui.mod_details.toasts.removed_requirements", title=m_title)
                )

        def _on_remove_error(err: Exception) -> None:
            logger.error("Failed removing requirements for %s: %s", m_id, err, exc_info=True)
            if self._cleaned_up:
                return
            self._btn_remove_reqs.set_sensitive(True)
            root_win = self._get_root_window()
            if root_win and hasattr(root_win, "show_toast"):
                root_win.show_toast(str(err))

        run_in_background(_worker, on_success=_on_remove_done, on_error=_on_remove_error)

    def _on_show_dependents_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up:
            return
        item = self._get_current_item()
        if not item or not item.mod_uid:
            return
        root_win = self._get_root_window()
        if root_win and hasattr(root_win, "set_dependents_filter"):
            root_win.set_dependents_filter(item)
