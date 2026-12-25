"""Interactive deployment recipe editor window for folder mappings and live preview."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, cast

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.fomod import FOMODFileInstall
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate, translate_markup, translate_plural
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.archive_transforms import build_transform_rule_from_recipe
from dunamodmanager.core.plugins.models import ArchiveTransformRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.archive_transform_service import sanitize_path_token
from dunamodmanager.core.services.recipe_plan import (
    InvalidFolderMappingError,
    RecipeValidationError,
    normalize_rel_path,
    validate_folder_mappings,
)
from dunamodmanager.core.services.staging_recipe_service import (
    RecipeEditorScanResult,
    StagingRecipeService,
    build_effective_mappings,
)
from dunamodmanager.core.staging import get_mod_staging_dir
from dunamodmanager.core.utils.fs import compute_file_sha256
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.controllers.base import run_in_background
from dunamodmanager.gui.file_icons import get_file_icon_name
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import safe_markup_escape, sanitize_display_text
from dunamodmanager.gui.utils.paned_touch import configure_touch_safe_paned
from dunamodmanager.gui.utils.scroll_touch import (
    configure_nested_touch_scroll,
    configure_touch_friendly_nested_scroller,
)
from dunamodmanager.gui.utils.text_overflow import (
    TextKind,
    configure_action_row_overflow,
    configure_combo_row_overflow,
    configure_label_overflow,
)
from dunamodmanager.gui.utils.window_sizing import set_clamped_default_size

logger = logging.getLogger(__name__)

_PREVIEW_INITIAL_LIMIT = 50
_SOURCE_ROW_HEIGHT = 42
_SOURCE_LIST_MAX_HEIGHT = 260
_build_effective_mappings = build_effective_mappings


@dataclass(frozen=True, slots=True)
class _SourcePickerEntry:
    """Display metadata for a selectable file or folder inside the source picker."""

    path: str
    is_dir: bool
    depth: int
    file_count: int = 0
    is_canonical_dir: bool = False


class RecipeEditorDialog(Adw.Window):
    """
    Interactive deployment recipe editor window enabling:
    - Multi-category variant option selection
    - Custom file and folder mappings to target game directories with optional subfolder wrapping
    - Live simulated deployment preview showing deployable, ignored, and dropped files
    - Safe recipe persistence and immediate deployment
    """

    def __init__(
        self,
        parent: Gtk.Window,
        manager: Any,
        game_name: str,
        mod_item: Any,
        on_applied_callback: Callable[[StagingRecipe], None]
        | Callable[[StagingRecipe, bool], None]
        | None = None,
        on_cancel_callback: Callable[[], None] | None = None,
        default_profile_specific: bool = False,
    ) -> None:
        super().__init__(transient_for=parent, modal=True)
        self.manager = manager
        self.game_name = game_name
        self.mod_item = mod_item
        self.on_applied_callback = on_applied_callback
        self.on_cancel_callback = on_cancel_callback
        self._default_profile_specific = bool(default_profile_specific)

        title_str = translate("ui.recipe_editor.title", title=mod_item.title)
        self.set_title(title_str)
        set_clamped_default_size(self, 980, 700, parent=parent)
        bind_escape_to_close(self)

        self._is_destroyed: bool = False
        self._allow_close: bool = False
        self.connect("destroy", self._on_dialog_destroyed)
        self.connect("close-request", self._on_close_request)

        self.game_domain: str = get_game_domain(game_name)
        self.active_profile_id: str = ""
        self.active_profile_name: str = translate("ui.recipe_editor.default_profile_name")
        act_file = (
            getattr(mod_item, "active_file_name", None) or getattr(mod_item, "file_name", "") or ""
        )
        self.staging_dir: Path = get_mod_staging_dir(
            game_name, mod_item.mod_uid, mod_item.title, file_name=act_file
        )
        self._existing_recipe: StagingRecipe | None = None
        self._source_archive_hash: str | None = None
        self._fomod_installs: list[FOMODFileInstall] | None = None
        self._folder_mappings: dict[str, str] = {}
        self._clean_unselected: bool = False
        self._is_profile_specific: bool = False
        self._root_variants: list[str] = []
        self._selected_root_variant: str = ""
        self._variant_combo: Adw.ComboRow | None = None
        self._auto_transform_row: Adw.ActionRow | None = None
        self._all_staged_files: list[str] = []
        self._all_staged_dirs: list[str] = []
        self._all_staged_dirs_set: set[str] = set()
        self._discovered_categories: dict[str, list[str]] = {}
        self._all_top_level_subdirs: set[str] = set()
        self._category_selections: dict[str, str] = {}
        self._category_targets: dict[str, str] = {}
        self._suggested_targets: list[str] = []
        self._subfolder_preferred_targets: set[str] = set()
        self._validation_error: str | None = None
        self._initial_snapshot: tuple[Any, ...] | None = None

        # Target creator state
        self._selected_source_item: str | None = None
        self._source_items_list: list[str] = []
        self._all_source_entries: list[_SourcePickerEntry] = []
        self._visible_source_entries: list[_SourcePickerEntry] = []
        self._has_hidden_canonical_dirs: bool = False
        self._wrap_user_overridden: bool = False
        self._subfolder_user_edited: bool = False
        self._updating_target_controls: bool = False

        # Preview state
        self._preview_show_all: bool = False
        self._last_plan_source_to_dest: dict[str, str] = {}
        self._last_plan_dropped_files: list[str] = []

        # UI dynamic containers
        self._mapping_rows: list[Adw.ActionRow] = []
        self._preview_rows: list[Adw.ActionRow] = []
        self._dropped_rows: list[Adw.ActionRow] = []
        self._categories_group: Adw.PreferencesGroup | None = None
        self._category_combos: dict[str, Adw.ComboRow] = {}
        self._clean_switch_parent: Adw.PreferencesGroup | None = None

        self._build_ui()
        run_in_background(self._bg_scan, self._on_scan_success, self._on_scan_error)

    def _on_dialog_destroyed(self, _widget: Any = None) -> None:
        """Teardown guard: prevent late background callbacks from touching destroyed widgets."""
        self._is_destroyed = True

    def _bg_scan(self) -> RecipeEditorScanResult:
        """Background worker: scan staging directory and resolve existing recipe/archive."""
        act_file = (
            getattr(self.mod_item, "active_file_name", None)
            or getattr(self.mod_item, "file_name", "")
            or ""
        )
        return StagingRecipeService.inspect_mod_for_recipe_editor(
            self.manager,
            self.game_name,
            self.game_domain,
            str(self.mod_item.mod_uid),
            str(getattr(self.mod_item, "title", "")),
            str(act_file),
            self.staging_dir,
            default_profile_specific=self._default_profile_specific,
            default_profile_name=translate("ui.recipe_editor.default_profile_name"),
        )

    def _on_scan_success(self, result: RecipeEditorScanResult) -> None:
        """Handle background scan completion on the main GTK thread."""
        if getattr(self, "_is_destroyed", False):
            return

        self.active_profile_id = result.active_profile_id
        self.active_profile_name = result.active_profile_name
        self._existing_recipe = result.existing_recipe
        self._source_archive_hash = result.source_archive_hash
        self._fomod_installs = result.fomod_installs
        self._folder_mappings = dict(result.folder_mappings)
        self._clean_unselected = result.clean_unselected
        self._is_profile_specific = result.is_profile_specific
        self._root_variants = list(result.root_variants)
        self._selected_root_variant = result.selected_root_variant
        self._all_staged_files = list(result.all_staged_files)
        self._all_staged_dirs = list(result.all_staged_dirs)
        self._all_staged_dirs_set = set(result.all_staged_dirs)
        self._discovered_categories = dict(result.discovered_categories)
        self._all_top_level_subdirs = set(result.all_top_level_subdirs)
        self._category_selections = dict(result.category_selections)
        self._category_targets = dict(result.category_targets)
        self._suggested_targets = list(result.suggested_targets)
        self._subfolder_preferred_targets = set(result.subfolder_preferred_targets)

        self._populate_editor_ui()
        self._initial_snapshot = self._current_state_snapshot()
        self._main_stack.set_visible_child_name("editor")
        self._update_preview()

    def _on_scan_error(self, err: Exception) -> None:
        """Handle background scan failure."""
        if getattr(self, "_is_destroyed", False):
            return
        logger.error(
            "Failed scanning staging/archive for mod %s: %s",
            self.mod_item.title,
            err,
            exc_info=True,
        )
        self._scan_error_label.set_text(str(err))
        self._main_stack.set_visible_child_name("error")

    def _current_state_snapshot(self) -> tuple[Any, ...]:
        """Return an immutable snapshot of editable recipe state for dirty tracking."""
        return (
            self._selected_root_variant,
            tuple(sorted(self._folder_mappings.items())),
            tuple(sorted(self._category_selections.items())),
            bool(self._profile_switch.get_active()),
            bool(self._clean_unselected),
        )

    def _is_dirty(self) -> bool:
        """Return True if the user has modified any recipe control since loading."""
        if self._initial_snapshot is None:
            return False
        return self._current_state_snapshot() != self._initial_snapshot

    def _populate_editor_ui(self) -> None:
        """Populate UI controls after scan results are available."""
        # 1. Update Overview Group rows
        if self._auto_transform_row is not None:
            self._overview_group.remove(self._auto_transform_row)
            self._auto_transform_row = None
        if self._variant_combo is not None:
            self._overview_group.remove(self._variant_combo)
            self._variant_combo = None
        self._overview_group.remove(self._profile_switch)
        if self._clean_switch_parent is not None:
            self._clean_switch_parent.remove(self._clean_switch)
            self._clean_switch_parent = None

        if self._existing_recipe and self._existing_recipe.is_auto_transformed:
            notice_row = Adw.ActionRow()
            notice_row.set_title_lines(2)
            notice_row.set_subtitle_lines(3)
            notice_row.set_title(
                safe_markup_escape(translate("ui.recipe_editor.auto_transform_notice"))
            )
            notice_row.set_subtitle(
                safe_markup_escape(translate("ui.recipe_editor.auto_transform_notice_subtitle"))
            )
            info_icon = icons.create_symbolic_icon(icons.INFORMATION, ["accent"])
            info_icon.set_valign(Gtk.Align.CENTER)
            notice_row.add_prefix(info_icon)
            self._overview_group.add(notice_row)
            self._auto_transform_row = notice_row

        if self._root_variants:
            self._variant_combo = Adw.ComboRow()
            configure_combo_row_overflow(self._variant_combo, kind=TextKind.IDENTIFIER)
            self._variant_combo.set_title(
                safe_markup_escape(
                    translate(
                        "ui.recipe_editor.active_variant", default="Active Variant (Elevation)"
                    )
                )
            )
            self._variant_combo.set_subtitle(
                safe_markup_escape(
                    translate(
                        "ui.recipe_editor.active_variant_subtitle",
                        default="Elevate selected variant folder to mod root",
                    )
                )
            )
            combo_items = [
                translate("ui.recipe_editor.default_variant", default="Default / Root")
            ] + self._root_variants
            model = Gtk.StringList.new(combo_items)
            self._variant_combo.set_model(model)
            sel_idx = 0
            if self._selected_root_variant in self._root_variants:
                sel_idx = self._root_variants.index(self._selected_root_variant) + 1
            self._variant_combo.set_selected(sel_idx)
            self._variant_combo.connect("notify::selected", self._on_root_variant_changed)
            self._overview_group.add(self._variant_combo)

        self._profile_switch.set_subtitle(
            safe_markup_escape(
                translate(
                    "ui.recipe_editor.profile_isolation_subtitle",
                    profile=self.active_profile_name,
                )
            )
        )
        self._profile_switch.set_active(self._is_profile_specific)
        self._overview_group.add(self._profile_switch)

        self._clean_switch.set_active(self._clean_unselected)

        # 2. Update Categories Group
        self._left_page.remove(self._mappings_group)
        self._left_page.remove(self._active_mappings_group)
        if self._categories_group is not None:
            self._left_page.remove(self._categories_group)
            self._categories_group = None
            self._category_combos.clear()

        if self._discovered_categories:
            self._categories_group = Adw.PreferencesGroup()
            self._categories_group.set_title(
                safe_markup_escape(translate("ui.recipe_editor.categories_group"))
            )
            self._categories_group.set_description(
                safe_markup_escape(translate("ui.recipe_editor.categories_desc"))
            )
            self._categories_group.add(self._clean_switch)
            self._clean_switch_parent = self._categories_group

            for cat_name, sub_dirs in sorted(self._discovered_categories.items()):
                cat_row = Adw.ComboRow()
                configure_combo_row_overflow(cat_row, kind=TextKind.IDENTIFIER)
                cat_row.set_title(safe_markup_escape(cat_name))
                opts = [translate("ui.recipe_editor.category_choice_none")] + sub_dirs
                model = Gtk.StringList.new(opts)
                cat_row.set_model(model)

                cur_sel = self._category_selections.get(cat_name, "None")
                sel_idx = (sub_dirs.index(cur_sel) + 1) if cur_sel in sub_dirs else 0
                cat_row.set_selected(sel_idx)

                cat_row.connect(
                    "notify::selected", self._on_category_choice_changed, cat_name, sub_dirs
                )
                self._category_combos[cat_name] = cat_row
                self._categories_group.add(cat_row)

                cur_tgt = self._category_targets.get(cat_name, "")
                if cur_tgt:
                    tgt_lbl = translate("ui.recipe_editor.target_game_folder", path=cur_tgt)
                    cat_row.set_subtitle(safe_markup_escape(tgt_lbl))

            self._left_page.add(self._categories_group)
        elif self._all_top_level_subdirs:
            self._overview_group.add(self._clean_switch)
            self._clean_switch_parent = self._overview_group

        self._left_page.add(self._mappings_group)
        self._left_page.add(self._active_mappings_group)

        # 3. Update Mapping creator source and target items
        self._populate_source_items()
        target_labels = list(self._suggested_targets) + [
            translate("ui.recipe_editor.game_root_target")
        ]
        self._updating_target_controls = True
        try:
            tgt_model = Gtk.StringList.new(target_labels)
            self._target_combo.set_model(tgt_model)
            self._target_combo.set_selected(0)
        finally:
            self._updating_target_controls = False
        self._sync_target_subfolder_defaults(reset_override=True)
        self._update_candidate_mapping_state()

        # 4. Rebuild active mappings list
        self._rebuild_active_mappings_group()

    def _compute_canonical_dir_set(self) -> set[str]:
        """Return lowercase directory paths that are exact targets or strict target ancestors."""
        canonical: set[str] = set()
        for target in self._suggested_targets:
            clean = target.strip("/")
            if not clean:
                continue
            parts = PurePosixPath(clean).parts
            for i in range(1, len(parts) + 1):
                canonical.add("/".join(parts[:i]).lower())
        return canonical

    def _populate_source_items(self) -> None:
        """Build structured source item entries with file/folder metadata and filter them."""
        file_counts: dict[str, int] = {}
        for f_path in self._all_staged_files:
            parent = PurePosixPath(f_path).parent
            while parent.as_posix() not in ("", "."):
                p_str = parent.as_posix()
                file_counts[p_str] = file_counts.get(p_str, 0) + 1
                parent = parent.parent

        canonical_dirs = self._compute_canonical_dir_set()
        entries: list[_SourcePickerEntry] = []

        # Build depth-first tree ordering: folders before files at each level
        all_paths_info: list[tuple[str, bool]] = [(d, True) for d in self._all_staged_dirs] + [
            (f, False) for f in self._all_staged_files
        ]

        def _sort_key(item: tuple[str, bool]) -> tuple[tuple[int, str], ...]:
            path_str, is_dir = item
            parts = PurePosixPath(path_str).parts
            key_parts: list[tuple[int, str]] = []
            for idx, part in enumerate(parts):
                is_leaf_file = (idx == len(parts) - 1) and not is_dir
                key_parts.append((1 if is_leaf_file else 0, part.lower()))
            return tuple(key_parts)

        all_paths_info.sort(key=_sort_key)

        for path_str, is_dir in all_paths_info:
            depth = len(PurePosixPath(path_str).parts) - 1
            is_canonical = is_dir and (path_str.lower() in canonical_dirs)
            entries.append(
                _SourcePickerEntry(
                    path=path_str,
                    is_dir=is_dir,
                    depth=depth,
                    file_count=file_counts.get(path_str, 0) if is_dir else 0,
                    is_canonical_dir=is_canonical,
                )
            )

        self._all_source_entries = entries
        self._source_items_list = [e.path for e in entries]
        self._has_hidden_canonical_dirs = any(e.is_canonical_dir for e in entries) and any(
            not e.is_canonical_dir for e in entries
        )
        self._show_standard_dirs_check.set_visible(self._has_hidden_canonical_dirs)
        self._refresh_source_picker_model()

    def _refresh_source_picker_model(self) -> None:
        """Filter source entries by search text and standard-folder toggle, then update ListView."""
        query = self._source_search_entry.get_text().strip().lower()
        show_standard = self._show_standard_dirs_check.get_active() or not (
            self._has_hidden_canonical_dirs
        )

        visible: list[_SourcePickerEntry] = []
        hidden_canonical_paths: set[str] = set()
        if not show_standard and not query:
            for e in self._all_source_entries:
                if e.is_canonical_dir:
                    hidden_canonical_paths.add(e.path)

        for entry in self._all_source_entries:
            if query:
                if query not in entry.path.lower():
                    continue
                visible.append(entry)
            else:
                if entry.path in hidden_canonical_paths:
                    continue
                # Compute visible indentation depth excluding hidden canonical ancestors
                vis_depth = 0
                parent = PurePosixPath(entry.path).parent
                while parent.as_posix() not in ("", "."):
                    if parent.as_posix() not in hidden_canonical_paths:
                        vis_depth += 1
                    parent = parent.parent
                visible.append(
                    _SourcePickerEntry(
                        path=entry.path,
                        is_dir=entry.is_dir,
                        depth=vis_depth,
                        file_count=entry.file_count,
                        is_canonical_dir=entry.is_canonical_dir,
                    )
                )

        self._visible_source_entries = visible

        if not visible:
            self._source_empty_label.set_visible(True)
            self._source_list_scroll.set_visible(False)
            self._source_string_list.splice(0, self._source_string_list.get_n_items(), [])
            return

        self._source_empty_label.set_visible(False)
        self._source_list_scroll.set_visible(True)
        self._source_string_list.splice(
            0,
            self._source_string_list.get_n_items(),
            [e.path for e in visible],
        )

        target_height = min(max(len(visible), 1) * _SOURCE_ROW_HEIGHT, _SOURCE_LIST_MAX_HEIGHT)
        self._source_list_scroll.set_min_content_height(target_height)
        self._source_list_scroll.set_max_content_height(_SOURCE_LIST_MAX_HEIGHT)

    def _is_mod_currently_enabled(self) -> bool:
        """Return True if the active mod variant is currently deployed or active as a tool."""
        item = getattr(self, "mod_item", None)
        if item is None:
            return False
        status = getattr(item, "active_status", None)
        if status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL):
            return True
        act_file = getattr(item, "active_file_name", None) or getattr(item, "file_name", "") or ""
        if act_file and hasattr(item, "get_file_status"):
            return item.get_file_status(act_file) in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
        return False

    def _sync_save_button_labels(self) -> None:
        """Align save button text with whether saving will refresh an enabled deployment."""
        if self._is_mod_currently_enabled():
            self._btn_save_recipe.set_label(translate("ui.recipe_editor.save_and_refresh_button"))
        else:
            self._btn_save_recipe.set_label(translate("ui.recipe_editor.save_recipe_button"))

    def _build_ui(self) -> None:
        """Construct the split-layout UI with left configuration, right preview, and footer bar."""
        # Top Header Bar (clean title + window close button)
        header_bar = Adw.HeaderBar()
        header_bar.set_show_end_title_buttons(True)
        self.set_title(translate("ui.recipe_editor.title", title=self.mod_item.title))

        # Bottom Action Bar (Cancel on left, Save Recipe Only + Save & Deploy Mod on far right)
        action_bar = Gtk.ActionBar()

        btn_cancel = Gtk.Button(label=translate("ui.recipe_editor.cancel_button"))
        btn_cancel.connect("clicked", self._on_cancel)
        action_bar.pack_start(btn_cancel)

        self._btn_save_as_transform = Gtk.Button(
            label=translate("ui.recipe_editor.save_as_transform_btn")
        )
        self._btn_save_as_transform.set_tooltip_text(
            translate("ui.recipe_editor.save_as_transform_tooltip")
        )
        self._btn_save_as_transform.set_sensitive(False)
        self._btn_save_as_transform.connect("clicked", lambda _b: self._on_save_as_transform())
        action_bar.pack_start(self._btn_save_as_transform)

        self._btn_save_and_deploy = Gtk.Button(
            label=translate("ui.recipe_editor.save_and_deploy_button", default="Save & Deploy Mod")
        )
        self._btn_save_and_deploy.add_css_class("suggested-action")
        self._btn_save_and_deploy.set_sensitive(False)
        self._btn_save_and_deploy.connect("clicked", lambda _b: self._on_apply(deploy=True))
        action_bar.pack_end(self._btn_save_and_deploy)

        self._btn_save_recipe = Gtk.Button(
            label=translate(
                "ui.recipe_editor.save_and_refresh_button"
                if self._is_mod_currently_enabled()
                else "ui.recipe_editor.save_recipe_button"
            )
        )
        self._btn_save_recipe.set_sensitive(False)
        self._btn_save_recipe.connect("clicked", lambda _b: self._on_apply(deploy=False))
        action_bar.pack_end(self._btn_save_recipe)

        # Toolbar View wrapping HeaderBar + Content Stack + Bottom ActionBar
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(header_bar)
        toolbar_view.add_bottom_bar(action_bar)

        # Main Stack (loading, error, editor)
        self._main_stack = Gtk.Stack()
        self._main_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        # Loading view
        loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        loading_box.set_valign(Gtk.Align.CENTER)
        loading_box.set_halign(Gtk.Align.CENTER)
        loading_box.set_vexpand(True)
        loading_spinner = Gtk.Spinner()
        loading_spinner.start()
        loading_spinner.set_size_request(32, 32)
        loading_label = Gtk.Label(label=translate("ui.recipe_editor.loading_staging"))
        loading_label.add_css_class("dim-label")
        loading_box.append(loading_spinner)
        loading_box.append(loading_label)
        self._main_stack.add_named(loading_box, "loading")

        # Error view
        error_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        error_box.set_valign(Gtk.Align.CENTER)
        error_box.set_halign(Gtk.Align.CENTER)
        error_box.set_vexpand(True)
        error_icon = icons.create_symbolic_icon(icons.ERROR, ["error"])
        error_title = Gtk.Label()
        error_title.set_markup(
            f"<b>{safe_markup_escape(translate('ui.recipe_editor.scan_error_title'))}</b>"
        )
        self._scan_error_label = Gtk.Label()
        self._scan_error_label.add_css_class("dim-label")
        self._scan_error_label.set_wrap(True)
        error_box.append(error_icon)
        error_box.append(error_title)
        error_box.append(self._scan_error_label)
        self._main_stack.add_named(error_box, "error")

        # Split Paned Container
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        configure_touch_safe_paned(paned)
        paned.set_position(520)
        paned.set_shrink_start_child(True)
        paned.set_shrink_end_child(True)
        paned.set_hexpand(True)
        paned.set_vexpand(True)

        # LEFT PANE: Configuration & Mapping Builder
        # Adw.PreferencesPage owns its own internal Gtk.ScrolledWindow; avoid wrapping
        # it in an extra ScrolledWindow and yield touch drags to nested scrollers.
        self._left_page = Adw.PreferencesPage()
        self._left_page.set_hexpand(True)
        self._left_page.set_vexpand(True)
        configure_nested_touch_scroll(self._left_page)

        # Group 1: Mod Overview & Profile Isolation
        self._overview_group = Adw.PreferencesGroup()
        self._overview_group.set_title(
            safe_markup_escape(translate("ui.recipe_editor.mod_info_group"))
        )
        self._overview_group.set_description(
            safe_markup_escape(translate("ui.recipe_editor.subtitle"))
        )

        self._profile_switch = Adw.SwitchRow()
        self._profile_switch.set_title(
            safe_markup_escape(translate("ui.recipe_editor.profile_isolation"))
        )
        self._profile_switch.set_subtitle(
            safe_markup_escape(
                translate(
                    "ui.recipe_editor.profile_isolation_subtitle",
                    profile=self.active_profile_name,
                )
            )
        )
        self._profile_switch.set_active(self._is_profile_specific)
        self._profile_switch.connect("notify::active", self._on_profile_switch_toggled)
        self._overview_group.add(self._profile_switch)

        # Clean unselected variants switch (attached only when variants/categories exist)
        self._clean_switch = Adw.SwitchRow()
        self._clean_switch.set_title(
            safe_markup_escape(translate("ui.recipe_editor.clean_unselected"))
        )
        self._clean_switch.set_subtitle(
            safe_markup_escape(translate("ui.recipe_editor.clean_unselected_subtitle"))
        )
        self._clean_switch.set_active(self._clean_unselected)
        self._clean_switch.connect("notify::active", self._on_clean_switch_toggled)

        self._left_page.add(self._overview_group)

        # Group 3: Custom File & Folder Mappings
        self._mappings_group = Adw.PreferencesGroup()
        self._mappings_group.set_title(
            safe_markup_escape(translate("ui.recipe_editor.custom_mappings_group"))
        )
        self._mappings_group.set_description(
            safe_markup_escape(translate("ui.recipe_editor.custom_mappings_desc"))
        )
        self._build_mapping_creator(self._mappings_group)
        self._left_page.add(self._mappings_group)

        # Group 4: Active Mappings List
        self._active_mappings_group = Adw.PreferencesGroup()
        self._rebuild_active_mappings_group()
        self._left_page.add(self._active_mappings_group)

        paned.set_start_child(self._left_page)

        # RIGHT PANE: Live Deployment Preview
        right_page = Adw.PreferencesPage()
        right_page.set_hexpand(True)
        right_page.set_vexpand(True)
        configure_nested_touch_scroll(right_page)

        # Status Banner Group
        self._preview_status_group = Adw.PreferencesGroup()
        self._preview_status_group.set_title(
            safe_markup_escape(translate("ui.recipe_editor.preview_group"))
        )

        self._status_row = Adw.ActionRow()
        self._status_row.set_title_lines(2)
        self._status_row.set_subtitle_lines(3)
        self._status_icon = icons.create_symbolic_icon(icons.WARNING, ["warning"])
        self._status_row.add_prefix(self._status_icon)
        self._preview_status_group.add(self._status_row)
        right_page.add(self._preview_status_group)

        # Resulting Deployed Files Group
        self._files_preview_group = Adw.PreferencesGroup()
        self._files_preview_group.set_title(
            safe_markup_escape(translate("ui.recipe_editor.preview_group"))
        )
        right_page.add(self._files_preview_group)

        # Dropped / Excluded Files Group (shown only when files are excluded/dropped)
        self._dropped_preview_group = Adw.PreferencesGroup()
        self._dropped_expander = Adw.ExpanderRow()
        self._dropped_expander.set_title(
            safe_markup_escape(translate("ui.recipe_editor.preview_dropped_group", count=0))
        )
        self._dropped_preview_group.add(self._dropped_expander)
        self._dropped_preview_group.set_visible(False)
        right_page.add(self._dropped_preview_group)

        paned.set_end_child(right_page)

        self._main_stack.add_named(paned, "editor")
        self._main_stack.set_visible_child_name("loading")

        toolbar_view.set_content(self._main_stack)
        self.set_content(toolbar_view)

    def _build_mapping_creator(self, group: Adw.PreferencesGroup) -> None:
        """Build controls allowing the user to map any staged file or folder to a game directory."""
        # 1. Source Item Expander with searchable, icon-differentiated ListView
        self._source_expander = Adw.ExpanderRow()
        self._source_expander.set_title_lines(1)
        self._source_expander.set_subtitle_lines(2)
        self._source_expander.set_title(
            safe_markup_escape(translate("ui.recipe_editor.source_item_label"))
        )
        self._source_expander.set_subtitle(
            safe_markup_escape(translate("ui.recipe_editor.source_item_select_hint"))
        )
        self._source_selected_icon = icons.create_symbolic_icon(icons.FOLDER, ["dim-label"])
        self._source_selected_icon.set_valign(Gtk.Align.CENTER)
        self._source_expander.add_prefix(self._source_selected_icon)

        # Filter + Standard-dirs toggle row inside expander
        filter_row = Gtk.ListBoxRow(activatable=False, selectable=False)
        filter_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        filter_box.set_margin_start(12)
        filter_box.set_margin_end(12)
        filter_box.set_margin_top(8)
        filter_box.set_margin_bottom(6)

        self._source_search_entry = Gtk.SearchEntry()
        self._source_search_entry.set_placeholder_text(
            translate("ui.recipe_editor.source_filter_placeholder")
        )
        self._source_search_entry.set_hexpand(True)
        self._source_search_entry.connect("search-changed", self._on_source_filter_changed)
        filter_box.append(self._source_search_entry)

        self._show_standard_dirs_check = Gtk.CheckButton(
            label=translate("ui.recipe_editor.show_standard_folders")
        )
        self._show_standard_dirs_check.set_active(False)
        self._show_standard_dirs_check.set_visible(False)
        self._show_standard_dirs_check.connect("toggled", self._on_source_filter_changed)
        filter_box.append(self._show_standard_dirs_check)

        filter_row.set_child(filter_box)
        self._source_expander.add_row(filter_row)

        # Virtualized source list row inside expander
        list_row = Gtk.ListBoxRow(activatable=False, selectable=False)
        list_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        self._source_empty_label = Gtk.Label(label=translate("ui.recipe_editor.source_empty"))
        self._source_empty_label.add_css_class("dim-label")
        self._source_empty_label.set_margin_top(12)
        self._source_empty_label.set_margin_bottom(12)
        self._source_empty_label.set_visible(False)
        list_container.append(self._source_empty_label)

        self._source_string_list = Gtk.StringList.new([])
        self._source_selection = Gtk.NoSelection(model=self._source_string_list)
        source_factory = Gtk.SignalListItemFactory()
        source_factory.connect("setup", self._on_source_cell_setup)
        source_factory.connect("bind", self._on_source_cell_bind)
        source_factory.connect("unbind", self._on_source_cell_unbind)

        self._source_list_view = Gtk.ListView(model=self._source_selection, factory=source_factory)
        self._source_list_view.set_single_click_activate(True)
        self._source_list_view.connect("activate", self._on_source_list_activated)

        self._source_list_scroll = Gtk.ScrolledWindow()
        self._source_list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._source_list_scroll.set_min_content_height(_SOURCE_ROW_HEIGHT)
        self._source_list_scroll.set_max_content_height(_SOURCE_LIST_MAX_HEIGHT)
        configure_touch_friendly_nested_scroller(self._source_list_scroll)
        self._source_list_scroll.set_child(self._source_list_view)
        list_container.append(self._source_list_scroll)

        list_row.set_child(list_container)
        self._source_expander.add_row(list_row)
        group.add(self._source_expander)

        # 2. Target Game Directory Selector (no duplicated subtitle)
        self._target_combo = Adw.ComboRow()
        configure_combo_row_overflow(self._target_combo, kind=TextKind.IDENTIFIER)
        self._target_combo.set_subtitle_lines(2)
        self._target_combo.set_title(
            safe_markup_escape(translate("ui.recipe_editor.target_folder_label"))
        )
        self._target_combo.connect("notify::selected", self._on_target_combo_changed)
        group.add(self._target_combo)

        # 3. Option (A): Wrap in subfolder toggle + editable subfolder path entry
        self._wrap_subfolder_switch = Adw.SwitchRow()
        self._wrap_subfolder_switch.set_title(
            safe_markup_escape(translate("ui.recipe_editor.wrap_subfolder_label"))
        )
        self._wrap_subfolder_switch.set_subtitle(
            safe_markup_escape(translate("ui.recipe_editor.wrap_subfolder_subtitle"))
        )
        self._wrap_subfolder_switch.set_active(False)
        self._wrap_subfolder_switch.connect("notify::active", self._on_wrap_subfolder_toggled)
        group.add(self._wrap_subfolder_switch)

        self._subfolder_entry = Adw.EntryRow()
        self._subfolder_entry.set_title(
            safe_markup_escape(translate("ui.recipe_editor.subfolder_name_label"))
        )
        self._subfolder_entry.set_visible(False)
        self._subfolder_entry.connect("changed", self._on_subfolder_entry_changed)
        group.add(self._subfolder_entry)

        # 4. Resolved destination preview / inline validation feedback + Add Mapping button
        add_btn_row = Gtk.ListBoxRow()
        add_btn_row.set_selectable(False)
        add_btn_row.set_activatable(False)
        btn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        btn_box.set_margin_start(12)
        btn_box.set_margin_end(12)
        btn_box.set_margin_top(6)
        btn_box.set_margin_bottom(8)

        self._candidate_hint_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._candidate_hint_box.set_visible(False)
        self._candidate_hint_icon = icons.create_symbolic_icon(icons.WARNING, ["warning"])
        self._candidate_hint_icon.set_valign(Gtk.Align.CENTER)
        self._candidate_hint_label = Gtk.Label(xalign=0.0)
        self._candidate_hint_label.add_css_class("caption")
        self._candidate_hint_label.set_wrap(True)
        self._candidate_hint_label.set_hexpand(True)
        self._candidate_hint_box.append(self._candidate_hint_icon)
        self._candidate_hint_box.append(self._candidate_hint_label)
        btn_box.append(self._candidate_hint_box)

        self._btn_add_mapping = Gtk.Button(label=translate("ui.recipe_editor.add_mapping"))
        self._btn_add_mapping.set_hexpand(True)
        self._btn_add_mapping.set_sensitive(False)
        self._btn_add_mapping.connect("clicked", self._on_add_mapping_clicked)
        btn_box.append(self._btn_add_mapping)
        add_btn_row.set_child(btn_box)
        group.add(add_btn_row)

    def _on_source_cell_setup(
        self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem
    ) -> None:
        row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row_box.set_margin_end(10)
        row_box.set_margin_top(6)
        row_box.set_margin_bottom(6)

        icon = Gtk.Image()
        icon.set_valign(Gtk.Align.CENTER)
        row_box.append(icon)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text_box.set_hexpand(True)
        text_box.set_valign(Gtk.Align.CENTER)

        name_lbl = Gtk.Label(xalign=0.0)
        configure_label_overflow(name_lbl, kind=TextKind.IDENTIFIER, hexpand=True)
        text_box.append(name_lbl)

        sub_lbl = Gtk.Label(xalign=0.0)
        sub_lbl.add_css_class("dim-label")
        sub_lbl.add_css_class("caption")
        configure_label_overflow(sub_lbl, kind=TextKind.IDENTIFIER, hexpand=True)
        sub_lbl.set_visible(False)
        text_box.append(sub_lbl)
        row_box.append(text_box)

        badge_lbl = Gtk.Label()
        badge_lbl.add_css_class("caption")
        badge_lbl.set_valign(Gtk.Align.CENTER)
        badge_lbl.set_visible(False)
        row_box.append(badge_lbl)

        row_box._icon = icon  # type: ignore[attr-defined]
        row_box._name_lbl = name_lbl  # type: ignore[attr-defined]
        row_box._sub_lbl = sub_lbl  # type: ignore[attr-defined]
        row_box._badge_lbl = badge_lbl  # type: ignore[attr-defined]
        list_item.set_child(row_box)

    def _on_source_cell_bind(
        self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem
    ) -> None:
        row_box = list_item.get_child()
        pos = list_item.get_position()
        if not isinstance(row_box, Gtk.Box) or pos >= len(self._visible_source_entries):
            return

        entry = self._visible_source_entries[pos]
        is_filtering = bool(self._source_search_entry.get_text().strip())

        row_box.set_margin_start(10 + (0 if is_filtering else entry.depth * 14))
        icon: Gtk.Image = row_box._icon  # type: ignore[attr-defined]
        name_lbl: Gtk.Label = row_box._name_lbl  # type: ignore[attr-defined]
        sub_lbl: Gtk.Label = row_box._sub_lbl  # type: ignore[attr-defined]
        badge_lbl: Gtk.Label = row_box._badge_lbl  # type: ignore[attr-defined]

        icon.remove_css_class("accent")
        icon.remove_css_class("dim-label")
        if entry.is_dir:
            icon.set_from_icon_name(icons.FOLDER)
            icon.add_css_class("accent")
        else:
            icon.set_from_icon_name(get_file_icon_name(entry.path))
            icon.add_css_class("dim-label")

        clean_path = sanitize_display_text(entry.path)
        leaf_name = sanitize_display_text(PurePosixPath(entry.path).name or entry.path)
        parent_str = PurePosixPath(entry.path).parent.as_posix()

        if is_filtering and parent_str not in ("", "."):
            name_lbl.set_text(leaf_name)
            sub_lbl.set_text(sanitize_display_text(parent_str))
            sub_lbl.set_visible(True)
        else:
            name_lbl.set_text(leaf_name)
            # Show parent context for files whose canonical ancestor dirs are hidden
            if not is_filtering and entry.depth == 0 and parent_str not in ("", "."):
                sub_lbl.set_text(sanitize_display_text(parent_str))
                sub_lbl.set_visible(True)
            else:
                sub_lbl.set_text("")
                sub_lbl.set_visible(False)

        row_box.set_tooltip_text(clean_path)

        badge_lbl.remove_css_class("accent")
        badge_lbl.remove_css_class("dim-label")
        if entry.path in self._folder_mappings:
            badge_lbl.set_text(translate("ui.recipe_editor.source_mapped_badge"))
            badge_lbl.add_css_class("accent")
            badge_lbl.set_visible(True)
        elif entry.is_dir:
            badge_lbl.set_text(
                translate_plural(
                    "ui.recipe_editor.source_folder_files",
                    count=entry.file_count,
                    count_str=str(entry.file_count),
                )
            )
            badge_lbl.add_css_class("dim-label")
            badge_lbl.set_visible(True)
        else:
            badge_lbl.set_text("")
            badge_lbl.set_visible(False)

    def _on_source_cell_unbind(
        self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem
    ) -> None:
        row_box = list_item.get_child()
        if not isinstance(row_box, Gtk.Box):
            return
        row_box.set_tooltip_text(None)
        row_box._name_lbl.set_text("")  # type: ignore[attr-defined]
        row_box._sub_lbl.set_text("")  # type: ignore[attr-defined]
        row_box._badge_lbl.set_text("")  # type: ignore[attr-defined]

    def _on_source_filter_changed(self, _widget: Any) -> None:
        self._refresh_source_picker_model()

    def _on_source_list_activated(self, _list_view: Gtk.ListView, position: int) -> None:
        if 0 <= position < len(self._visible_source_entries):
            entry = self._visible_source_entries[position]
            self._select_source_item(entry.path, collapse=True)

    def _select_source_item(self, item: str | None, *, collapse: bool = False) -> None:
        """Set the currently selected source file or folder and refresh validation controls."""
        self._selected_source_item = item
        self._source_selected_icon.remove_css_class("accent")
        self._source_selected_icon.remove_css_class("dim-label")
        if item:
            self._source_expander.set_subtitle(safe_markup_escape(item))
            if item in self._all_staged_dirs_set:
                self._source_selected_icon.set_from_icon_name(icons.FOLDER)
                self._source_selected_icon.add_css_class("accent")
            else:
                self._source_selected_icon.set_from_icon_name(get_file_icon_name(item))
                self._source_selected_icon.add_css_class("accent")
            if collapse:
                self._source_expander.set_expanded(False)
        else:
            self._source_expander.set_subtitle(
                safe_markup_escape(translate("ui.recipe_editor.source_item_select_hint"))
            )
            self._source_selected_icon.set_from_icon_name(icons.FOLDER)
            self._source_selected_icon.add_css_class("dim-label")

        if self._wrap_subfolder_switch.get_active() and not self._subfolder_user_edited:
            self._set_subfolder_text_programmatic(self._default_subfolder_name())
        self._update_candidate_mapping_state()

    def _default_subfolder_name(self) -> str:
        """Derive a safe default subfolder name from the selected source folder or mod title."""
        src = self._selected_source_item
        if src and src in self._all_staged_dirs_set:
            candidate = PurePosixPath(src).name
            if candidate:
                return sanitize_path_token(candidate)
        return sanitize_path_token(getattr(self.mod_item, "title", "") or "mod")

    def _set_subfolder_text_programmatic(self, text: str) -> None:
        self._updating_target_controls = True
        try:
            self._subfolder_entry.set_text(text)
        finally:
            self._updating_target_controls = False

    def _resolve_selected_base_target(self) -> str:
        """Return the base target directory path selected in the dropdown ('' for Game Root)."""
        tgt_idx = int(self._target_combo.get_selected())
        if 0 <= tgt_idx < len(self._suggested_targets):
            return self._suggested_targets[tgt_idx]
        if tgt_idx == len(self._suggested_targets):
            return ""
        return self._suggested_targets[0] if self._suggested_targets else ""

    def _sync_target_subfolder_defaults(self, *, reset_override: bool = False) -> None:
        """Update target subtitle hint and default Wrap-in-Subfolder state for the chosen target."""
        base = self._resolve_selected_base_target()
        prefers_sub = base in self._subfolder_preferred_targets

        if prefers_sub:
            self._target_combo.set_subtitle(
                safe_markup_escape(translate("ui.recipe_editor.target_prefers_subfolder"))
            )
        else:
            self._target_combo.set_subtitle("")

        if reset_override:
            self._wrap_user_overridden = False
        if not self._wrap_user_overridden:
            self._updating_target_controls = True
            try:
                self._wrap_subfolder_switch.set_active(prefers_sub)
                self._subfolder_entry.set_visible(prefers_sub)
                if prefers_sub and not self._subfolder_user_edited:
                    self._subfolder_entry.set_text(self._default_subfolder_name())
            finally:
                self._updating_target_controls = False

    def _on_target_combo_changed(self, _combo: Adw.ComboRow, _pspec: Any) -> None:
        if self._updating_target_controls:
            return
        self._sync_target_subfolder_defaults(reset_override=True)
        self._update_candidate_mapping_state()

    def _on_wrap_subfolder_toggled(self, switch: Adw.SwitchRow, _pspec: Any) -> None:
        is_active = switch.get_active()
        self._subfolder_entry.set_visible(is_active)
        if not self._updating_target_controls:
            self._wrap_user_overridden = True
        if is_active and not self._subfolder_entry.get_text().strip():
            self._set_subfolder_text_programmatic(self._default_subfolder_name())
        self._update_candidate_mapping_state()

    def _on_subfolder_entry_changed(self, _entry: Adw.EntryRow) -> None:
        if not self._updating_target_controls:
            self._subfolder_user_edited = True
        self._update_candidate_mapping_state()

    def _resolve_effective_target(self) -> tuple[str, str | None]:
        """Combine selected base target and optional subfolder path, validating safety."""
        base = self._resolve_selected_base_target().strip().strip("/")
        if self._wrap_subfolder_switch.get_active():
            raw_sub = self._subfolder_entry.get_text().strip()
            if not raw_sub:
                return "", translate("ui.recipe_editor.mapping_error_empty_subfolder")
            try:
                clean_sub = normalize_rel_path(raw_sub, strict=True)
            except InvalidFolderMappingError:
                return "", translate("ui.recipe_editor.mapping_error_invalid_subfolder")
            if not clean_sub:
                return "", translate("ui.recipe_editor.mapping_error_empty_subfolder")
            return (f"{base}/{clean_sub}" if base else clean_sub), None
        return base, None

    def _validate_candidate_mapping(self) -> tuple[str | None, str | None]:
        """Validate the currently staged (source, target) pair before allowing Add Mapping."""
        src_raw = self._selected_source_item
        if not src_raw:
            return None, None

        eff_tgt, sub_err = self._resolve_effective_target()
        if sub_err:
            return None, sub_err

        src_clean = normalize_rel_path(src_raw, strict=False)
        if not src_clean:
            return None, None

        if src_clean == eff_tgt:
            return eff_tgt, translate("ui.recipe_editor.mapping_error_noop")

        if eff_tgt and eff_tgt.startswith(f"{src_clean}/"):
            return eff_tgt, translate("ui.recipe_editor.mapping_error_descendant")

        for existing_src in self._folder_mappings:
            ex_clean = normalize_rel_path(existing_src, strict=False)
            if ex_clean == src_clean:
                continue
            if src_clean.startswith(f"{ex_clean}/") or ex_clean.startswith(f"{src_clean}/"):
                return eff_tgt, translate(
                    "ui.recipe_editor.mapping_error_overlap", other=existing_src
                )

        return eff_tgt, None

    def _update_candidate_mapping_state(self) -> None:
        """Update inline destination preview, error feedback, and Add/Update button state."""
        src = self._selected_source_item
        is_editing_existing = bool(src and src in self._folder_mappings)
        self._btn_add_mapping.set_label(
            translate(
                "ui.recipe_editor.update_mapping"
                if is_editing_existing
                else "ui.recipe_editor.add_mapping"
            )
        )

        eff_tgt, err_msg = self._validate_candidate_mapping()
        if err_msg:
            self._btn_add_mapping.set_sensitive(False)
            self._candidate_hint_icon.set_from_icon_name(icons.WARNING)
            self._candidate_hint_icon.remove_css_class("dim-label")
            self._candidate_hint_icon.add_css_class("warning")
            self._candidate_hint_label.remove_css_class("dim-label")
            self._candidate_hint_label.add_css_class("warning")
            self._candidate_hint_label.set_text(err_msg)
            self._candidate_hint_box.set_visible(True)
        elif src and eff_tgt is not None:
            self._btn_add_mapping.set_sensitive(True)
            display_dest = eff_tgt if eff_tgt else "/"
            self._candidate_hint_icon.set_from_icon_name(icons.FOLDER)
            self._candidate_hint_icon.remove_css_class("warning")
            self._candidate_hint_icon.add_css_class("dim-label")
            self._candidate_hint_label.remove_css_class("warning")
            self._candidate_hint_label.add_css_class("dim-label")
            self._candidate_hint_label.set_text(
                translate("ui.recipe_editor.mapping_destination_preview", path=display_dest)
            )
            self._candidate_hint_box.set_visible(True)
        else:
            self._btn_add_mapping.set_sensitive(False)
            self._candidate_hint_box.set_visible(False)

    def _rebuild_active_mappings_group(self) -> None:
        """Render active custom mappings list with edit and remove actions."""
        for row in list(self._mapping_rows):
            self._active_mappings_group.remove(row)
        self._mapping_rows.clear()

        count = len(self._folder_mappings)
        self._active_mappings_group.set_title(
            translate_markup("ui.recipe_editor.active_mappings_group", count=count)
        )

        if not self._folder_mappings:
            empty_row = Adw.ActionRow()
            empty_row.set_title(
                safe_markup_escape(translate("ui.recipe_editor.no_active_mappings"))
            )
            self._active_mappings_group.add(empty_row)
            self._mapping_rows.append(empty_row)
            return

        for src, tgt in sorted(self._folder_mappings.items()):
            row = Adw.ActionRow()
            tgt_display = tgt if tgt else "/"
            configure_action_row_overflow(
                row,
                title=src,
                subtitle=f"➔ {tgt_display}",
                title_lines=2,
                subtitle_lines=2,
            )

            is_dir = src in self._all_staged_dirs_set
            src_icon = icons.create_symbolic_icon(
                icons.FOLDER if is_dir else get_file_icon_name(src),
                ["accent" if is_dir else "dim-label"],
            )
            src_icon.set_valign(Gtk.Align.CENTER)
            row.add_prefix(src_icon)

            actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            actions_box.set_valign(Gtk.Align.CENTER)

            btn_edit = icons.create_symbolic_button(
                icons.EDIT,
                css_classes=["flat"],
                tooltip_text=translate("ui.recipe_editor.edit_mapping_tooltip"),
            )
            btn_edit.connect("clicked", self._make_edit_handler(src, tgt))
            actions_box.append(btn_edit)

            btn_del = icons.create_symbolic_button(
                icons.DISMISS,
                css_classes=["flat", "destructive-action"],
                tooltip_text=translate("ui.recipe_editor.remove_mapping_tooltip"),
            )
            btn_del.connect("clicked", self._make_remove_handler(src))
            actions_box.append(btn_del)

            row.add_suffix(actions_box)

            self._active_mappings_group.add(row)
            self._mapping_rows.append(row)

    def _make_edit_handler(self, src: str, tgt: str) -> Callable[[Gtk.Button], None]:
        def _handler(_btn: Gtk.Button) -> None:
            self._load_mapping_into_creator(src, tgt)

        return _handler

    def _load_mapping_into_creator(self, src: str, tgt: str) -> None:
        """Load an existing mapping back into the creator controls for quick editing."""
        tgt_clean = tgt.strip().strip("/")
        best_base_idx = len(self._suggested_targets)  # default to Game Root
        best_base = ""
        for idx, candidate_base in enumerate(self._suggested_targets):
            c_clean = candidate_base.strip("/")
            if tgt_clean == c_clean or tgt_clean.startswith(f"{c_clean}/"):
                if len(c_clean) > len(best_base):
                    best_base = c_clean
                    best_base_idx = idx

        remainder = ""
        if best_base:
            if tgt_clean.startswith(f"{best_base}/"):
                remainder = tgt_clean[len(best_base) + 1 :]
        elif tgt_clean:
            remainder = tgt_clean

        self._updating_target_controls = True
        try:
            self._target_combo.set_selected(best_base_idx)
            self._wrap_user_overridden = True
            self._subfolder_user_edited = bool(remainder)
            self._wrap_subfolder_switch.set_active(bool(remainder))
            self._subfolder_entry.set_visible(bool(remainder))
            self._subfolder_entry.set_text(remainder)
        finally:
            self._updating_target_controls = False

        if best_base in self._subfolder_preferred_targets:
            self._target_combo.set_subtitle(
                safe_markup_escape(translate("ui.recipe_editor.target_prefers_subfolder"))
            )
        else:
            self._target_combo.set_subtitle("")

        self._select_source_item(src, collapse=True)

    def _make_remove_handler(self, src: str) -> Callable[[Gtk.Button], None]:
        def _handler(_btn: Gtk.Button) -> None:
            self._folder_mappings.pop(src, None)
            if self._selected_source_item == src:
                self._select_source_item(None)
            else:
                self._update_candidate_mapping_state()
            self._refresh_source_picker_model()
            self._rebuild_active_mappings_group()
            self._update_preview()

        return _handler

    def _on_add_mapping_clicked(self, _btn: Gtk.Button) -> None:
        """Handle adding or updating a validated custom source-to-target mapping."""
        src_val = self._selected_source_item
        if not src_val:
            return

        eff_tgt, err_msg = self._validate_candidate_mapping()
        if err_msg or eff_tgt is None:
            self._update_candidate_mapping_state()
            return

        self._folder_mappings[src_val] = eff_tgt
        self._subfolder_user_edited = False
        self._select_source_item(None)
        self._refresh_source_picker_model()
        self._rebuild_active_mappings_group()
        self._update_preview()

    def _on_root_variant_changed(self, combo: Adw.ComboRow, _pspec: Any) -> None:
        """Handle root variant option dropdown changes."""
        idx = combo.get_selected()
        if idx == 0:
            self._selected_root_variant = ""
        elif 1 <= idx <= len(self._root_variants):
            self._selected_root_variant = self._root_variants[idx - 1]
        self._update_preview()

    def _on_category_choice_changed(
        self, combo: Adw.ComboRow, _pspec: Any, cat_name: str, sub_dirs: list[str]
    ) -> None:
        """Handle category option dropdown changes."""
        idx = combo.get_selected()
        if idx == 0:
            self._category_selections[cat_name] = "None"
        elif 1 <= idx <= len(sub_dirs):
            self._category_selections[cat_name] = sub_dirs[idx - 1]
        self._update_preview()

    def _on_clean_switch_toggled(self, switch: Adw.SwitchRow, _pspec: Any) -> None:
        """Handle toggling the cleanup of unselected variants."""
        self._clean_unselected = switch.get_active()
        self._update_preview()

    def _on_profile_switch_toggled(self, _switch: Adw.SwitchRow, _pspec: Any) -> None:
        """Refresh save sensitivity when profile isolation scope changes."""
        if self._initial_snapshot is not None:
            self._update_preview()

    def _calculate_simulated_files(self) -> tuple[list[tuple[str, str, bool]], bool]:
        """Simulate resulting deployment files using unified transformation planning."""
        mod_item = getattr(self, "mod_item", None)
        sim = StagingRecipeService.simulate_recipe_preview(
            game_name=getattr(self, "game_name", ""),
            game_domain=getattr(self, "game_domain", ""),
            raw_mod_uid=str(getattr(mod_item, "mod_uid", "")) if mod_item else "",
            all_staged_files=self._all_staged_files,
            discovered_categories=self._discovered_categories,
            category_selections=self._category_selections,
            category_targets=self._category_targets,
            folder_mappings=self._folder_mappings,
            clean_unselected=self._clean_unselected,
            all_top_level_subdirs=self._all_top_level_subdirs,
            selected_root_variant=self._selected_root_variant,
            existing_recipe=getattr(self, "_existing_recipe", None),
            fomod_installs=self._fomod_installs,
        )
        self._validation_error = sim.validation_error
        self._last_plan_source_to_dest = dict(sim.source_to_dest)
        self._last_plan_dropped_files = list(sim.dropped_files)
        return sim.simulated_files, sim.is_deployable

    def _update_preview(self) -> None:
        """Recalculate simulated deployment files and update banner, rows, and dropped list."""
        simulated_files, is_ready = self._calculate_simulated_files()

        # Check for validation errors first
        if self._validation_error:
            self._status_icon.set_from_icon_name(icons.WARNING)
            self._status_icon.remove_css_class("success")
            self._status_icon.add_css_class("warning")
            self._status_row.set_title(
                safe_markup_escape(translate("ui.recipe_editor.status_invalid"))
            )
            self._status_row.set_subtitle(
                safe_markup_escape(
                    translate("ui.recipe_editor.status_invalid_desc", error=self._validation_error)
                )
            )
            self._btn_save_and_deploy.set_sensitive(False)
            self._btn_save_recipe.set_sensitive(False)
            self._btn_save_recipe.set_tooltip_text(None)
            self._btn_save_as_transform.set_sensitive(False)

            for row in list(self._preview_rows):
                self._files_preview_group.remove(row)
            self._preview_rows.clear()
            self._files_preview_group.set_title(
                safe_markup_escape(
                    translate_plural("ui.recipe_editor.folder_files_count", count=0, count_str="0")
                )
            )
            self._files_preview_group.set_description("")
            self._update_dropped_preview([])
            return

        dep_count = sum(1 for _, _, is_dep in simulated_files if is_dep)
        ignored_count = len(simulated_files) - dep_count

        # Update Deployability Status Banner
        self._sync_save_button_labels()
        is_enabled = self._is_mod_currently_enabled()
        if is_ready:
            self._status_icon.set_from_icon_name(icons.BADGE_CHECK)
            self._status_icon.remove_css_class("warning")
            self._status_icon.add_css_class("success")
            self._status_row.set_title(
                safe_markup_escape(translate("ui.recipe_editor.status_ready", count=dep_count))
            )
            self._status_row.set_subtitle(
                safe_markup_escape(
                    translate(
                        "ui.recipe_editor.status_ready_enabled_desc"
                        if is_enabled
                        else "ui.recipe_editor.status_ready_desc"
                    )
                )
            )
            self._btn_save_and_deploy.set_sensitive(True)
        else:
            self._status_icon.set_from_icon_name(icons.WARNING)
            self._status_icon.remove_css_class("success")
            self._status_icon.add_css_class("warning")
            self._status_row.set_title(
                safe_markup_escape(translate("ui.recipe_editor.status_not_ready"))
            )
            self._status_row.set_subtitle(
                safe_markup_escape(translate("ui.recipe_editor.status_not_ready_desc"))
            )
            self._btn_save_and_deploy.set_sensitive(False)

        # Save action is enabled when valid and dirty (or promoting an auto-transform)
        can_save_recipe = self._is_dirty() or bool(
            self._existing_recipe and self._existing_recipe.is_auto_transformed
        )
        self._btn_save_recipe.set_sensitive(can_save_recipe)
        if not can_save_recipe:
            save_tooltip = translate("ui.recipe_editor.save_no_changes_tooltip")
        elif is_enabled:
            save_tooltip = translate("ui.recipe_editor.save_and_refresh_tooltip")
        else:
            save_tooltip = translate("ui.recipe_editor.save_recipe_only_tooltip")
        self._btn_save_recipe.set_tooltip_text(save_tooltip)
        has_transform_content = bool(self._collect_effective_mappings()) or bool(
            self._selected_root_variant
        )
        self._btn_save_as_transform.set_sensitive(
            has_transform_content and plugin_registry.find_plugin(self.game_name) is not None
        )

        # Update Files Preview List
        for row in list(self._preview_rows):
            self._files_preview_group.remove(row)
        self._preview_rows.clear()

        count = len(simulated_files)
        self._files_preview_group.set_title(
            safe_markup_escape(
                translate_plural(
                    "ui.recipe_editor.folder_files_count", count=count, count_str=str(count)
                )
            )
        )
        if ignored_count > 0:
            self._files_preview_group.set_description(
                safe_markup_escape(
                    translate(
                        "ui.recipe_editor.preview_ignored_summary",
                        deployable=dep_count,
                        ignored=ignored_count,
                    )
                )
            )
        else:
            self._files_preview_group.set_description("")

        # Build reverse source lookup so remapped files show provenance
        dest_to_source: dict[str, str] = {}
        for orig_src, mapped_dest in self._last_plan_source_to_dest.items():
            dest_to_source.setdefault(mapped_dest, orig_src)

        plugin = plugin_registry.find_plugin(self.game_name)
        has_target_roots = bool(plugin and getattr(plugin, "target_roots", None))

        visible_files = (
            simulated_files if self._preview_show_all else simulated_files[:_PREVIEW_INITIAL_LIMIT]
        )

        for base_name, dest_path, is_dep in visible_files:
            parent_dir = PurePosixPath(dest_path).parent.as_posix()
            parent_display = "/" if parent_dir in ("", ".") else parent_dir
            orig_src = dest_to_source.get(dest_path)
            was_remapped = bool(orig_src and orig_src != dest_path)

            row_tooltip = (
                translate(
                    "ui.recipe_editor.preview_mapped_tooltip",
                    source=orig_src,
                    dest=dest_path,
                )
                if was_remapped
                else dest_path
            )

            row = Adw.ActionRow()
            configure_action_row_overflow(
                row,
                title=base_name,
                subtitle=parent_display,
                title_lines=1,
                subtitle_lines=2,
                tooltip=row_tooltip,
            )

            file_icon = icons.create_symbolic_icon(
                get_file_icon_name(base_name),
                ["accent" if is_dep else "dim-label"],
            )
            file_icon.set_valign(Gtk.Align.CENTER)
            row.add_prefix(file_icon)

            if was_remapped:
                mapped_lbl = Gtk.Label(label=translate("ui.recipe_editor.preview_mapped_badge"))
                mapped_lbl.add_css_class("accent")
                mapped_lbl.add_css_class("caption")
                mapped_lbl.set_valign(Gtk.Align.CENTER)
                mapped_lbl.set_tooltip_text(row_tooltip)
                row.add_suffix(mapped_lbl)

            if plugin:
                rule = plugin.get_deployment_rule(Path(dest_path))
                target_root_id = (
                    rule.target_root
                    if (rule and getattr(rule, "target_root", None))
                    else "game_root"
                )
                if has_target_roots or target_root_id != "game_root":
                    if plugin.target_roots and target_root_id in plugin.target_roots:
                        target_label = plugin.target_roots[target_root_id].label
                    elif target_root_id == "game_root":
                        target_label = translate("ui.menus.game.game_dir")
                    else:
                        target_label = target_root_id.replace("_", " ").title()
                    badge = Gtk.Label(label=f"[{target_label}]")
                    badge.add_css_class("dim-label")
                    badge.add_css_class("caption")
                    badge.set_valign(Gtk.Align.CENTER)
                    badge.set_tooltip_text(
                        translate("ui.dialogs.staged_files.target_tooltip", target=target_label)
                    )
                    row.add_suffix(badge)

            status_icon = icons.create_symbolic_icon(
                icons.MOD_PLACEHOLDER if is_dep else icons.DISABLED,
                ["success" if is_dep else "dim-label"],
            )
            status_icon.set_valign(Gtk.Align.CENTER)
            status_icon.set_tooltip_text(
                translate(
                    "ui.recipe_editor.preview_deployable_tooltip"
                    if is_dep
                    else "ui.recipe_editor.preview_ignored_tooltip"
                )
            )
            row.add_suffix(status_icon)

            self._files_preview_group.add(row)
            self._preview_rows.append(row)

        remaining = len(simulated_files) - len(visible_files)
        if remaining > 0:
            more_row = Adw.ActionRow()
            more_row.set_activatable(True)
            more_row.set_title(
                safe_markup_escape(
                    translate_plural(
                        "ui.recipe_editor.preview_more_files",
                        count=remaining,
                        count_str=str(remaining),
                    )
                )
            )
            more_row.add_css_class("dim-label")
            more_row.connect("activated", self._on_show_all_preview_files)
            self._files_preview_group.add(more_row)
            self._preview_rows.append(more_row)

        self._update_dropped_preview(self._last_plan_dropped_files)

    def _on_show_all_preview_files(self, _row: Adw.ActionRow) -> None:
        self._preview_show_all = True
        self._update_preview()

    def _update_dropped_preview(self, dropped_files: list[str]) -> None:
        """Render collapsible list of excluded/dropped files when any exist."""
        for row in list(self._dropped_rows):
            self._dropped_expander.remove(row)
        self._dropped_rows.clear()

        if not dropped_files:
            self._dropped_preview_group.set_visible(False)
            return

        self._dropped_expander.set_title(
            safe_markup_escape(
                translate("ui.recipe_editor.preview_dropped_group", count=len(dropped_files))
            )
        )
        for path in dropped_files[:_PREVIEW_INITIAL_LIMIT]:
            row = Adw.ActionRow()
            base_name = PurePosixPath(path).name or path
            parent_dir = PurePosixPath(path).parent.as_posix()
            configure_action_row_overflow(
                row,
                title=base_name,
                subtitle="/" if parent_dir in ("", ".") else parent_dir,
                title_lines=1,
                subtitle_lines=1,
                tooltip=path,
            )
            row.add_css_class("dim-label")
            self._dropped_expander.add_row(row)
            self._dropped_rows.append(row)

        extra = len(dropped_files) - min(len(dropped_files), _PREVIEW_INITIAL_LIMIT)
        if extra > 0:
            more_row = Adw.ActionRow()
            more_row.set_title(
                safe_markup_escape(
                    translate_plural(
                        "ui.recipe_editor.preview_more_files",
                        count=extra,
                        count_str=str(extra),
                    )
                )
            )
            more_row.add_css_class("dim-label")
            self._dropped_expander.add_row(more_row)
            self._dropped_rows.append(more_row)

        self._dropped_preview_group.set_visible(True)

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        """Prompt before discarding unsaved edits when closing via X or Escape."""
        if (
            self._allow_close
            or self._is_destroyed
            or self._main_stack.get_visible_child_name() != "editor"
            or not self._is_dirty()
        ):
            self._is_destroyed = True
            if not self._allow_close and self.on_cancel_callback:
                self.on_cancel_callback()
            return False

        self._confirm_discard_changes()
        return True

    def _confirm_discard_changes(self) -> None:
        dialog = Adw.AlertDialog.new(
            translate("ui.recipe_editor.discard_changes_title"),
            translate("ui.recipe_editor.discard_changes_body"),
        )
        dialog.add_response("keep", translate("ui.recipe_editor.discard_changes_keep"))
        dialog.add_response("discard", translate("ui.recipe_editor.discard_changes_confirm"))
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("keep")
        dialog.set_close_response("keep")

        def _on_response(_dlg: Any, response: str) -> None:
            if response == "discard" and not self._is_destroyed:
                self._allow_close = True
                self._is_destroyed = True
                if self.on_cancel_callback:
                    self.on_cancel_callback()
                self.destroy()

        dialog.connect("response", _on_response)
        dialog.present(self)

    def _on_cancel(self, _btn: Gtk.Button | None = None) -> None:
        if (
            not self._is_destroyed
            and self._main_stack.get_visible_child_name() == "editor"
            and self._is_dirty()
        ):
            self._confirm_discard_changes()
            return
        self._allow_close = True
        self._is_destroyed = True
        if self.on_cancel_callback:
            self.on_cancel_callback()
        self.destroy()

    def _collect_effective_mappings(self) -> dict[str, str]:
        return _build_effective_mappings(
            self._discovered_categories,
            self._category_selections,
            self._category_targets,
            self._folder_mappings,
        )

    def _on_save_as_transform(self) -> None:
        """Promote the current mod's mappings into a reusable game archive transform rule."""
        from dunamodmanager.gui.game_switcher.archive_transforms_widgets import (
            ArchiveTransformRuleDialog,
        )

        plugin = plugin_registry.find_plugin(self.game_name)
        if plugin is None:
            return
        mappings = self._collect_effective_mappings()
        root_sub = self._selected_root_variant or None
        if not mappings and not root_sub:
            return
        existing_ids = {r.id for r in plugin.archive_transforms}
        draft_rule = build_transform_rule_from_recipe(
            mappings,
            root_sub,
            plugin,
            existing_ids,
            staged_dirs=self._all_staged_dirs,
            mod_title=self.mod_item.title,
        )

        def _on_rule_saved(new_rule: ArchiveTransformRule) -> None:
            def _task() -> tuple[str, str]:
                fresh = plugin_registry.find_plugin(self.game_name) or plugin
                updated_rules = [
                    new_rule,
                    *[
                        r
                        for r in fresh.archive_transforms
                        if r.id.strip().lower() != new_rule.id.strip().lower()
                    ],
                ]
                updated_plugin = replace(fresh, archive_transforms=updated_rules)
                plugin_registry.save_plugin(updated_plugin)
                return new_rule.name or new_rule.id, updated_plugin.display_name

            def _done(info: tuple[str, str]) -> None:
                if getattr(self, "_is_destroyed", False):
                    return
                rule_name, game_display = info
                parent = self.get_transient_for() if hasattr(self, "get_transient_for") else None
                if parent and hasattr(parent, "show_toast"):
                    getattr(parent, "show_toast")(
                        translate(
                            "ui.recipe_editor.save_as_transform_saved_toast",
                            name=rule_name,
                            game=game_display,
                        )
                    )

            def _error(err: Exception) -> None:
                if getattr(self, "_is_destroyed", False):
                    return
                logger.warning("Failed saving archive transform rule from recipe editor: %s", err)
                parent = self.get_transient_for() if hasattr(self, "get_transient_for") else None
                if parent and hasattr(parent, "show_toast"):
                    getattr(parent, "show_toast")(
                        translate(
                            "ui.recipe_editor.save_as_transform_failed_toast",
                            error=str(err),
                        )
                    )

            run_in_background(_task, _done, _error)

        dialog = ArchiveTransformRuleDialog(
            parent=self,
            plugin=plugin,
            rule=draft_rule,
            existing_ids=existing_ids,
            is_bundled_rule=False,
            is_new=True,
            on_saved=_on_rule_saved,
        )
        dialog.present()

    def _on_apply(self, deploy: bool = True) -> None:
        """Persist recipe, apply to staging, and optionally deploy mod."""
        is_profile = self._profile_switch.get_active()
        prof_id = self.active_profile_id if is_profile else ""

        # Construct final mappings
        final_mappings = _build_effective_mappings(
            self._discovered_categories,
            self._category_selections,
            self._category_targets,
            self._folder_mappings,
        )

        # Validate folder mappings upfront before taking actions or mutating
        try:
            validate_folder_mappings(final_mappings)
        except RecipeValidationError as err:
            self._validation_error = str(err)
            if hasattr(self, "_update_preview"):
                self._update_preview()
            self._btn_save_recipe.set_sensitive(False)
            self._btn_save_and_deploy.set_sensitive(False)
            if hasattr(self, "get_transient_for"):
                parent = self.get_transient_for()
                if parent and hasattr(parent, "show_toast"):
                    getattr(parent, "show_toast")(str(err))
            return

        self._btn_save_recipe.set_sensitive(False)
        self._btn_save_and_deploy.set_sensitive(False)

        # Construct exclusions for unselected variants
        final_exclusions: list[str] = []
        if self._clean_unselected:
            for cat_name in self._discovered_categories:
                sel_opt = self._category_selections.get(cat_name)
                if sel_opt and sel_opt != "None":
                    final_exclusions.append(cat_name)

            for top_dir in self._all_top_level_subdirs:
                if top_dir not in final_mappings and top_dir not in final_exclusions:
                    final_exclusions.append(top_dir)

        # Preserve un-edited dimensions from existing recipe
        fomod_selections = (
            dict(self._existing_recipe.fomod_selections)
            if (self._existing_recipe and self._existing_recipe.fomod_selections is not None)
            else None
        )
        fomod_flags = (
            dict(self._existing_recipe.fomod_flags)
            if (self._existing_recipe and self._existing_recipe.fomod_flags is not None)
            else {}
        )
        fomod_group_selections = (
            [dict(entry) for entry in self._existing_recipe.fomod_group_selections]
            if (self._existing_recipe and self._existing_recipe.fomod_group_selections is not None)
            else None
        )
        custom_managed = (
            list(self._existing_recipe.custom_managed_files) if self._existing_recipe else []
        )

        merged_exclusions = list(final_exclusions)
        if self._existing_recipe:
            for pat in self._existing_recipe.excluded_patterns:
                if (
                    pat not in self._discovered_categories
                    and pat not in self._all_top_level_subdirs
                    and pat not in merged_exclusions
                ):
                    merged_exclusions.append(pat)

        root_subfolder = self._selected_root_variant if self._selected_root_variant else None

        act_file = (
            getattr(self.mod_item, "active_file_name", None)
            or getattr(self.mod_item, "file_name", "")
            or ""
        )
        recipe_mod_uid = str(self.mod_item.mod_uid)
        variant_key = StagingRecipe.make_variant_key(self.mod_item.title, act_file)

        expected_archive_hash = getattr(self, "_source_archive_hash", None)

        recipe = StagingRecipe(
            game_id=self.game_domain,
            mod_uid=recipe_mod_uid,
            variant_key=variant_key,
            profile_id=prof_id,
            recipe_type=RecipeType.FILE_FILTER,
            root_subfolder=root_subfolder,
            folder_mappings=final_mappings,
            excluded_patterns=merged_exclusions,
            fomod_selections=fomod_selections,
            fomod_flags=fomod_flags,
            fomod_group_selections=fomod_group_selections,
            custom_managed_files=custom_managed,
            archive_hash=expected_archive_hash,
            source_archive_name=act_file
            or (self._existing_recipe.source_archive_name if self._existing_recipe else None),
            auto_transform_id=None,
        )
        recipe.recipe_type = recipe.derive_recipe_type()

        def _task():
            download_dir = (
                self.manager.config.get_game_download_dir(self.game_domain)
                if hasattr(self.manager, "config")
                else None
            )
            candidate_archive = download_dir / act_file if download_dir and act_file else None
            archive_path = (
                candidate_archive if (candidate_archive and candidate_archive.exists()) else None
            )

            if expected_archive_hash is not None:
                if archive_path is None or not archive_path.is_file():
                    raise FileNotFoundError(
                        "The source archive is no longer available. "
                        "Restore the archive or reopen the recipe editor to rescan."
                    )
                current_hash = compute_file_sha256(archive_path)
                if current_hash != expected_archive_hash:
                    raise ValueError(
                        "The source archive changed since the preview was loaded. "
                        "Please reopen the recipe editor to rescan."
                    )

            self.manager.apply_and_save_recipe(
                recipe,
                self.staging_dir,
                archive_path,
                title=self.mod_item.title,
                file_name=act_file,
                deploy=deploy,
                replace_profile_override=not is_profile,
            )

            plugin = plugin_registry.find_plugin(self.game_name)
            if plugin and self.staging_dir.exists():
                return plugin.check_mod_issues(self.staging_dir)
            return {}

        def _on_success(issues):
            if getattr(self, "_is_destroyed", False):
                return
            self.mod_item.cached_staged_entries = None
            self.mod_item.cached_staged_size = None
            if hasattr(self.mod_item, "cached_issues"):
                self.mod_item.cached_issues = issues
            if deploy:
                self.mod_item.update_file_status(act_file, ModStatus.ENABLED)

            if self.on_applied_callback:
                import inspect

                sig = inspect.signature(self.on_applied_callback)
                if len(sig.parameters) >= 2:
                    cast(Any, self.on_applied_callback)(recipe, deploy)
                else:
                    cast(Any, self.on_applied_callback)(recipe)
            self._allow_close = True
            if hasattr(self, "destroy"):
                self.destroy()

        def _on_error(err):
            if getattr(self, "_is_destroyed", False):
                return
            logger.error(
                "Failed to apply recipe for mod %s: %s", self.mod_item.title, err, exc_info=True
            )
            self._btn_save_recipe.set_sensitive(True)
            self._btn_save_and_deploy.set_sensitive(True)
            if hasattr(self, "get_transient_for"):
                parent = self.get_transient_for()
                if parent and hasattr(parent, "show_toast"):
                    getattr(parent, "show_toast")(
                        translate("ui.recipe_editor.recipe_apply_failed", error=str(err))
                    )

        run_in_background(_task, _on_success, _on_error)
