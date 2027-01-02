import logging
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gtk, Pango

from dunamodmanager.core.config import config
from dunamodmanager.core.events import DependenciesUpdated, event_bus
from dunamodmanager.core.i18n import safe_markup_escape, translate, translate_plural
from dunamodmanager.core.i18n.markup import sanitize_display_text
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModStatus, ModTier
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.troubleshooting.constants import (
    TAG_ALWAYS_INCLUDE,
    TAG_NEVER_INCLUDE,
    TAG_SAVE_PREREQ,
)
from dunamodmanager.core.utils.formatting import format_bytes, format_version
from dunamodmanager.core.utils.fs import get_directory_size
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.cache.texture_cache import texture_cache
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.components.rich_text_viewer import (
    RichTextView,
    extract_description_summary,
)
from dunamodmanager.gui.components.rounded_image import (
    RoundedAspectFrame,
    RoundedPicture,
)
from dunamodmanager.gui.constants import CARD_CORNER_RADIUS, LOADING_INDICATOR_DELAY_MS
from dunamodmanager.gui.mod_details.configuration_section import (
    ModConfigurationSection,
)
from dunamodmanager.gui.mod_details.file_structure import FileStructureWidget
from dunamodmanager.gui.mod_details.pending_metadata import PendingMetadataLabel
from dunamodmanager.gui.mod_details.requirements_section import (
    ModRequirementsSection,
)
from dunamodmanager.gui.mod_details.staging_watcher import StagingWatcher
from dunamodmanager.gui.mod_details.utils import (
    format_iso_time,
    get_archive_contents,
    get_effective_scale_factor,
    get_staged_entries_and_size,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import DebounceTimer, run_in_background
from dunamodmanager.gui.utils.desktop import (
    open_path,
    open_url,
    reveal_in_file_manager,
)
from dunamodmanager.gui.utils.gtk_types import OrientationValue
from dunamodmanager.gui.utils.markup import make_plain_action_row
from dunamodmanager.gui.utils.mod_display import mod_source_label
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_label_overflow

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

_TS_TAG_IDS: frozenset[str] = frozenset(
    {
        TAG_ALWAYS_INCLUDE,
        TAG_NEVER_INCLUDE,
        TAG_SAVE_PREREQ,
    }
)
_TS_TAG_NAMES: frozenset[str] = frozenset(
    {
        "Always Include",
        "Exclude from Bisection",
        "Save Game Prerequisite",
    }
)


@dataclass(frozen=True)
class _FileDetails:
    staging_dir: Path | None
    archive_path: Path | None
    archive_size: int
    entries: list[str]
    staged_size: int


class ModDetailsPane(Gtk.Box):
    """
    Streamlined mod details pane with cover photo, horizontal metadata rows,
    compact 2-column sizes and actions, and a maximized file structure viewer.
    """

    def do_measure(
        self, orientation: OrientationValue, for_size: int = -1
    ) -> tuple[int, int, int, int]:
        min_s, nat_s, min_b, nat_b = Gtk.Box.do_measure(self, orientation, for_size)
        if not self.is_popup and orientation == Gtk.Orientation.HORIZONTAL:
            min_width = max(min_s, 280)
            nat_width = max(nat_s, 360, min_width)
            return (min_width, nat_width, min_b, nat_b)
        return (min_s, nat_s, min_b, nat_b)

    def __init__(
        self,
        manager: ModManager | None = None,
        on_collapse: Callable[[], None] | None = None,
        is_popup: bool = False,
        window: Any = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.manager = manager or ModManager()
        self.is_popup = is_popup
        self.on_collapse = on_collapse
        self._window = window
        self._cleaned_up: bool = False
        self._signal_connections: list[tuple[Any, int]] = []
        self._force_scoping_mode: bool | None = None
        self._file_generation = 0
        self._rendered_tree: tuple[ModItem, bool, list[str]] | None = None
        self._pending_file_tree: tuple[ModItem, list[str], bool] | None = None
        self._materialized_tree: tuple[Any, ...] | None = None
        self._tree_recipe_item: ModItem | None = None
        self._tree_saved_exclusions: set[str] = set()
        self._tree_pending_exclusions: set[str] = set()
        self._tree_excluded_entries: list[str] = []
        self._tree_selectable: bool = False
        self._applying_file_changes: bool = False
        self.current_item: ModItem | None = None
        self.current_cover_path: Path | None = None
        self._rebuild_generation: int = 0
        self._tier_generation = 0
        self._tier_metadata: tuple[str, str, str] | None = None
        self._tier_displayed_for: tuple[str, str] | None = None
        self._tier_loading_delay = DebounceTimer(LOADING_INDICATOR_DELAY_MS)
        self._cover_task: Any = None
        self._file_task: Any = None
        self._tier_task: Any = None
        self._tags_task: Any = None
        self._batch_task: Any = None
        self._staging_scan_task: Any = None
        self._tags_flow: CompactWrapBox | None = None
        self._tag_chip_pool: list[Any] = []
        self._rendered_tags_sig: tuple[tuple[str, str, str], ...] | None = None
        self._last_desc_text: str | None = None
        self._tier_cache: dict[tuple[str, str, str, str, str], str] = {}
        self._pending_item: ModItem | None = None
        self._pending_count: int = 0
        self._pending_selected_mods: list[ModItem] | None = None
        self._multi_select_stats: tuple[int, int, int, int, int, int, int] | None = None
        self._style_manager = Adw.StyleManager.get_default()
        self._dark_handler_id: int = 0
        self._hc_handler_id: int = 0
        if self._style_manager is not None:
            self._dark_handler_id = self._style_manager.connect(
                "notify::dark", self._on_style_changed
            )
            self._hc_handler_id = self._style_manager.connect(
                "notify::high-contrast", self._on_style_changed
            )

        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.set_spacing(0)
        self.set_vexpand(True)
        self.add_css_class("sidebar")

        if self.is_popup or self._window is None:
            pane_title = Gtk.Label(label=translate("ui.mod_details.tabs.info"))
            pane_title.add_css_class("heading")
            pane_title.set_margin_top(12)
            pane_title.set_margin_bottom(8)
            pane_title.set_margin_start(12)
            pane_title.set_margin_end(12)
            pane_title.set_halign(Gtk.Align.START)
            self.append(pane_title)

        # Content container
        self._content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._content_box.set_spacing(8)
        self._content_box.set_margin_top(8)
        self._content_box.set_margin_bottom(8)
        self._content_box.set_margin_start(12)
        self._content_box.set_margin_end(12)
        self._content_box.set_vexpand(True)
        self.append(self._content_box)

        # 1. Cover Photo Banner (16:9 Aspect Ratio Frame, 140px, ContentFit: CONTAIN)
        self.cover_frame = RoundedAspectFrame(
            xalign=0.5,
            yalign=0.5,
            ratio=16.0 / 9.0,
            obey_child=False,
            radius=CARD_CORNER_RADIUS,
        )
        self.cover_frame.set_size_request(-1, 140)
        self.cover_frame.set_valign(Gtk.Align.START)
        self.cover_frame.set_halign(Gtk.Align.FILL)
        self.cover_frame.set_hexpand(True)
        self.cover_frame.set_vexpand(False)
        self.cover_frame.set_visible(True)
        self.cover_frame.add_css_class("card")
        self.cover_frame.add_css_class("mod-cover-frame")

        # Placeholder
        self.cover_placeholder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.cover_placeholder.set_valign(Gtk.Align.FILL)
        self.cover_placeholder.set_halign(Gtk.Align.FILL)
        self.cover_placeholder.set_hexpand(True)
        self.cover_placeholder.set_vexpand(True)
        self.cover_placeholder.set_size_request(-1, 140)
        placeholder_icon = icons.create_symbolic_icon(icons.IMAGE)
        placeholder_icon.set_valign(Gtk.Align.CENTER)
        placeholder_icon.set_halign(Gtk.Align.CENTER)
        placeholder_icon.set_vexpand(True)
        placeholder_icon.set_hexpand(True)
        placeholder_icon.add_css_class("dim-label")
        placeholder_icon.add_css_class("title-1")
        self.cover_placeholder.append(placeholder_icon)

        # Picture
        self.cover_picture = RoundedPicture(radius=CARD_CORNER_RADIUS)
        self.cover_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.cover_picture.set_can_shrink(True)
        self.cover_picture.set_hexpand(True)
        self.cover_picture.set_vexpand(True)
        self.cover_picture.set_halign(Gtk.Align.FILL)
        self.cover_picture.set_valign(Gtk.Align.FILL)
        self.cover_picture.set_size_request(-1, 140)
        self.cover_picture.add_css_class("mod-cover-picture")
        self._cover = Artwork(self.cover_picture, self.cover_placeholder)
        self.cover_stack = self._cover.stack

        self.cover_frame.set_child(self.cover_stack)

        # Double click to open full image via xdg-open
        cover_gesture = Gtk.GestureClick.new()
        cover_gesture.set_button(1)
        self._connect_child_signal(cover_gesture, "pressed", "_on_cover_double_click")
        self.cover_frame.add_controller(cover_gesture)
        self.cover_frame.set_tooltip_text(translate("ui.mod_details.double_click_image_tooltip"))
        self._content_box.append(self.cover_frame)

        # 2. Title label (interactive Nexus URL link)
        self.title_label = Gtk.Label()
        self.title_label.add_css_class("title-2")
        self.title_label.set_wrap(True)
        self.title_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.title_label.set_halign(Gtk.Align.CENTER)
        self.title_label.set_justify(Gtk.Justification.CENTER)
        self.title_label.set_hexpand(True)
        if hasattr(self.title_label, "set_natural_wrap_mode"):
            self.title_label.set_natural_wrap_mode(Gtk.NaturalWrapMode.NONE)

        self._connect_child_signal(self.title_label, "activate-link", "_on_title_link_activated")
        self._content_box.append(self.title_label)

        # 3. Author & Version subtitle
        self.subtitle_label = Gtk.Label()
        self.subtitle_label.add_css_class("dim-label")
        self.subtitle_label.set_wrap(True)
        self.subtitle_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.subtitle_label.set_halign(Gtk.Align.CENTER)
        self.subtitle_label.set_justify(Gtk.Justification.CENTER)
        self.subtitle_label.set_hexpand(True)
        if hasattr(self.subtitle_label, "set_natural_wrap_mode"):
            self.subtitle_label.set_natural_wrap_mode(Gtk.NaturalWrapMode.NONE)
        self._content_box.append(self.subtitle_label)
        self.metadata_pending_label = PendingMetadataLabel(
            lambda: self.manager.nexus_fetch_queue, self
        )
        self._content_box.append(self.metadata_pending_label)

        # 4. View Switcher and Stack (Info | Reqs (N) | Files (M))
        self.view_stack = Adw.ViewStack()
        self.view_stack.set_vexpand(True)

        self.view_switcher = Adw.ViewSwitcher()
        self.view_switcher.set_stack(self.view_stack)
        self.view_switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        self.view_switcher.set_halign(Gtk.Align.FILL)
        self.view_switcher.set_hexpand(True)
        self._content_box.append(self.view_switcher)
        self._content_box.append(self.view_stack)

        # --- Page 1: Info (Details List, Tags, Description Excerpt) ---
        info_scroll = Gtk.ScrolledWindow()
        info_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.AUTOMATIC)
        info_scroll.set_propagate_natural_width(False)
        info_scroll.set_vexpand(True)
        self._info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        info_scroll.set_child(self._info_box)
        info_child = info_scroll.get_child()
        if isinstance(info_child, Gtk.Viewport):
            info_child.set_scroll_to_focus(False)

        self.page_info = self.view_stack.add_titled_with_icon(
            info_scroll,
            "info",
            translate("ui.mod_details.tabs.info"),
            icons.TEXT_DOCUMENT,
        )

        # 4a. Details list (Persistent Skeleton)
        self._details_list = Gtk.ListBox()
        self._details_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._details_list.add_css_class("boxed-list")
        self._info_box.append(self._details_list)

        def _create_static_detail_row(title: str) -> tuple[Adw.ActionRow, Gtk.Label]:
            row = Adw.ActionRow(title=title)
            row.set_title_lines(1)
            row.set_subtitle_lines(1)
            val_lbl = Gtk.Label()
            val_lbl.add_css_class("dim-label")
            val_lbl.set_halign(Gtk.Align.END)
            val_lbl.set_valign(Gtk.Align.CENTER)
            val_lbl.set_selectable(True)
            configure_label_overflow(val_lbl, kind=TextKind.TITLE, max_width_chars=28)
            row.add_suffix(val_lbl)
            return row, val_lbl

        source_row, self._lbl_source = _create_static_detail_row(translate("ui.mod_details.source"))
        self._details_list.append(source_row)

        tier_row, self._lbl_tier = _create_static_detail_row(translate("ui.mod_details.tier"))
        self._details_list.append(tier_row)

        self._row_categories, self._lbl_categories = _create_static_detail_row(
            translate("ui.mod_details.category")
        )
        self._details_list.append(self._row_categories)

        self._row_downloaded, self._lbl_downloaded = _create_static_detail_row(
            translate("ui.mod_details.downloaded")
        )
        self._details_list.append(self._row_downloaded)

        self._row_updated, self._lbl_updated = _create_static_detail_row(
            translate("ui.mod_details.updated")
        )
        self._details_list.append(self._row_updated)

        self._row_archived, self._lbl_archived = _create_static_detail_row(
            translate("ui.mod_details.archive_size")
        )
        self._lbl_archived.set_selectable(False)
        self._details_list.append(self._row_archived)

        self._row_staged, self._lbl_staged = _create_static_detail_row(
            translate("ui.mod_details.installed_size")
        )
        self._lbl_staged.set_selectable(False)
        self._details_list.append(self._row_staged)

        self._current_archive_path: Path | None = None
        self._current_staging_dir: Path | None = None
        pane_ref = weakref.ref(self)
        self._staging_watcher = StagingWatcher(
            on_settled=lambda st_dir, st_item: (
                p._on_staging_settled(st_dir, st_item)
                if (p := pane_ref()) is not None and not p._cleaned_up
                else None
            )
        )
        self._populate_file_tree_fn: Callable[[list[str]], None] | None = None
        self._unmap_handler_id: int = self.connect("unmap", self._on_unmap)

        self._connect_child_signal(self._row_archived, "activated", "_on_open_archived")
        self._connect_child_signal(self._row_staged, "activated", "_on_open_staged")

        # 4b. Tags expandable container (Persistent Skeleton)
        self._tags_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        tags_header_box = Gtk.ListBox()
        tags_header_box.set_selection_mode(Gtk.SelectionMode.NONE)
        tags_header_box.add_css_class("boxed-list")

        self._tags_header = Adw.ActionRow(
            title=translate("ui.mod_details.tags_header"),
            subtitle=translate("ui.mod_details.no_tags_assigned"),
        )
        self._btn_manage_tags = Gtk.Button()
        self._btn_manage_tags.set_child(icons.create_symbolic_icon(icons.TAG))
        self._btn_manage_tags.add_css_class("flat")
        self._btn_manage_tags.add_css_class("header-icon-btn")
        self._btn_manage_tags.set_valign(Gtk.Align.CENTER)
        self._btn_manage_tags.set_tooltip_text(translate("ui.mod_details.manage_tags"))
        self._connect_child_signal(self._btn_manage_tags, "clicked", "_on_manage_tags_clicked")
        self._tags_header.add_suffix(self._btn_manage_tags)

        self._btn_toggle_tags = Gtk.Button()
        self._btn_toggle_tags.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
        self._btn_toggle_tags.add_css_class("flat")
        self._btn_toggle_tags.add_css_class("header-icon-btn")
        self._btn_toggle_tags.set_valign(Gtk.Align.CENTER)
        self._btn_toggle_tags.set_tooltip_text(translate("ui.mod_details.collapse_tags"))
        self._connect_child_signal(self._btn_toggle_tags, "clicked", "_on_toggle_tags_clicked")
        self._tags_header.add_suffix(self._btn_toggle_tags)

        tags_header_box.append(self._tags_header)
        self._tags_box.append(tags_header_box)

        self._tags_cell_list = Gtk.ListBox()
        self._tags_cell_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._tags_cell_list.add_css_class("boxed-list")
        self._tags_cell_row = Adw.ActionRow()
        self._tags_cell_row.set_activatable(False)
        self._tags_cell_list.append(self._tags_cell_row)
        self._tags_box.append(self._tags_cell_list)
        self._tags_expanded = True
        self._tags_total = 0
        self._tags_cell_list.set_visible(False)
        self._info_box.append(self._tags_box)

        # 4c. Collapsible Description Expander with Summary & "Read Full" button
        self._desc_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        desc_header_box = Gtk.ListBox()
        desc_header_box.set_selection_mode(Gtk.SelectionMode.NONE)
        desc_header_box.add_css_class("boxed-list")

        self._desc_header = Adw.ActionRow(
            title=translate("ui.mod_details.description"),
        )
        self._btn_read_full = Gtk.Button(
            label=translate("ui.mod_details.read_full"),
        )
        self._btn_read_full.add_css_class("suggested-action")
        self._btn_read_full.set_valign(Gtk.Align.CENTER)
        self._btn_read_full.set_tooltip_text(translate("ui.mod_details.read_full_tooltip"))
        self._connect_child_signal(self._btn_read_full, "clicked", "_on_read_full_clicked")
        self._desc_header.add_suffix(self._btn_read_full)

        self._btn_toggle_desc = Gtk.Button()
        self._btn_toggle_desc.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
        self._btn_toggle_desc.add_css_class("flat")
        self._btn_toggle_desc.add_css_class("header-icon-btn")
        self._btn_toggle_desc.set_valign(Gtk.Align.CENTER)
        self._btn_toggle_desc.set_tooltip_text(translate("ui.mod_details.collapse_description"))
        self._connect_child_signal(self._btn_toggle_desc, "clicked", "_on_toggle_desc_clicked")
        self._desc_header.add_suffix(self._btn_toggle_desc)

        desc_header_box.append(self._desc_header)
        self._desc_box.append(desc_header_box)
        self._desc_expanded = True

        self._desc_text_list = Gtk.ListBox()
        self._desc_text_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._desc_text_list.add_css_class("boxed-list")
        self._desc_text_row = Adw.ActionRow()
        self._desc_text_row.set_activatable(False)
        self._desc_preview_view = RichTextView()
        self._desc_preview_view.set_hexpand(True)
        self._desc_preview_view.set_cursor_visible(False)
        self._desc_preview_view.set_editable(False)
        self._desc_preview_view.set_margin_top(8)
        self._desc_preview_view.set_margin_bottom(8)
        self._desc_preview_view.set_margin_start(12)
        self._desc_preview_view.set_margin_end(12)
        self._desc_preview_view.set_top_margin(0)
        self._desc_preview_view.set_bottom_margin(0)
        self._desc_preview_view.set_left_margin(0)
        self._desc_preview_view.set_right_margin(0)
        self._desc_text_row.set_child(self._desc_preview_view)
        self._desc_text_list.append(self._desc_text_row)
        self._desc_box.append(self._desc_text_list)
        self._info_box.append(self._desc_box)

        # --- Page 2: Requirements container (Persistent Skeleton, 100% height) ---
        reqs_scroll = Gtk.ScrolledWindow()
        reqs_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.AUTOMATIC)
        reqs_scroll.set_propagate_natural_width(False)
        reqs_scroll.set_vexpand(True)
        self.reqs_section = ModRequirementsSection(
            manager=self.manager,
            get_current_item=lambda: (
                p.current_item if (p := pane_ref()) is not None and not p._cleaned_up else None
            ),
            get_root_window=lambda: (
                p._get_root_window()
                if (p := pane_ref()) is not None and not p._cleaned_up
                else None
            ),
            on_reqs_updated=lambda count: (
                p.update_reqs_badge(count)
                if (p := pane_ref()) is not None and not p._cleaned_up
                else None
            ),
        )
        reqs_scroll.set_child(self.reqs_section)
        self.page_reqs = self.view_stack.add_titled_with_icon(
            reqs_scroll,
            "reqs",
            translate("ui.mod_details.tabs.requirements"),
            icons.MANAGE_DEPENDENCIES,
        )

        # --- Page 3: File structure container (Persistent Skeleton, 100% height) ---
        files_scroll = Gtk.ScrolledWindow()
        files_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.AUTOMATIC)
        files_scroll.set_propagate_natural_width(False)
        files_scroll.set_vexpand(True)
        self._file_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._file_box.set_vexpand(True)

        self.config_section = ModConfigurationSection(
            manager=self.manager,
            get_current_item=lambda: (
                p.current_item if (p := pane_ref()) is not None and not p._cleaned_up else None
            ),
            get_root_window=lambda: (
                p._get_root_window()
                if (p := pane_ref()) is not None and not p._cleaned_up
                else None
            ),
            on_recipe_applied=lambda: (
                p._on_recipe_applied()
                if (p := pane_ref()) is not None and not p._cleaned_up
                else None
            ),
            on_configuration_loaded=lambda item, recipe, excluded_files, is_staged: (
                p._on_configuration_loaded(item, recipe, excluded_files, is_staged)
                if (p := pane_ref()) is not None and not p._cleaned_up
                else None
            ),
        )
        self._file_box.append(self.config_section)

        tree_header_box = Gtk.ListBox()
        tree_header_box.set_selection_mode(Gtk.SelectionMode.NONE)
        tree_header_box.add_css_class("boxed-list")

        self._tree_header = make_plain_action_row(
            title=translate("ui.mod_details.file_structure_header"),
            subtitle=translate("ui.common.none"),
        )

        self._btn_toggle_tree = Gtk.Button()
        self._btn_toggle_tree.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
        self._btn_toggle_tree.add_css_class("flat")
        self._btn_toggle_tree.add_css_class("header-icon-btn")
        self._btn_toggle_tree.set_valign(Gtk.Align.CENTER)
        self._btn_toggle_tree.set_tooltip_text(translate("ui.mod_details.collapse_all_folders"))
        self._connect_child_signal(self._btn_toggle_tree, "clicked", "_on_toggle_tree_clicked")
        self._tree_header.add_suffix(self._btn_toggle_tree)
        tree_header_box.append(self._tree_header)

        # Quick Select All / Deselect All bar for interactive file toggles
        self._file_quick_row = Gtk.ListBoxRow(activatable=False, selectable=False)
        quick_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        quick_box.set_margin_start(6)
        quick_box.set_margin_end(6)
        quick_box.set_margin_top(2)
        quick_box.set_margin_bottom(2)
        quick_box.set_hexpand(True)

        self._btn_select_all_files = Gtk.Button(
            label=translate("ui.mod_details.configuration.select_all")
        )
        self._btn_select_all_files.add_css_class("flat")
        self._btn_select_all_files.set_hexpand(True)
        self._connect_child_signal(self._btn_select_all_files, "clicked", "_on_select_all_files")
        quick_box.append(self._btn_select_all_files)

        self._btn_deselect_all_files = Gtk.Button(
            label=translate("ui.mod_details.configuration.deselect_all")
        )
        self._btn_deselect_all_files.add_css_class("flat")
        self._btn_deselect_all_files.set_hexpand(True)
        self._connect_child_signal(
            self._btn_deselect_all_files, "clicked", "_on_deselect_all_files"
        )
        quick_box.append(self._btn_deselect_all_files)
        self._file_quick_row.set_child(quick_box)
        self._file_quick_row.set_visible(False)
        tree_header_box.append(self._file_quick_row)

        # Apply File Changes action row (sensitive only when pending exclusions differ from saved)
        self._apply_files_row = Gtk.ListBoxRow(activatable=False, selectable=False)
        apply_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        apply_box.set_margin_start(12)
        apply_box.set_margin_end(12)
        apply_box.set_margin_top(6)
        apply_box.set_margin_bottom(6)

        self._btn_apply_files = Gtk.Button(
            label=translate("ui.mod_details.configuration.apply_file_changes")
        )
        self._btn_apply_files.add_css_class("suggested-action")
        self._btn_apply_files.set_hexpand(True)
        self._btn_apply_files.set_valign(Gtk.Align.CENTER)
        self._btn_apply_files.set_sensitive(False)
        self._btn_apply_files.set_tooltip_text(
            translate("ui.mod_details.configuration.apply_file_changes_tooltip")
        )
        self._connect_child_signal(self._btn_apply_files, "clicked", "_on_apply_files_clicked")
        apply_box.append(self._btn_apply_files)
        self._apply_files_row.set_child(apply_box)
        self._apply_files_row.set_visible(False)
        tree_header_box.append(self._apply_files_row)

        self._file_box.append(tree_header_box)

        self._file_tree_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._file_tree_container.set_vexpand(True)
        self._file_widget: Any = None
        self._file_box.append(self._file_tree_container)
        self._tree_expanded = True
        files_scroll.set_child(self._file_box)
        self.page_files = self.view_stack.add_titled_with_icon(
            files_scroll,
            "files",
            translate("ui.mod_details.tabs.files"),
            icons.FOLDER,
        )
        self._connect_child_signal(
            self.view_stack, "notify::visible-child-name", "_on_view_stack_page_changed"
        )

        self._unsub_deps: Callable[[], None] | None = event_bus.subscribe(
            DependenciesUpdated, self._on_dependencies_updated_event, dispatch_to_ui=True
        )
        self._destroy_handler_id: int = self.connect("destroy", self._on_destroy)

    def _connect_signal(self, owner: Any, signal_name: str, callback: Callable[..., Any]) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def _connect_child_signal(self, owner: Any, signal_name: str, method_name: str) -> int:
        pane_ref = weakref.ref(self)

        def _dispatch(*args: Any) -> Any:
            live = pane_ref()
            if live is None or live._cleaned_up:
                return None
            return getattr(live, method_name)(*args)

        return self._connect_signal(owner, signal_name, _dispatch)

    def _on_unmap(self, *_args: Any) -> None:
        self._stop_staging_watcher()

    def _cancel_task(self, attr: str) -> None:
        task = getattr(self, attr, None)
        if task is not None:
            setattr(self, attr, None)
            cancel = getattr(task, "cancel", None)
            if callable(cancel):
                cancel()

    def _cancel_pending_tasks(self) -> None:
        for attr in (
            "_cover_task",
            "_file_task",
            "_tier_task",
            "_tags_task",
            "_batch_task",
            "_staging_scan_task",
        ):
            self._cancel_task(attr)

    def _on_destroy(self, *_args: Any) -> None:
        if not self.__dict__ or self._cleaned_up:
            return
        self._cleaned_up = True
        self._cancel_pending_tasks()
        self.metadata_pending_label.close()
        self._rebuild_generation += 1
        self._file_generation += 1
        self.current_item = None
        self.current_cover_path = None
        self._current_archive_path = None
        self._current_staging_dir = None
        if self._file_widget is not None and hasattr(self._file_widget, "_on_destroy"):
            self._file_widget._on_destroy()
        self._file_widget = None
        self._materialized_tree = None
        self._rendered_tree = None
        self._pending_file_tree = None
        self._tree_recipe_item = None
        self._tree_excluded_entries = []
        self._tree_saved_exclusions.clear()
        self._tree_pending_exclusions.clear()
        self._populate_file_tree_fn = None
        if hasattr(self, "_tier_loading_delay"):
            self._tier_loading_delay.cancel()
        if hasattr(self, "_cover"):
            self._cover.reset()
        self._tags_flow = None
        self._tag_chip_pool.clear()
        self._rendered_tags_sig = None
        self._last_desc_text = None
        self._tier_cache.clear()
        if hasattr(self, "reqs_section") and hasattr(self.reqs_section, "_on_destroy"):
            self.reqs_section._on_destroy()
        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            if handler_id and hash(owner) != 0 and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._unmap_handler_id = 0
        self._destroy_handler_id = 0
        if self._unsub_deps:
            self._unsub_deps()
            self._unsub_deps = None
        self._disconnect_style_manager()
        if hasattr(self, "_staging_watcher"):
            self._staging_watcher.stop_watching()
        self._window = None
        self.on_collapse = None

    def _disconnect_style_manager(self) -> None:
        style_manager = getattr(self, "_style_manager", None)
        if style_manager is not None:
            if self._dark_handler_id and style_manager.handler_is_connected(self._dark_handler_id):
                style_manager.disconnect(self._dark_handler_id)
            self._dark_handler_id = 0
            if self._hc_handler_id and style_manager.handler_is_connected(self._hc_handler_id):
                style_manager.disconnect(self._hc_handler_id)
            self._hc_handler_id = 0

    def _get_multi_select_palette(self) -> dict[str, str]:
        """Return WCAG AA theme-aware foreground colors for multi-select status tokens."""
        style_manager = getattr(self, "_style_manager", None)
        is_dark = bool(style_manager and style_manager.get_dark())
        is_hc = bool(style_manager and style_manager.get_high_contrast())
        if is_dark:
            if is_hc:
                return {
                    "enabled": "#7ae8b4",
                    "tool": "#ffd49e",
                    "disabled": "#deddda",
                    "downloaded": "#deddda",
                    "update": "#fff294",
                }
            return {
                "enabled": "#4cd495",
                "tool": "#ffbe6f",
                "disabled": "#c0bfbc",
                "downloaded": "#b5b4b0",
                "update": "#f8e45c",
            }
        if is_hc:
            return {
                "enabled": "#0f4f30",
                "tool": "#6b2b00",
                "disabled": "#2d2c30",
                "downloaded": "#2d2c30",
                "update": "#573b00",
            }
        return {
            "enabled": "#196f46",
            "tool": "#9a3f00",
            "disabled": "#4a494d",
            "downloaded": "#424048",
            "update": "#785300",
        }

    def _render_multi_select_summary(self, stats: tuple[int, int, int, int, int, int, int]) -> None:
        """Render multi-select summary markup using the active theme palette."""
        (
            total_archived,
            total_staged,
            update_count,
            enabled_count,
            tool_count,
            staged_count,
            downloaded_count,
        ) = stats
        palette = self._get_multi_select_palette()
        stat_tokens = [
            f"<span foreground='{palette['enabled']}'>"
            f"{translate('ui.mod_details.multi_enabled', count=enabled_count)}</span>",
        ]
        if tool_count > 0:
            stat_tokens.append(
                f"<span foreground='{palette['tool']}'>"
                f"{translate_plural('ui.mod_details.multi_active_tools', tool_count)}</span>"
            )
        stat_tokens.extend(
            [
                f"<span foreground='{palette['disabled']}'>"
                f"{translate('ui.mod_details.multi_disabled', count=staged_count)}</span>",
                f"<span foreground='{palette['downloaded']}'>"
                f"{translate('ui.mod_details.multi_downloaded', count=downloaded_count)}</span>",
            ]
        )
        stat_lines = [
            " • ".join(stat_tokens),
            translate("ui.mod_details.multi_archive_size", size=format_bytes(total_archived)),
        ]
        if total_staged > 0:
            stat_lines.append(
                translate("ui.mod_details.multi_staged_size", size=format_bytes(total_staged))
            )
            stat_lines.append(
                translate(
                    "ui.mod_details.multi_total_size",
                    size=format_bytes(total_archived + total_staged),
                )
            )
        if update_count > 0:
            stat_lines.append(
                f"<span fgcolor='{palette['update']}'>"
                f"{translate_plural('ui.mod_details.multi_updates_available', update_count)}</span>"
            )
        self.subtitle_label.set_markup("\n".join(stat_lines))

    def _on_style_changed(self, *_args: object) -> None:
        if not self._cleaned_up and self._multi_select_stats is not None:
            self._render_multi_select_summary(self._multi_select_stats)

    def _on_open_archived(self, *_args: Any) -> None:
        if self._cleaned_up:
            return
        if self._current_archive_path:
            reveal_in_file_manager(self._current_archive_path)

    def _on_open_staged(self, *_args: Any) -> None:
        if self._cleaned_up:
            return
        if self.current_item:
            try:
                self.current_item.cached_issues = None
            except Exception as e:
                logger.debug("Failed resetting cached_issues on current_item: %s", e)
        if self._current_staging_dir:
            open_path(self._current_staging_dir)

    def _on_cover_double_click(
        self, _g: Gtk.GestureClick, n_press: int, _x: float, _y: float
    ) -> None:
        if n_press == 2 and self.current_cover_path and self.current_cover_path.is_file():
            open_path(self.current_cover_path)

    def _on_toggle_desc_clicked(self, _btn: Gtk.Button) -> None:
        """Toggle visibility of description excerpt in sidebar."""
        self._desc_expanded = not self._desc_expanded
        self._desc_text_list.set_visible(self._desc_expanded)
        icon_name = icons.CHEVRON_UP if self._desc_expanded else icons.CHEVRON_DOWN
        self._btn_toggle_desc.set_child(icons.create_symbolic_icon(icon_name))
        tooltip = (
            translate("ui.mod_details.collapse_description")
            if self._desc_expanded
            else translate("ui.mod_details.expand_description")
        )
        self._btn_toggle_desc.set_tooltip_text(tooltip)

    def _get_root_window(self) -> Gtk.Window | None:
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            return root
        return self._window if isinstance(self._window, Gtk.Window) else None

    def _on_read_full_clicked(self, _btn: Gtk.Button) -> None:
        """Open unified ModPropertiesWindow focused on description reader."""
        if self.current_item:
            from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow

            root_win = self._get_root_window()
            ModPropertiesWindow.open(
                self.current_item,
                transient_for=root_win,
                default_tab="description",
            )

    def update_reqs_badge(self, count: int) -> None:
        """Update dynamic requirement badge counter on switcher."""
        if hasattr(self, "page_reqs") and self.page_reqs:
            self.page_reqs.set_badge_number(count)
            self.page_reqs.set_title(translate("ui.mod_details.tabs.requirements"))

    def update_files_badge(self, count: int) -> None:
        """Update dynamic staged files badge counter on switcher."""
        if hasattr(self, "page_files") and self.page_files:
            self.page_files.set_badge_number(count)
            self.page_files.set_title(translate("ui.mod_details.tabs.files"))

    def _on_recipe_applied(self) -> None:
        """Callback when a Mod Recipe is applied, updated, or reset."""
        if self.current_item:
            self.current_item.cached_staged_entries = None
            self.current_item.cached_staged_size = None
            self.bind_item(self.current_item, force_rebuild=True)

    def _on_title_link_activated(self, _label: Gtk.Label, uri: str) -> bool:
        if uri:
            open_url(uri)
        return True

    def _on_toggle_tags_clicked(self, _btn: Gtk.Button) -> None:
        if self._tags_total == 0:
            return
        if self._tags_expanded:
            self._tags_cell_list.set_visible(False)
            self._tags_expanded = False
            self._btn_toggle_tags.set_child(icons.create_symbolic_icon(icons.CHEVRON_DOWN))
            self._btn_toggle_tags.set_tooltip_text(translate("ui.mod_details.expand_tags"))
        else:
            self._tags_cell_list.set_visible(True)
            self._tags_expanded = True
            self._btn_toggle_tags.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
            self._btn_toggle_tags.set_tooltip_text(translate("ui.mod_details.collapse_tags"))

    def _on_manage_tags_clicked(self, _btn: Gtk.Button) -> None:
        if not self.current_item or not self.current_item.mod_uid:
            return
        from dunamodmanager.gui.tags_dialog import TagsDialog

        g_name = config.get_active_game_id()
        root_win = self.get_root()
        m_id = str(self.current_item.mod_uid)
        m_title = str(self.current_item.title)

        def _on_tags_updated_callback():
            if self._cleaned_up:
                return
            updated_tags = self.manager.get_tags_for_mod(g_name, m_id, include_internal=True)
            self.update_tags(updated_tags)
            if root_win and hasattr(root_win, "update_mod_tags_in_place"):
                root_win.update_mod_tags_in_place(m_id, updated_tags)
            else:
                if root_win and hasattr(root_win, "build_filter_panel_content"):
                    root_win.build_filter_panel_content()
                from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

                if DependencyGraphWindow._instance:
                    DependencyGraphWindow._instance.refresh_graph(preserve_camera=True)

        TagsDialog.open(
            game_name=g_name,
            manager=self.manager,
            mod_uid=m_id,
            mod_title=m_title,
            parent_window=root_win if isinstance(root_win, Gtk.Window) else None,
            on_tags_updated=_on_tags_updated_callback,
        )

    def _on_toggle_reqs_clicked(self, btn: Gtk.Button) -> None:
        self.reqs_section._on_toggle_reqs_clicked(btn)

    def _on_manage_deps_clicked(self, btn: Gtk.Button) -> None:
        self.reqs_section._on_manage_deps_clicked(btn)

    def _on_graph_clicked(self, btn: Gtk.Button) -> None:
        self.reqs_section._on_graph_clicked(btn)

    def _on_sync_requirements_clicked(self, btn: Gtk.Button) -> None:
        self.reqs_section._on_sync_requirements_clicked(btn)

    def _on_remove_requirements_clicked(self, btn: Gtk.Button) -> None:
        self.reqs_section._on_remove_requirements_clicked(btn)

    def _on_show_dependents_clicked(self, btn: Gtk.Button) -> None:
        self.reqs_section._on_show_dependents_clicked(btn)

    def _on_toggle_tree_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up:
            return
        if self._file_widget is None and self._pending_file_tree is not None:
            self._materialize_pending_file_tree()
        if not self._file_widget:
            return
        if self._tree_expanded:
            self._file_widget.collapse_all()
            self._tree_expanded = False
            self._btn_toggle_tree.set_child(icons.create_symbolic_icon(icons.CHEVRON_DOWN))
            self._btn_toggle_tree.set_tooltip_text(translate("ui.mod_details.expand_all_folders"))
        else:
            self._file_widget.expand_all()
            self._tree_expanded = True
            self._btn_toggle_tree.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
            self._btn_toggle_tree.set_tooltip_text(translate("ui.mod_details.collapse_all_folders"))

    def _on_view_stack_page_changed(self, _stack: Adw.ViewStack, _pspec: Any) -> None:
        if self._cleaned_up:
            return
        if (
            self.view_stack.get_visible_child_name() == "files"
            and self._pending_file_tree is not None
        ):
            self._materialize_pending_file_tree()

    def _clear_file_tree_widget(self) -> None:
        if self._file_widget is not None and hasattr(self._file_widget, "cleanup"):
            self._file_widget.cleanup()
        child = self._file_tree_container.get_first_child()
        while child:
            next_c = child.get_next_sibling()
            if hasattr(child, "cleanup"):
                child.cleanup()
            self._file_tree_container.remove(child)
            child = next_c
        self._file_widget = None
        self._materialized_tree = None

    @staticmethod
    def _extract_unique_file_paths(
        entries: list[str], extra_excluded: list[str] | None = None
    ) -> list[str]:
        """Return sorted unique non-directory file paths from entries plus excluded paths."""
        seen: set[str] = set()
        files: list[str] = []
        for raw in list(entries) + list(extra_excluded or []):
            if not raw or raw.endswith(("/", "\\")):
                continue
            norm = raw.replace("\\", "/").strip("/")
            if norm and norm not in seen:
                seen.add(norm)
                files.append(norm)
        files.sort()
        return files

    def _compute_tree_toggle_context(
        self, item: ModItem, entries: list[str], is_staged: bool
    ) -> tuple[list[str], bool, set[str]]:
        """Return (merged_entries, selectable, excluded_paths) for the unified file tree."""
        if not is_staged:
            return list(entries), False, set()

        has_item_config = self._tree_recipe_item is item
        excluded_list = list(self._tree_excluded_entries) if has_item_config else []
        merged_files = self._extract_unique_file_paths(entries, excluded_list)

        recipe = self.config_section.active_recipe if has_item_config else None
        selectable = (
            len(merged_files) >= 2
            or bool(excluded_list)
            or bool(recipe and recipe.excluded_patterns)
        )
        if not selectable:
            return list(entries), False, set()

        merged_entries = list(entries)
        existing_norm = {
            e.replace("\\", "/").strip("/") for e in entries if e and not e.endswith(("/", "\\"))
        }
        for ex in excluded_list:
            norm_ex = ex.replace("\\", "/").strip("/")
            if norm_ex and norm_ex not in existing_norm:
                merged_entries.append(norm_ex)
                existing_norm.add(norm_ex)

        excluded_set = set(self._tree_pending_exclusions) if has_item_config else set()
        return merged_entries, True, excluded_set

    def _update_tree_selection_chrome(
        self, entries: list[str], is_staged: bool, selectable: bool
    ) -> None:
        """Update tree header subtitle, badge, and file-selection action visibility."""
        self._tree_selectable = selectable
        self._file_quick_row.set_visible(selectable)
        self._apply_files_row.set_visible(selectable)

        file_paths = self._extract_unique_file_paths(entries)
        file_count = len(file_paths) if file_paths else len(entries)
        self.update_files_badge(file_count)

        if selectable and file_paths:
            active_count = sum(1 for p in file_paths if p not in self._tree_pending_exclusions)
            self._tree_header.set_subtitle(
                translate(
                    "ui.mod_details.configuration.file_toggles_subtitle",
                    active=active_count,
                    total=len(file_paths),
                )
            )
            has_changes = self._tree_pending_exclusions != self._tree_saved_exclusions
            self._btn_apply_files.set_sensitive(has_changes and not self._applying_file_changes)
        else:
            self._tree_header.set_subtitle(
                translate(
                    "ui.mod_details.staged_structure_items"
                    if is_staged
                    else "ui.mod_details.archive_structure_items",
                    count=file_count,
                )
                if entries
                else translate(
                    "ui.mod_details.staged_structure"
                    if is_staged
                    else "ui.mod_details.archive_contents"
                )
            )
            self._btn_apply_files.set_sensitive(False)

    def _on_configuration_loaded(
        self,
        item: ModItem,
        _recipe: Any,
        excluded_files: list[str],
        _is_staged: bool,
    ) -> None:
        """Synchronize the unified file tree once background recipe inspection finishes."""
        if self._cleaned_up or self.current_item is not item:
            return
        self._tree_recipe_item = item
        self._tree_excluded_entries = list(excluded_files)
        self._tree_saved_exclusions = {p.replace("\\", "/").strip("/") for p in excluded_files if p}
        self._tree_pending_exclusions = set(self._tree_saved_exclusions)
        self._applying_file_changes = False

        if self._rendered_tree is not None and self._rendered_tree[0] is item:
            _, is_staged, entries = self._rendered_tree
            merged_entries, selectable, _ = self._compute_tree_toggle_context(
                item, entries, is_staged
            )
            self._update_tree_selection_chrome(merged_entries, is_staged, selectable)
            if self._file_widget is not None:
                self._materialize_file_tree(item, entries, is_staged)

    def _on_tree_exclusions_changed(self, excluded: set[str]) -> None:
        if self._cleaned_up:
            return
        self._tree_pending_exclusions = set(excluded)
        if self._file_widget is not None:
            active_count, total_count = self._file_widget.get_file_counts()
            self._tree_header.set_subtitle(
                translate(
                    "ui.mod_details.configuration.file_toggles_subtitle",
                    active=active_count,
                    total=total_count,
                )
            )
        has_changes = self._tree_pending_exclusions != self._tree_saved_exclusions
        self._btn_apply_files.set_sensitive(has_changes and not self._applying_file_changes)

    def _on_select_all_files(self, _btn: Gtk.Button) -> None:
        if self._file_widget is not None:
            self._file_widget.select_all()

    def _on_deselect_all_files(self, _btn: Gtk.Button) -> None:
        if self._file_widget is not None:
            self._file_widget.deselect_all()

    def _on_apply_files_clicked(self, _btn: Gtk.Button) -> None:
        if self._cleaned_up or self._applying_file_changes or not self.current_item:
            return
        win = self._get_root_window()
        if not win or not hasattr(win, "mod_actions"):
            return
        item = self.current_item
        g_name = config.get_active_game_id()
        is_profile = self.config_section.is_profile_specific
        excluded = sorted(self._tree_pending_exclusions)

        self._applying_file_changes = True
        self._btn_apply_files.set_sensitive(False)

        pane_ref = weakref.ref(self)

        def _on_done() -> None:
            live = pane_ref()
            if live is not None and not live._cleaned_up:
                live._applying_file_changes = False
                live._on_recipe_applied()

        def _on_err() -> None:
            live = pane_ref()
            if live is not None and not live._cleaned_up:
                live._applying_file_changes = False
                has_changes = live._tree_pending_exclusions != live._tree_saved_exclusions
                live._btn_apply_files.set_sensitive(has_changes)

        win.mod_actions.apply_file_filter_selection(
            g_name,
            item,
            excluded_patterns=excluded,
            profile_specific=is_profile,
            on_finished=_on_done,
            on_error=_on_err,
        )

    def _materialize_pending_file_tree(self) -> None:
        if self._cleaned_up:
            return
        pending = self._pending_file_tree
        if pending is None:
            return
        item, entries, is_staged = pending
        self._materialize_file_tree(item, entries, is_staged)

    def _materialize_file_tree(self, item: ModItem, entries: list[str], is_staged: bool) -> None:
        if self._cleaned_up:
            return
        self._pending_file_tree = None
        merged_entries, selectable, excluded_set = self._compute_tree_toggle_context(
            item, entries, is_staged
        )
        mat_key = (item, is_staged, merged_entries, selectable, tuple(sorted(excluded_set)))
        if self._file_widget is not None and self._materialized_tree == mat_key:
            self._update_tree_selection_chrome(merged_entries, is_staged, selectable)
            return
        if self._file_widget is None:
            self._file_widget = FileStructureWidget()
            self._file_tree_container.append(self._file_widget)

        pane_ref = weakref.ref(self)

        def _on_changed(updated_excl: set[str]) -> None:
            live = pane_ref()
            if live is not None and not live._cleaned_up:
                live._on_tree_exclusions_changed(updated_excl)

        self._file_widget.set_paths(
            merged_entries,
            selectable=selectable,
            excluded_paths=excluded_set,
            on_exclusions_changed=_on_changed if selectable else None,
        )
        self._materialized_tree = mat_key
        self._update_tree_selection_chrome(merged_entries, is_staged, selectable)
        self._tree_expanded = True
        self._btn_toggle_tree.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
        self._btn_toggle_tree.set_tooltip_text(translate("ui.mod_details.collapse_all_folders"))
        self._btn_toggle_tree.set_sensitive(bool(merged_entries))

    def _stop_staging_watcher(self) -> None:
        """Cancel and clean up all active staging directory monitors."""
        self._staging_watcher.stop_watching()
        self._current_staging_dir = None

    def _start_staging_watcher(self, staging_dir: Path, item: ModItem) -> None:
        """Recursively monitor staging directory and subdirectories for the active mod."""
        self._current_staging_dir = staging_dir
        self._staging_watcher.start_watching(staging_dir, item)

    def _on_staging_settled(self, st_dir: Path, st_item: ModItem) -> None:
        if self._cleaned_up or self.current_item is not st_item:
            return

        generation = self._file_generation
        g_name = config.get_active_game_id()
        mod_uid, title = st_item.mod_uid, st_item.title

        def _scan():
            entries, total_sz = get_staged_entries_and_size(st_dir)
            issues: dict[str, Any] = {}
            if hasattr(self, "manager") and self.manager:
                try:
                    issues = self.manager.get_mod_issues(g_name, mod_uid, title)
                except Exception as e:
                    logger.debug("Failed checking mod issues on staging settled: %s", e)
            return entries, total_sz, issues

        def _on_scan_done(result):
            if (
                self._cleaned_up
                or self.current_item is not st_item
                or generation != self._file_generation
            ):
                return
            entries, total_sz, issues = result
            st_item.cached_file_entries = entries
            st_item.cached_staged_entries = entries
            st_item.cached_staged_size = total_sz
            st_item.cached_issues = issues
            self._lbl_staged.set_text(format_bytes(total_sz) if total_sz else "None")
            if self._populate_file_tree_fn:
                self._populate_file_tree_fn(entries)
            file_paths = self._extract_unique_file_paths(entries)
            self.update_files_badge(len(file_paths) if file_paths else len(entries))
            if self._current_staging_dir == st_dir:
                self._row_staged.set_activatable(True)
                self._row_staged.set_tooltip_text(
                    translate(
                        "ui.mod_details.open_staging_tooltip",
                        default="Open staging directory for this mod",
                    )
                )
            g_name = config.get_active_game_id()
            if hasattr(self, "config_section") and self.config_section:
                self.config_section.bind_item(st_item, g_name)

        self._cancel_task("_staging_scan_task")
        self._staging_scan_task = run_in_background(_scan, _on_scan_done, lambda _e: None)

    def bind_item(
        self,
        item: ModItem | None,
        count: int = 0,
        selected_mods: list[ModItem] | None = None,
        force_rebuild: bool = False,
    ) -> None:
        """Update the UI with the selected ModItem or batch selection."""
        if self._cleaned_up:
            return
        is_multi = count > 1 or bool(selected_mods and len(selected_mods) > 1)
        if not force_rebuild and item is not None and self.current_item is item and not is_multi:
            return

        if not force_rebuild and not self.is_popup and (item is not None or is_multi):
            # Skip heavy details rebuild only if attached to a hidden/collapsed ancestor.
            # Unbinding (item is None) always runs so stale item/cover references are released.
            parent = self.get_parent()
            has_hidden_ancestor = False
            while parent is not None:
                if not parent.get_visible():
                    has_hidden_ancestor = True
                    break
                parent = parent.get_parent()
            if has_hidden_ancestor:
                return

        self._cancel_pending_tasks()
        self._file_generation += 1
        self._tier_generation += 1
        self._tier_loading_delay.cancel()
        self._tier_metadata = None
        self._multi_select_stats = None
        self._tree_recipe_item = None
        self._tree_saved_exclusions.clear()
        self._tree_pending_exclusions.clear()
        self._tree_excluded_entries = []
        self._tree_selectable = False
        self._applying_file_changes = False
        self._file_quick_row.set_visible(False)
        self._apply_files_row.set_visible(False)
        self._btn_apply_files.set_sensitive(False)
        self.config_section.bind_item(None, config.get_active_game_id())
        self.current_item = item
        self.metadata_pending_label.bind_item(
            config.get_active_game_id(),
            str(item.mod_uid) if item is not None and not is_multi else None,
        )
        self.current_cover_path = None

        if is_multi:
            self._tier_displayed_for = None
            self._rebuild_generation += 1
            multi_gen = self._rebuild_generation
            self._stop_staging_watcher()
            self._current_staging_dir = None
            self._cover.reset()
            self.cover_frame.set_visible(False)
            self.view_switcher.set_visible(False)
            self.view_stack.set_visible(False)
            self._details_list.set_visible(False)
            self._tags_box.set_visible(False)
            self._desc_box.set_visible(False)
            self.reqs_section.set_visible(False)
            self.reqs_section.reset_to_empty()
            self._file_box.set_visible(False)
            self._clear_file_tree_widget()
            self._rendered_tree = None
            self._pending_file_tree = None
            self._populate_file_tree_fn = None

            if not selected_mods:
                self.title_label.set_text(
                    translate_plural(
                        "ui.mod_details.multi_selected",
                        count=count,
                    )
                )
                self.title_label.set_tooltip_text(None)
                self.subtitle_label.set_text("")
                return

            self.title_label.set_text(
                translate_plural(
                    "ui.mod_details.multi_selected",
                    count=len(selected_mods),
                )
            )
            self.title_label.set_tooltip_text(None)
            self.subtitle_label.set_text(translate("ui.mod_details.calculating_sizes"))

            game_name = config.get_active_game_id()
            download_dir = config.get_game_download_dir(get_game_domain(game_name))
            from dunamodmanager.core.staging import get_mod_staging_dir

            # Snapshot plain mod attributes on the main thread before entering worker.
            mod_snapshots = [
                (
                    getattr(mod_item, "active_status", "") or ModStatus.DOWNLOADED,
                    bool(mod_item.is_outdated),
                    [dict(file_entry) for file_entry in (mod_item.files or ())],
                    getattr(mod_item, "cached_staged_size", None),
                    mod_item.mod_uid,
                    mod_item.title,
                )
                for mod_item in selected_mods
            ]

            def _calc_batch_sizes(snapshots=mod_snapshots):
                total_archived = 0
                total_staged = 0
                update_count = 0
                enabled_count = 0
                tool_count = 0
                staged_count = 0
                downloaded_count = 0
                for status, is_outdated, files_copy, cached_sz, m_uid, m_title in snapshots:
                    if status == ModStatus.ENABLED:
                        enabled_count += 1
                    elif status == ModStatus.ACTIVE_TOOL:
                        tool_count += 1
                    elif status in (ModStatus.DISABLED, ModStatus.STAGED):
                        staged_count += 1
                    else:
                        downloaded_count += 1

                    if is_outdated:
                        update_count += 1
                    for file_entry in files_copy:
                        size = file_entry.get("file_size") or file_entry.get("size_in_bytes")
                        if size:
                            try:
                                total_archived += int(size)
                                continue
                            except (ValueError, TypeError) as e:
                                logger.debug("Invalid file size in file_entry (%r): %s", size, e)
                        f_name = file_entry.get("file_name")
                        if f_name:
                            f_path = download_dir / f_name
                            if f_path.exists():
                                total_archived += f_path.stat().st_size
                    if status in (
                        ModStatus.ENABLED,
                        ModStatus.ACTIVE_TOOL,
                        ModStatus.DISABLED,
                        ModStatus.STAGED,
                    ):
                        if cached_sz is not None and cached_sz > 0:
                            total_staged += cached_sz
                        else:
                            mod_dir = get_mod_staging_dir(game_name, m_uid, m_title)
                            if mod_dir.exists():
                                sz = get_directory_size(mod_dir)
                                if sz > 0:
                                    total_staged += sz
                return (
                    total_archived,
                    total_staged,
                    update_count,
                    enabled_count,
                    tool_count,
                    staged_count,
                    downloaded_count,
                )

            def _on_batch_calc_done(res):
                if (
                    not self._cleaned_up
                    and self._rebuild_generation == multi_gen
                    and not self.current_item
                    and selected_mods
                ):
                    if len(res) == 7:
                        (
                            total_archived,
                            total_staged,
                            update_count,
                            enabled_count,
                            tool_count,
                            staged_count,
                            downloaded_count,
                        ) = res
                    else:
                        (
                            total_archived,
                            total_staged,
                            update_count,
                            enabled_count,
                            staged_count,
                            downloaded_count,
                        ) = res
                        tool_count = 0
                    stats = (
                        total_archived,
                        total_staged,
                        update_count,
                        enabled_count,
                        tool_count,
                        staged_count,
                        downloaded_count,
                    )
                    self._multi_select_stats = stats
                    self._render_multi_select_summary(stats)

            self._cancel_task("_batch_task")
            self._batch_task = run_in_background(_calc_batch_sizes, _on_batch_calc_done)
            return

        if not item:
            self._tier_displayed_for = None
            self._rebuild_generation += 1
            self._stop_staging_watcher()
            self._current_staging_dir = None
            self._cover.reset()
            self.cover_frame.set_visible(True)
            self.title_label.set_text(translate("ui.mod_details.empty_title"))
            self.title_label.set_tooltip_text(None)
            self.subtitle_label.set_text(translate("ui.mod_details.empty_subtitle"))
            none_txt = translate("ui.common.none")
            configure_label_overflow(self._lbl_source, none_txt, max_width_chars=28)
            configure_label_overflow(self._lbl_tier, none_txt, max_width_chars=28)
            self._lbl_categories.set_text(none_txt)
            self._lbl_downloaded.set_text(none_txt)
            self._lbl_updated.set_text(none_txt)
            self._lbl_archived.set_text(none_txt)
            self._lbl_staged.set_text(none_txt)
            self._row_archived.set_activatable(False)
            self._row_archived.set_tooltip_text(None)
            self._row_staged.set_activatable(False)
            self._row_staged.set_tooltip_text(None)
            self._current_archive_path = None
            self._current_staging_dir = None
            self.view_switcher.set_visible(False)
            self.view_stack.set_visible(False)
            self.update_reqs_badge(0)
            self.update_files_badge(0)
            self._details_list.set_visible(False)
            self._tags_box.set_visible(False)
            self._desc_box.set_visible(False)
            self._render_tags_section(None, [])
            self.reqs_section.set_visible(False)
            self.reqs_section.reset_to_empty()
            self.reqs_section.req_actions_row.set_sensitive(False)
            self.reqs_section.btn_sync.set_sensitive(False)
            self.reqs_section.btn_manage_deps.set_sensitive(False)
            self.reqs_section.btn_graph.set_sensitive(False)
            self.reqs_section.btn_show_dependents.set_sensitive(False)
            self._file_box.set_visible(False)
            self._tree_header.set_title(translate("ui.mod_details.file_structure_header"))
            self._tree_header.set_subtitle(none_txt)

            self._btn_toggle_tree.set_sensitive(False)
            self._clear_file_tree_widget()
            self._rendered_tree = None
            self._pending_file_tree = None
            self._populate_file_tree_fn = None
            if self._last_desc_text != "":
                self._desc_preview_view.set_rich_text("")
                self._last_desc_text = ""
            return

        # Show skeleton containers
        self.cover_frame.set_visible(True)
        self.view_switcher.set_visible(True)
        self.view_stack.set_visible(True)
        self._details_list.set_visible(True)
        self._tags_box.set_visible(True)
        self._desc_box.set_visible(True)
        self.reqs_section.set_visible(True)
        self._file_box.set_visible(True)

        esc_title = safe_markup_escape(item.title)
        esc_url = safe_markup_escape(item.url) if item.url else ""
        self.title_label.set_markup(
            f"<a href='{esc_url}'>{esc_title}</a>" if esc_url else f"<b>{esc_title}</b>"
        )
        clean_version = sanitize_display_text(
            format_version(item.active_version) or item.active_version
        )
        clean_author = sanitize_display_text(item.author)
        clean_mod_id = sanitize_display_text(item.provider_mod_id)
        if item.is_unavailable:
            self.title_label.set_tooltip_text(
                translate("ui.mod_details.unavailable_upstream_tooltip")
            )
            if clean_mod_id:
                self.subtitle_label.set_text(
                    translate(
                        "ui.mod_details.subtitle_unavailable",
                        default=(
                            f"v{clean_version} by {clean_author} • "
                            f"{clean_mod_id} • Unavailable Upstream"
                        ),
                        version=clean_version,
                        author=clean_author,
                        mod_id=clean_mod_id,
                    )
                )
            else:
                self.subtitle_label.set_text(
                    translate(
                        "ui.mod_details.version_by_author",
                        version=clean_version,
                        author=clean_author,
                    )
                    + " • "
                    + translate("ui.mod_details.unavailable_upstream_tooltip")
                )
        else:
            self.title_label.set_tooltip_text(translate("ui.mod_details.open_nexus_tooltip"))
            if clean_mod_id:
                self.subtitle_label.set_text(
                    translate(
                        "ui.mod_details.subtitle_available",
                        default=f"v{clean_version} by {clean_author} • {clean_mod_id}",
                        version=clean_version,
                        author=clean_author,
                        mod_id=clean_mod_id,
                    )
                )
            else:
                self.subtitle_label.set_text(
                    translate(
                        "ui.mod_details.version_by_author",
                        version=clean_version,
                        author=clean_author,
                    )
                )

        self._rebuild_details(item, force_rebuild=force_rebuild)

    def update_metadata(self, item: ModItem) -> None:
        """Update displayed metadata in-place when the item changes."""
        if not item:
            return
        self.metadata_pending_label.bind_item(config.get_active_game_id(), str(item.mod_uid))
        configure_label_overflow(
            self._lbl_source, mod_source_label(item.source), max_width_chars=28
        )
        if (
            self.current_item is item
            and self._tier_metadata is not None
            and self._tier_metadata != (item.title, item.categories, item.source)
        ):
            self._refresh_tier(item, config.get_active_game_id())
        esc_title = safe_markup_escape(item.title)
        esc_url = safe_markup_escape(item.url) if item.url else ""
        self.title_label.set_markup(
            f"<a href='{esc_url}'>{esc_title}</a>" if esc_url else f"<b>{esc_title}</b>"
        )
        clean_version = sanitize_display_text(
            format_version(item.active_version) or item.active_version
        )
        clean_author = sanitize_display_text(item.author)
        clean_mod_id = sanitize_display_text(item.provider_mod_id)
        if item.is_unavailable:
            self.title_label.set_tooltip_text(
                translate("ui.mod_details.unavailable_upstream_tooltip")
            )
            if clean_mod_id:
                self.subtitle_label.set_text(
                    translate(
                        "ui.mod_details.subtitle_unavailable",
                        default=(
                            f"v{clean_version} by {clean_author} • "
                            f"{clean_mod_id} • Unavailable Upstream"
                        ),
                        version=clean_version,
                        author=clean_author,
                        mod_id=clean_mod_id,
                    )
                )
            else:
                self.subtitle_label.set_text(
                    translate(
                        "ui.mod_details.version_by_author",
                        version=clean_version,
                        author=clean_author,
                    )
                    + " • "
                    + translate("ui.mod_details.unavailable_upstream_tooltip")
                )
        else:
            self.title_label.set_tooltip_text(translate("ui.mod_details.open_nexus_tooltip"))
            if clean_mod_id:
                self.subtitle_label.set_text(
                    translate(
                        "ui.mod_details.subtitle_available",
                        default=f"v{clean_version} by {clean_author} • {clean_mod_id}",
                        version=clean_version,
                        author=clean_author,
                        mod_id=clean_mod_id,
                    )
                )
            else:
                self.subtitle_label.set_text(
                    translate(
                        "ui.mod_details.version_by_author",
                        version=clean_version,
                        author=clean_author,
                    )
                )

    def update_status_and_sizes(self, item: ModItem) -> None:
        """Update presentation immediately and inspect files outside the GTK main loop."""
        if self._cleaned_up or not item:
            return
        self.update_metadata(item)
        self._cancel_task("_file_task")
        self._cancel_task("_staging_scan_task")
        self._file_generation += 1
        generation = self._file_generation
        game_name = config.get_active_game_id()
        mod_uid, title, file_name = item.mod_uid, item.title, item.active_file_name
        status = item.active_status
        staged_entries = item.cached_staged_entries
        staged_size = item.cached_staged_size
        archive_entries = item.cached_archive_entries
        if archive_entries is None and staged_entries is None:
            archive_entries = item.cached_file_entries

        # Reuse valid presentation caches while a worker resolves paths and sizes.
        cached_entries = staged_entries if staged_entries is not None else archive_entries
        if cached_entries is not None:
            self._render_file_tree(item, cached_entries, staged_entries is not None)
        else:
            self._reset_file_tree_pending(is_reading_archive=(status == ModStatus.DOWNLOADED))
        self.config_section.bind_item(None, game_name)

        def _inspect() -> _FileDetails:
            from dunamodmanager.core.staging import get_mod_staging_dir, get_staged_file_name

            staging_dir = get_mod_staging_dir(game_name, mod_uid, title, file_name=file_name)
            staged_file = get_staged_file_name(game_name, mod_uid, title, staging_dir=staging_dir)
            is_staged = staging_dir.is_dir() and (
                staged_file == file_name
                or (not staged_file and status in (ModStatus.STAGED, ModStatus.ENABLED))
            )
            download_dir = config.get_game_download_dir(get_game_domain(game_name))
            archive_path = download_dir / file_name if file_name else None
            archive_size = 0
            if archive_path is not None:
                try:
                    archive_size = archive_path.stat().st_size
                except FileNotFoundError:
                    archive_path = None
            if is_staged:
                if staged_entries is None or staged_size is None:
                    entries, size = get_staged_entries_and_size(staging_dir)
                else:
                    entries, size = staged_entries, staged_size
                return _FileDetails(staging_dir, archive_path, archive_size, entries, size)
            entries = archive_entries
            if entries is None:
                entries = get_archive_contents(archive_path) if archive_path else []
            return _FileDetails(None, archive_path, archive_size, entries, 0)

        def _is_current() -> bool:
            return (
                not self._cleaned_up
                and generation == self._file_generation
                and self.current_item is item
                and item.active_file_name == file_name
                and item.active_status == status
            )

        def _apply(result: _FileDetails) -> None:
            if not _is_current():
                return
            self._current_archive_path = result.archive_path
            self._current_staging_dir = result.staging_dir
            self._row_archived.set_activatable(result.archive_path is not None)
            self._row_archived.set_tooltip_text(
                translate("ui.mod_details.open_archive_tooltip") if result.archive_path else None
            )
            self._row_staged.set_activatable(result.staging_dir is not None)
            self._row_staged.set_tooltip_text(
                translate("ui.mod_details.open_staging_tooltip") if result.staging_dir else None
            )
            self._lbl_archived.set_text(
                format_bytes(result.archive_size)
                if result.archive_path
                else translate("ui.common.none")
            )
            self._lbl_staged.set_text(
                format_bytes(result.staged_size)
                if result.staging_dir
                else translate("ui.common.none")
            )
            item.cached_staged_size = result.staged_size
            item.cached_staged_entries = result.entries if result.staging_dir else None
            item.cached_file_entries = result.entries
            if result.staging_dir:
                self._start_staging_watcher(result.staging_dir, item)
            else:
                item.cached_archive_entries = result.entries
                self._stop_staging_watcher()
            result_is_staged = result.staging_dir is not None
            if self._rendered_tree != (item, result_is_staged, result.entries):
                self._render_file_tree(item, result.entries, result_is_staged)
            self.config_section.bind_item(item, game_name)

        def _failed(_error: Exception) -> None:
            if _is_current():
                self._row_archived.set_activatable(False)
                self._row_staged.set_activatable(False)
                self._current_archive_path = None
                self._current_staging_dir = None
                self._stop_staging_watcher()
                self._lbl_archived.set_text(translate("ui.common.none"))
                self._lbl_staged.set_text(translate("ui.common.none"))

        self._cancel_task("_file_task")
        self._file_task = run_in_background(_inspect, _apply, _failed)

    def _reset_file_tree_pending(self, *, is_reading_archive: bool) -> None:
        self._tree_header.set_title(translate("ui.mod_details.file_structure_header"))
        self._tree_header.set_subtitle(
            translate("ui.mod_details.reading_archive")
            if is_reading_archive
            else translate("ui.mod_details.archive_contents")
        )
        self._tree_recipe_item = None
        self._tree_saved_exclusions.clear()
        self._tree_pending_exclusions.clear()
        self._tree_excluded_entries = []
        self._tree_selectable = False
        self._applying_file_changes = False
        self._file_quick_row.set_visible(False)
        self._apply_files_row.set_visible(False)
        self._btn_apply_files.set_sensitive(False)
        self.update_files_badge(0)
        self._rendered_tree = None
        self._pending_file_tree = None
        self._populate_file_tree_fn = None
        self._btn_toggle_tree.set_sensitive(False)
        self._clear_file_tree_widget()

    def _render_file_tree(self, item: ModItem, entries: list[str], is_staged: bool) -> None:
        if self._cleaned_up:
            return
        self._tree_header.set_title(
            translate("ui.mod_details.staged_structure")
            if is_staged
            else translate("ui.mod_details.file_structure_header")
        )
        merged_entries, selectable, _ = self._compute_tree_toggle_context(item, entries, is_staged)
        self._update_tree_selection_chrome(merged_entries, is_staged, selectable)
        self._btn_toggle_tree.set_sensitive(bool(merged_entries))
        self._populate_file_tree_fn = lambda paths: self._render_file_tree(item, paths, is_staged)
        if self._rendered_tree == (item, is_staged, entries):
            return
        self._rendered_tree = (item, is_staged, list(entries))
        if self.view_stack.get_visible_child_name() == "files":
            self._materialize_file_tree(item, entries, is_staged)
        else:
            if (
                self._file_widget is not None
                and self._materialized_tree is not None
                and self._materialized_tree[0] is not item
            ):
                self._clear_file_tree_widget()
            self._pending_file_tree = (item, list(entries), is_staged)
            self._tree_expanded = True
            self._btn_toggle_tree.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
            self._btn_toggle_tree.set_tooltip_text(translate("ui.mod_details.collapse_all_folders"))

    def _load_cover_photo(self, item: ModItem, gen: int) -> None:
        """Load cover photo from local cache or network."""
        mod_uid = str(item.mod_uid)
        pic_url = item.picture_url

        request = self._cover.begin(mod_uid)

        def loaded(path: Path | None, texture: Any) -> None:
            if (
                not self._cleaned_up
                and self._rebuild_generation == gen
                and self.current_item is item
                and self._cover.complete(request, texture)
            ):
                self.current_cover_path = path if texture is not None else None

        prev_task = getattr(self, "_cover_task", None)
        if prev_task is not None:
            self._cover_task = None
            cancel = getattr(prev_task, "cancel", None)
            if callable(cancel):
                cancel()
        # Size cover pixels to the active display scale factor: cover_frame is 140px tall
        # (~249x140 logical), so 346x194 at 1x (268 KB) and 512x288 at 2x (589 KB) stay crisp
        # while avoiding unnecessary 4x texture and Vulkan VRAM overhead.
        scale = get_effective_scale_factor(self)
        req_w, req_h = (173, 97) if scale <= 1 else (256, 144)
        self._cover_task = texture_cache.load_cover_async(mod_uid, pic_url, loaded, req_w, req_h)

    @property
    def is_scoping_mode(self) -> bool:
        """Check if parent window is actively in bisection scoping mode."""
        if self._force_scoping_mode is not None:
            return self._force_scoping_mode
        win = self._window
        if win is None:
            root = self.get_root()
            if isinstance(root, Gtk.Window):
                self._window = root
                win = root
        return bool(getattr(win, "_bisection_scoping_game_id", None))

    def refresh_tags(self) -> None:
        """Re-render tags section for current item (e.g. on scoping mode transition)."""
        if self.current_item and self.current_item.mod_uid:
            user_tags = getattr(self.current_item, "user_tags", None) or []
            self._render_tags_section(self.current_item, user_tags)

    def update_tags(self, user_tags: list[dict[str, Any]]) -> None:
        """Selectively update the tags section in-place without triggering full rebuild."""
        if not self.current_item:
            return
        self.current_item.user_tags = user_tags
        self._render_tags_section(self.current_item, user_tags)

    def update_requirements(
        self, reqs_data: tuple[list[dict[str, Any]], list[dict[str, Any]]]
    ) -> None:
        """Selectively update the requirements section in-place without triggering full rebuild."""
        if not self.current_item:
            return
        self.current_item.cached_requirements = reqs_data
        self.reqs_section.update_requirements(reqs_data, self.current_item)
        self.update_reqs_badge(self.reqs_section.reqs_total)

    def refresh_requirements(self) -> None:
        """Clear cached requirements for the current item and update requirements section."""
        if not self.current_item or not self.current_item.mod_uid:
            return
        self.current_item.invalidate_requirements_cache()
        g_name = config.get_active_game_id()
        self.reqs_section.bind_item(self.current_item, g_name)
        self.update_reqs_badge(self.reqs_section.reqs_total)

    def _on_dependencies_updated_event(self, event: DependenciesUpdated) -> None:
        if self._cleaned_up:
            return
        if not event.game_id:
            self._tier_cache.clear()
        else:
            event_domain = get_game_domain(event.game_id)
            stale_keys = [
                key
                for key in self._tier_cache
                if key[0] == event.game_id or get_game_domain(key[0]) == event_domain
            ]
            for key in stale_keys:
                self._tier_cache.pop(key, None)
        if not self.current_item or not self.current_item.mod_uid:
            return
        g_name = config.get_active_game_id()
        if event.game_id and event.game_id != g_name and event.game_id != get_game_domain(g_name):
            return
        # Incoming edges also affect tier, even when the changed mod is not an upstream requirement.
        if self._details_list.get_visible():
            self._refresh_tier(self.current_item, g_name)
        if event.mod_uid is not None:
            cur_mod_uid = str(self.current_item.mod_uid)
            if str(event.mod_uid) != cur_mod_uid:
                # Check if event.mod_uid is an upstream requirement of current item
                affects_current = False
                if self.current_item.cached_requirements:
                    reqs, _ = self.current_item.cached_requirements
                    for r in reqs:
                        ids = {
                            str(r.get("req_mod_uid")),
                            str(r.get("effective_req_uid")),
                            str(r.get("replacement_mod_uid")),
                        }
                        if str(event.mod_uid) in ids:
                            affects_current = True
                            break
                    if not affects_current:
                        return
        self.refresh_requirements()

    def _refresh_tier(self, item: ModItem, game_name: str) -> None:
        self._tier_generation += 1
        self._tier_loading_delay.cancel()
        generation = self._tier_generation
        self._tier_metadata = (item.title, item.categories, item.source)
        if not item.mod_uid:
            self._tier_displayed_for = None
            configure_label_overflow(
                self._lbl_tier, translate("ui.common.unknown"), max_width_chars=28
            )
            return

        mod_uid = str(item.mod_uid)
        tier_key = (game_name, mod_uid)
        tier_cache_key = (
            game_name,
            mod_uid,
            item.title or "",
            item.categories or "",
            item.source or "",
        )

        def _format_tier_label(tier: str | None) -> str:
            match tier:
                case ModTier.ENGINE:
                    return translate("ui.dependency_graph.actions.toasts.status_core_engine")
                case ModTier.UTILITY:
                    return translate("ui.dependency_graph.actions.toasts.status_shared_utility")
                case ModTier.STANDARD:
                    return translate("ui.dependency_graph.actions.toasts.status_regular")
                case _:
                    return translate("ui.common.unknown")

        if tier_cache_key in self._tier_cache:
            self._cancel_task("_tier_task")
            self._tier_displayed_for = tier_key
            configure_label_overflow(
                self._lbl_tier,
                _format_tier_label(self._tier_cache[tier_cache_key]),
                max_width_chars=28,
            )
            return

        if self._tier_displayed_for != tier_key:
            self._tier_displayed_for = None
            configure_label_overflow(self._lbl_tier, "", max_width_chars=28)
            self._tier_loading_delay.start(
                configure_label_overflow,
                self._lbl_tier,
                translate("ui.common.loading"),
                max_width_chars=28,
            )
        summary = {"mod_uid": mod_uid, "title": item.title, "category_name": item.categories}
        manager = self.manager
        pane_ref = weakref.ref(self)

        def _classify() -> str | None:
            return manager.classify_mod_tiers(game_name, local_mods=[summary]).get(mod_uid)

        def _apply(tier: str | None, *, cache_result: bool = True) -> None:
            pane = pane_ref()
            if (
                pane is None
                or pane._cleaned_up
                or pane._tier_generation != generation
                or config.get_active_game_id() != game_name
            ):
                return
            pane._tier_loading_delay.cancel()
            pane._tier_displayed_for = tier_key
            if cache_result and tier is not None:
                if len(pane._tier_cache) >= 256:
                    pane._tier_cache.clear()
                pane._tier_cache[tier_cache_key] = tier
            configure_label_overflow(pane._lbl_tier, _format_tier_label(tier), max_width_chars=28)

        self._cancel_task("_tier_task")
        self._tier_task = run_in_background(
            _classify, _apply, lambda _error: _apply(None, cache_result=False)
        )

    def cleanup(self) -> None:
        """Idempotently clean up handlers, child sections, subscriptions, and watchers."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._cancel_pending_tasks()
        self.metadata_pending_label.close()
        self._tier_loading_delay.cancel()
        self._rebuild_generation += 1
        self._file_generation += 1
        self.current_item = None
        self.current_cover_path = None
        self._current_archive_path = None
        self._current_staging_dir = None
        self._cover.reset()
        self._clear_file_tree_widget()
        self._rendered_tree = None
        self._pending_file_tree = None
        self._populate_file_tree_fn = None
        self._tags_cell_row.set_child(None)
        self._tags_flow = None
        self._tag_chip_pool.clear()
        self._rendered_tags_sig = None
        self._last_desc_text = None
        self._tier_cache.clear()
        self.config_section.bind_item(None, "")
        if hasattr(self.reqs_section, "cleanup"):
            self.reqs_section.cleanup()
        if hasattr(self._desc_preview_view, "cleanup"):
            self._desc_preview_view.cleanup()
        if self._unsub_deps:
            self._unsub_deps()
            self._unsub_deps = None
        self._disconnect_style_manager()
        if hasattr(self, "_staging_watcher"):
            self._staging_watcher.stop_watching()
        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        if self._unmap_handler_id and self.handler_is_connected(self._unmap_handler_id):
            self.disconnect(self._unmap_handler_id)
        self._unmap_handler_id = 0
        if self._destroy_handler_id and self.handler_is_connected(self._destroy_handler_id):
            self.disconnect(self._destroy_handler_id)
        self._destroy_handler_id = 0
        self._window = None
        self.on_collapse = None

    def _render_tags_section(self, item: ModItem | None, user_tags: list[dict[str, Any]]) -> None:
        """Render or update only the Tags section in-place on persistent skeleton."""
        if not item or not item.mod_uid:
            self._tags_total = 0
            self._rendered_tags_sig = None
            self._tags_header.set_subtitle(translate("ui.mod_details.no_tags_assigned"))
            self._btn_manage_tags.set_sensitive(False)
            self._btn_toggle_tags.set_sensitive(False)
            self._tags_cell_list.set_visible(False)
            if self._tags_flow is not None:
                self._detach_tag_chips(self._tags_flow)
            self._tags_cell_row.set_child(None)
            return

        self._tags_box.set_visible(True)
        self._btn_manage_tags.set_sensitive(True)
        from dunamodmanager.gui.components.tag_chip import TagChip

        # Filter troubleshooting tags when outside bisection scoping mode
        if self.is_scoping_mode:
            visible_tags = user_tags
        else:
            visible_tags = [
                t
                for t in user_tags
                if not t.get("is_internal")
                and t.get("tag_id") not in _TS_TAG_IDS
                and not str(t.get("tag_id", "")).startswith("__dmm_")
                and str(t.get("name", "")) not in _TS_TAG_NAMES
            ]

        tag_count = len(visible_tags)
        self._tags_total = tag_count
        sub_text = (
            translate_plural(
                "ui.mod_details.tags_count",
                count=tag_count,
            )
            if tag_count > 0
            else translate("ui.mod_details.no_tags_assigned")
        )
        self._tags_header.set_subtitle(sub_text)

        if tag_count == 0:
            self._rendered_tags_sig = ()
            self._tags_cell_list.set_visible(False)
            self._btn_toggle_tags.set_sensitive(False)
            if self._tags_flow is not None:
                self._detach_tag_chips(self._tags_flow)
            self._tags_cell_row.set_child(None)
        else:
            self._btn_toggle_tags.set_sensitive(True)
            self._tags_cell_list.set_visible(self._tags_expanded)
            self._tags_cell_row.set_title("")
            self._tags_cell_row.remove_css_class("dim-label")

            tag_specs = tuple(
                (
                    str(t.get("name", "")),
                    str(t.get("color", "#3584e4")),
                    str(t.get("description", "") or ""),
                )
                for t in visible_tags
            )
            if (
                self._tags_flow is not None
                and self._tags_cell_row.get_child() is self._tags_flow
                and self._rendered_tags_sig == tag_specs
            ):
                return

            if self._tags_flow is None:
                self._tags_flow = CompactWrapBox(spacing=6)
                self._tags_flow.set_margin_top(6)
                self._tags_flow.set_margin_bottom(6)
                self._tags_flow.set_margin_start(4)
                self._tags_flow.set_margin_end(4)

            if self._tags_cell_row.get_child() is not self._tags_flow:
                self._tags_cell_row.set_child(self._tags_flow)

            # Reuse pooled TagChip instances in-place rather than destroying/recreating widgets.
            self._detach_tag_chips(self._tags_flow)
            for idx, (nm, col, dsc) in enumerate(tag_specs):
                if idx < len(self._tag_chip_pool):
                    chip = self._tag_chip_pool[idx]
                    chip.configure(nm, col, dsc)
                else:
                    chip = TagChip(tag_name=nm, color=col, description=dsc)
                    chip.label.set_ellipsize(Pango.EllipsizeMode.END)
                    if len(self._tag_chip_pool) < 32:
                        self._tag_chip_pool.append(chip)
                self._tags_flow.append(chip)
            self._rendered_tags_sig = tag_specs

    @staticmethod
    def _detach_tag_chips(flow: CompactWrapBox) -> None:
        while (child := flow.get_first_child()) is not None:
            child.unparent()

    def _rebuild_details(self, item: ModItem | None, force_rebuild: bool = False) -> None:
        """Populate persistent skeleton rows and file tree for given item."""
        self._rebuild_generation += 1
        gen = self._rebuild_generation

        if item is None:
            return

        self._load_cover_photo(item, gen)

        # 1. Categories
        configure_label_overflow(
            self._lbl_categories,
            item.categories or "Unknown",
            kind=TextKind.TITLE,
            max_width_chars=28,
        )

        # 2. Downloaded date
        configure_label_overflow(
            self._lbl_downloaded,
            format_iso_time(item.active_download_date),
            kind=TextKind.TITLE,
            max_width_chars=28,
        )

        # 3. Last Update date
        configure_label_overflow(
            self._lbl_updated,
            format_iso_time(item.update_date),
            kind=TextKind.TITLE,
            max_width_chars=28,
        )

        # 4. Sizes & Action Buttons
        self.update_status_and_sizes(item)

        # 5. Tags
        g_name = config.get_active_game_id()
        user_tags = getattr(item, "user_tags", None)
        if user_tags is None:
            mod_uid = str(item.mod_uid)

            def _load_tags():
                return self.manager.get_tags_for_mod(g_name, mod_uid, include_internal=True)

            def _apply_tags(tags):
                if (
                    not self._cleaned_up
                    and self.current_item is item
                    and self._rebuild_generation == gen
                ):
                    item.user_tags = tags
                    self._render_tags_section(item, tags)

            self._cancel_task("_tags_task")
            self._tags_task = run_in_background(_load_tags, _apply_tags)
        self._render_tags_section(item, user_tags or [])

        # 5b. Description excerpt (skip reparsing/re-rendering identical text)
        desc_text = (item.description or "").strip()
        if desc_text:
            rendered_desc = extract_description_summary(desc_text)
            self._btn_read_full.set_sensitive(True)
        else:
            rendered_desc = translate("ui.mod_details.no_description")
            self._btn_read_full.set_sensitive(False)
        if force_rebuild or self._last_desc_text != rendered_desc:
            self._desc_preview_view.set_rich_text(rendered_desc)
            self._last_desc_text = rendered_desc

        # 6. Requirements section (Dynamic status evaluation)
        self.reqs_section.bind_item(item, g_name)
        self.update_reqs_badge(self.reqs_section.reqs_total)
        self._refresh_tier(item, g_name)


__all__ = ["ModDetailsPane"]
