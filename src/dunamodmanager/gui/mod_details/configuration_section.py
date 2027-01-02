"""Configuration section for mod details pane managing recipes, variants, and profile scope."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_combo_row_overflow

logger = logging.getLogger(__name__)


def _resolve_excluded_file_paths(
    manager: Any,
    game_name: str,
    act_file: str,
    recipe: StagingRecipe | None,
) -> list[str]:
    """Resolve concrete excluded file paths so excluded files stay visible in the file tree."""
    if recipe is None or not recipe.excluded_patterns:
        return []

    from dunamodmanager.core.services.recipe_plan import (
        RecipeValidationError,
        build_transformation_plan,
        decode_literal_exclusion,
    )

    fallback_paths: set[str] = set()
    for pat in recipe.excluded_patterns:
        literal = decode_literal_exclusion(pat)
        if literal is not None:
            if literal:
                fallback_paths.add(literal)
        elif pat and not any(ch in pat for ch in ("*", "?", "[")):
            fallback_paths.add(pat.replace("\\", "/").strip("/"))
    fallback = sorted(fallback_paths)

    config_obj = getattr(manager, "config", None)
    if config_obj is None or not act_file or not hasattr(config_obj, "get_game_download_dir"):
        return fallback

    try:
        domain = get_game_domain(game_name)
        download_dir = config_obj.get_game_download_dir(domain)
        if not isinstance(download_dir, Path):
            return fallback
        archive_path = download_dir / act_file
        if not archive_path.is_file():
            return fallback
        from dunamodmanager.core import archive

        archive_members = archive.get_archive_file_list(archive_path)
    except Exception as err:
        logger.debug("Could not inspect archive %s for excluded file paths: %s", act_file, err)
        return fallback

    if not archive_members:
        return fallback

    try:
        recipe_without_excl = replace(recipe, excluded_patterns=[])
        plan_all = build_transformation_plan(archive_members, recipe_without_excl)
        plan_filtered = build_transformation_plan(archive_members, recipe)
        excluded = sorted(set(plan_all.resulting_files) - set(plan_filtered.resulting_files))
        return excluded if excluded else fallback
    except RecipeValidationError as err:
        logger.debug("Could not simulate excluded files for recipe: %s", err)
        return fallback


class ModConfigurationSection(Gtk.Box):
    """Inspector section in the mod details pane providing recipe-level controls:

    - FOMOD installer re-run
    - Root variant elevation switching
    - Mod Recipe Editor launcher with active recipe summary
    - Profile-specific vs global recipe scope
    - Resetting customizations back to pristine archive
    """

    def __init__(
        self,
        manager: ModManager,
        get_current_item: Callable[[], ModItem | None],
        get_root_window: Callable[[], Gtk.Window | None],
        on_recipe_applied: Callable[[], None] | None = None,
        on_configuration_loaded: Callable[[ModItem, StagingRecipe | None, list[str], bool], None]
        | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.manager = manager
        self._get_current_item = get_current_item
        self._get_root_window = get_root_window
        self._on_recipe_applied = on_recipe_applied
        self._on_configuration_loaded = on_configuration_loaded

        self._bind_generation = 0
        self._current_item: ModItem | None = None
        self._game_name: str = ""
        self._active_recipe: StagingRecipe | None = None
        self._has_global_fallback: bool = False
        self._active_profile_name: str = ""
        self._excluded_file_paths: list[str] = []
        self._detected_variants: list[str] = []
        self._is_fomod: bool = False

        self._build_ui()

    @property
    def active_recipe(self) -> StagingRecipe | None:
        return self._active_recipe

    @property
    def is_profile_specific(self) -> bool:
        return bool(self._profile_row.get_active())

    def _build_ui(self) -> None:
        # Header Boxed List
        header_list = Gtk.ListBox()
        header_list.set_selection_mode(Gtk.SelectionMode.NONE)
        header_list.add_css_class("boxed-list")

        self._header_row = Adw.ActionRow()
        self._header_row.set_title(
            safe_markup_escape(translate("ui.mod_details.configuration.header"))
        )
        self._header_row.set_subtitle(
            safe_markup_escape(translate("ui.mod_details.configuration.default_config"))
        )

        # Reset button
        self._btn_reset = Gtk.Button()
        self._btn_reset.set_child(icons.create_symbolic_icon(icons.RESTORE_DEFAULTS))
        self._btn_reset.add_css_class("flat")
        self._btn_reset.add_css_class("header-icon-btn")
        self._btn_reset.set_valign(Gtk.Align.CENTER)
        self._btn_reset.set_tooltip_text(
            translate("ui.mod_details.configuration.reset_default_tooltip")
        )
        self._btn_reset.connect("clicked", self._on_reset_clicked)
        self._btn_reset.set_visible(False)
        self._header_row.add_suffix(self._btn_reset)

        # Toggle Expand/Collapse button
        self._btn_toggle = Gtk.Button()
        self._btn_toggle.set_child(icons.create_symbolic_icon(icons.CHEVRON_UP))
        self._btn_toggle.add_css_class("flat")
        self._btn_toggle.add_css_class("header-icon-btn")
        self._btn_toggle.set_valign(Gtk.Align.CENTER)
        self._btn_toggle.set_tooltip_text(translate("ui.mod_details.configuration.collapse"))
        self._btn_toggle.connect("clicked", self._on_toggle_clicked)
        self._header_row.add_suffix(self._btn_toggle)

        header_list.append(self._header_row)
        self.append(header_list)

        # Body Container
        self._body_revealer = Gtk.Revealer()
        self._body_revealer.set_reveal_child(True)
        self._body_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)

        self._controls_list = Gtk.ListBox()
        self._controls_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._controls_list.add_css_class("boxed-list")

        # 1. FOMOD row
        self._fomod_row = Adw.ActionRow()
        self._fomod_row.set_title(
            safe_markup_escape(translate("ui.mod_details.configuration.fomod_title"))
        )
        self._fomod_row.set_subtitle(
            safe_markup_escape(translate("ui.mod_details.configuration.fomod_desc"))
        )
        self._fomod_row.set_visible(False)
        self._controls_list.append(self._fomod_row)

        # 1b. FOMOD Rerun dedicated button row
        self._fomod_btn_row = Gtk.ListBoxRow()
        self._fomod_btn_row.set_selectable(False)
        fomod_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        fomod_box.set_margin_start(12)
        fomod_box.set_margin_end(12)
        fomod_box.set_margin_top(4)
        fomod_box.set_margin_bottom(6)
        self._btn_rerun_fomod = Gtk.Button(
            label=translate("ui.mod_details.configuration.rerun_installer")
        )
        self._btn_rerun_fomod.set_hexpand(True)
        self._btn_rerun_fomod.set_tooltip_text(
            translate("ui.mod_details.configuration.rerun_installer_tooltip")
        )
        self._btn_rerun_fomod.connect("clicked", self._on_rerun_fomod_clicked)
        fomod_box.append(self._btn_rerun_fomod)
        self._fomod_btn_row.set_child(fomod_box)
        self._fomod_btn_row.set_visible(False)
        self._controls_list.append(self._fomod_btn_row)

        # 2. Variant row
        self._variant_row = Adw.ComboRow()
        configure_combo_row_overflow(self._variant_row, kind=TextKind.IDENTIFIER)
        self._variant_row.set_title(
            safe_markup_escape(translate("ui.mod_details.configuration.active_variant"))
        )
        self._variant_row.connect("notify::selected", self._on_variant_selected)
        self._variant_row.set_visible(False)
        self._variant_signal_blocked = False
        self._controls_list.append(self._variant_row)

        # 3. Recipe Editor Dedicated Info Row
        self._recipe_editor_row = Adw.ActionRow()
        self._recipe_editor_row.set_title(safe_markup_escape(translate("ui.recipe_editor.header")))
        self._recipe_editor_row.set_subtitle(
            safe_markup_escape(translate("ui.mod_details.configuration.edit_recipe_tooltip"))
        )
        self._recipe_editor_row.set_visible(False)
        self._controls_list.append(self._recipe_editor_row)

        # 3b. Recipe Editor dedicated button row
        self._recipe_editor_btn_row = Gtk.ListBoxRow()
        self._recipe_editor_btn_row.set_selectable(False)
        recipe_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        recipe_btn_box.set_margin_start(12)
        recipe_btn_box.set_margin_end(12)
        recipe_btn_box.set_margin_top(4)
        recipe_btn_box.set_margin_bottom(6)
        self._btn_open_recipe_editor = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.EDIT_RECIPE, translate("ui.mod_details.configuration.edit_recipe_btn")
            )
        )
        self._btn_open_recipe_editor.set_hexpand(True)
        self._btn_open_recipe_editor.connect("clicked", self._on_open_recipe_editor_clicked)
        recipe_btn_box.append(self._btn_open_recipe_editor)
        self._recipe_editor_btn_row.set_child(recipe_btn_box)
        self._recipe_editor_btn_row.set_visible(False)
        self._controls_list.append(self._recipe_editor_btn_row)

        # 4. Profile specificity switch row
        self._profile_row = Adw.SwitchRow()
        self._profile_row.set_title(
            safe_markup_escape(translate("ui.mod_details.configuration.profile_specific"))
        )
        self._profile_row.set_subtitle(
            safe_markup_escape(
                translate(
                    "ui.mod_details.configuration.profile_specific_subtitle",
                    profile=translate("ui.recipe_editor.default_profile_name"),
                )
            )
        )
        self._profile_row.connect("notify::active", self._on_profile_scope_toggled)
        self._profile_signal_blocked = False
        self._profile_row.set_visible(False)
        self._controls_list.append(self._profile_row)

        self._body_revealer.set_child(self._controls_list)
        self.append(self._body_revealer)
        self._expanded = True

    def _on_toggle_clicked(self, _btn: Gtk.Button) -> None:
        self._expanded = not self._expanded
        self._body_revealer.set_reveal_child(self._expanded)
        self._btn_toggle.set_child(
            icons.create_symbolic_icon(icons.CHEVRON_UP if self._expanded else icons.CHEVRON_DOWN)
        )
        self._btn_toggle.set_tooltip_text(
            translate(
                "ui.mod_details.configuration.collapse"
                if self._expanded
                else "ui.mod_details.configuration.expand"
            )
        )

    def invalidate_pending(self) -> None:
        """Discard inspection results when the owning pane changes selection or closes."""
        self._bind_generation += 1
        task = getattr(self, "_inspect_task", None)
        if task is not None:
            self._inspect_task = None
            cancel = getattr(task, "cancel", None)
            if callable(cancel):
                cancel()

    def _clear_state(self) -> None:
        """Release cached recipe and variant references when unbound."""
        self._active_recipe = None
        self._has_global_fallback = False
        self._active_profile_name = ""
        self._excluded_file_paths = []
        self._detected_variants = []
        self._is_fomod = False
        self._variant_signal_blocked = True
        try:
            self._variant_row.set_model(None)
        finally:
            self._variant_signal_blocked = False
        self._variant_row.set_visible(False)
        self._fomod_row.set_visible(False)
        self._fomod_btn_row.set_visible(False)
        self._recipe_editor_row.set_visible(False)
        self._recipe_editor_btn_row.set_visible(False)
        self._profile_row.set_visible(False)
        self._btn_reset.set_visible(False)

    def bind_item(self, item: ModItem | None, g_name: str) -> None:
        self.invalidate_pending()
        generation = self._bind_generation
        self._current_item = item
        self._game_name = g_name
        self.set_visible(item is not None)
        self.set_sensitive(False)
        if item is None:
            self._clear_state()
            return

        mod_uid, title = item.mod_uid, item.title
        act_file = item.active_file_name or ""
        status = item.active_status
        is_enabled = status == ModStatus.ENABLED or item.status == ModStatus.ENABLED
        issues = dict(item.cached_issues or {})
        manager = self.manager

        def _inspect():
            return self._inspect_configuration(
                manager, g_name, mod_uid, title, act_file, issues, is_enabled
            )

        def _apply(result):
            if generation != self._bind_generation or self._current_item is not item:
                return
            if item.active_file_name != act_file or item.active_status != status:
                return
            (
                active_prof,
                recipe,
                is_fomod,
                mod_issues,
                variants,
                is_staged,
                excluded_files,
                has_global_fallback,
            ) = result
            self._active_recipe = recipe
            self._has_global_fallback = bool(has_global_fallback)
            self._active_profile_name = (
                str(active_prof.get("name")) if (active_prof and active_prof.get("name")) else ""
            )
            self._excluded_file_paths = list(excluded_files)
            self._is_fomod = is_fomod
            self._detected_variants = variants
            if mod_issues:
                item.cached_issues = mod_issues
            self._render_configuration(item, active_prof, is_enabled, is_staged)
            self.set_sensitive(True)
            if self._on_configuration_loaded is not None:
                self._on_configuration_loaded(item, recipe, list(excluded_files), is_staged)

        def _failed(_error):
            if generation == self._bind_generation and self._current_item is item:
                self.set_visible(False)

        self._inspect_task = run_in_background(_inspect, _apply, _failed)

    @staticmethod
    def _inspect_configuration(manager, g_name, mod_uid, title, act_file, issues, is_enabled):
        active_prof = manager.get_active_profile(g_name)
        active_prof_id = (
            str(active_prof.get("profile_id") or active_prof.get("id"))
            if (active_prof and (active_prof.get("profile_id") or active_prof.get("id")))
            else ""
        )
        recipe = manager.resolve_staging_recipe(
            g_name,
            mod_uid,
            profile_id=active_prof_id,
            title=title,
            file_name=act_file,
        )

        get_staging = globals().get("get_mod_staging_dir")
        if get_staging is None:
            from dunamodmanager.core.staging import get_mod_staging_dir

            get_staging = get_mod_staging_dir

        staging_dir = get_staging(g_name, mod_uid, title, file_name=act_file)

        has_fomod_dir = staging_dir.exists() and (
            (staging_dir / ".dmm_fomod").is_dir() or (staging_dir / "fomod").is_dir()
        )
        is_fomod = bool(
            has_fomod_dir
            or issues.get("is_fomod")
            or (recipe and recipe.recipe_type == RecipeType.FOMOD)
        )

        plugin = plugin_registry.find_plugin(g_name)
        mod_issues: dict[str, Any] = {}
        if plugin and staging_dir.exists():
            try:
                mod_issues = plugin.check_mod_issues(staging_dir)
            except Exception as e:
                logger.debug("Failed checking mod issues for %s: %s", title, e)
        if not mod_issues and issues:
            mod_issues = issues
        from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

        standard_roots = StagingRecipeService.get_standard_roots(g_name)

        variants = []
        if not is_fomod and not is_enabled:
            try:
                raw_variants = manager.detect_variant_folders(staging_dir, game_id=g_name)
                variants = [v for v in raw_variants if v.lower() not in standard_roots]
            except Exception as e:
                logger.debug("Failed detecting variants for %s: %s", title, e)

        has_global_fallback = False
        if recipe is not None and recipe.profile_id:
            try:
                global_recipe = manager.resolve_staging_recipe(
                    g_name,
                    mod_uid,
                    profile_id="",
                    title=title,
                    file_name=act_file,
                )
                has_global_fallback = bool(
                    isinstance(global_recipe, StagingRecipe) and not global_recipe.profile_id
                )
            except Exception as err:
                logger.debug("Failed checking global fallback recipe for %s: %s", title, err)

        excluded_files = _resolve_excluded_file_paths(manager, g_name, act_file, recipe)

        return (
            active_prof,
            recipe,
            is_fomod,
            mod_issues,
            variants,
            staging_dir.exists(),
            excluded_files,
            has_global_fallback,
        )

    def _build_recipe_summary_subtitle(self) -> str:
        """Build a concise summary of active mappings/exclusions/variant for the recipe row."""
        recipe = self._active_recipe
        if recipe is None or recipe.is_auto_transform_disabled:
            return translate("ui.mod_details.configuration.edit_recipe_tooltip")

        parts: list[str] = []
        if recipe.root_subfolder:
            parts.append(
                translate(
                    "ui.mod_details.configuration.recipe_summary_variant",
                    variant=recipe.root_subfolder,
                )
            )
        if recipe.folder_mappings:
            map_count = len(recipe.folder_mappings)
            parts.append(
                translate_plural(
                    "ui.mod_details.configuration.recipe_summary_mappings",
                    count=map_count,
                    count_str=str(map_count),
                )
            )
        excl_count = len(self._excluded_file_paths) or len(recipe.excluded_patterns)
        if excl_count > 0:
            parts.append(
                translate_plural(
                    "ui.mod_details.configuration.recipe_summary_excluded",
                    count=excl_count,
                    count_str=str(excl_count),
                )
            )

        if parts:
            return " · ".join(parts)
        return translate("ui.mod_details.configuration.edit_recipe_tooltip")

    def _render_configuration(self, item, active_prof, is_enabled, is_staged) -> None:
        prof_name = (active_prof.get("name") if active_prof else None) or translate(
            "ui.recipe_editor.default_profile_name"
        )
        self._profile_row.set_subtitle(
            safe_markup_escape(
                translate(
                    "ui.mod_details.configuration.profile_specific_subtitle", profile=prof_name
                )
            )
        )
        has_active_variant_recipe = bool(self._active_recipe and self._active_recipe.root_subfolder)

        # Update Header Subtitle & Reset Button
        has_custom_recipe = self._active_recipe is not None
        self._btn_reset.set_visible(has_custom_recipe)

        if self._active_recipe:
            if self._active_recipe.is_auto_transformed:
                self._header_row.set_subtitle(
                    safe_markup_escape(
                        translate("ui.mod_details.configuration.auto_structured_active")
                    )
                )
                self._btn_reset.set_tooltip_text(
                    translate("ui.mod_details.configuration.revert_auto_structure_tooltip")
                )
            elif self._active_recipe.is_auto_transform_disabled:
                self._header_row.set_subtitle(
                    safe_markup_escape(
                        translate("ui.mod_details.configuration.auto_structure_disabled")
                    )
                )
                self._btn_reset.set_tooltip_text(
                    translate("ui.mod_details.configuration.enable_auto_structure_tooltip")
                )
            elif self._active_recipe.recipe_type == RecipeType.FOMOD:
                self._btn_reset.set_tooltip_text(
                    translate("ui.mod_details.configuration.reset_default_tooltip")
                )
                count = len(self._active_recipe.fomod_selections or {})
                self._header_row.set_subtitle(
                    safe_markup_escape(
                        translate("ui.mod_details.configuration.fomod_active", count=count)
                    )
                )
            elif self._active_recipe.root_subfolder:
                self._btn_reset.set_tooltip_text(
                    translate("ui.mod_details.configuration.reset_default_tooltip")
                )
                self._header_row.set_subtitle(
                    safe_markup_escape(
                        translate(
                            "ui.mod_details.configuration.variant_active",
                            variant=self._active_recipe.root_subfolder or "Root",
                        )
                    )
                )
            elif self._active_recipe.folder_mappings:
                self._btn_reset.set_tooltip_text(
                    translate("ui.mod_details.configuration.reset_default_tooltip")
                )
                count = len(self._active_recipe.folder_mappings)
                self._header_row.set_subtitle(
                    safe_markup_escape(
                        translate("ui.mod_details.configuration.folder_mapped_active", count=count)
                    )
                )
            elif self._active_recipe.recipe_type == RecipeType.FILE_FILTER:
                self._btn_reset.set_tooltip_text(
                    translate("ui.mod_details.configuration.reset_default_tooltip")
                )
                count = len(self._excluded_file_paths) or len(self._active_recipe.excluded_patterns)
                self._header_row.set_subtitle(
                    safe_markup_escape(
                        translate("ui.mod_details.configuration.filter_active", count=count)
                    )
                )
        elif self._is_fomod:
            self._header_row.set_subtitle(
                safe_markup_escape(translate("ui.mod_details.configuration.fomod_available"))
            )
        else:
            self._header_row.set_subtitle(
                safe_markup_escape(translate("ui.mod_details.configuration.default_config"))
            )

        # 1. FOMOD Row & Dedicated Button Row
        self._fomod_row.set_visible(self._is_fomod)
        self._fomod_btn_row.set_visible(self._is_fomod)

        # 2. Variant Row
        show_variants = (
            not self._is_fomod
            and not is_enabled
            and bool(self._detected_variants or has_active_variant_recipe)
        )
        if show_variants:
            variants_list = list(self._detected_variants)
            if (
                self._active_recipe
                and self._active_recipe.root_subfolder
                and self._active_recipe.root_subfolder not in variants_list
            ):
                variants_list.insert(0, self._active_recipe.root_subfolder)

            combo_items = [translate("ui.mod_details.configuration.no_variant")] + variants_list
            model = Gtk.StringList.new(combo_items)
            self._variant_signal_blocked = True
            self._variant_row.set_model(model)
            sel_idx = 0
            if self._active_recipe and self._active_recipe.root_subfolder in variants_list:
                sel_idx = variants_list.index(self._active_recipe.root_subfolder) + 1
            self._variant_row.set_selected(sel_idx)
            self._variant_signal_blocked = False
            self._variant_row.set_visible(True)
        else:
            self._variant_row.set_visible(False)

        # 3. Recipe Editor Row and dedicated Button Row
        staged_entries = getattr(item, "cached_staged_entries", None) or []
        can_edit_recipe = is_staged
        self._recipe_editor_row.set_subtitle(
            safe_markup_escape(self._build_recipe_summary_subtitle())
        )
        self._recipe_editor_row.set_visible(can_edit_recipe)
        self._recipe_editor_btn_row.set_visible(can_edit_recipe)

        # 4. Profile scope switch
        self._profile_signal_blocked = True
        is_profile_specific = bool(self._active_recipe and self._active_recipe.profile_id)
        self._profile_row.set_active(is_profile_specific)
        self._profile_signal_blocked = False
        has_toggleable_files = len([p for p in staged_entries if not p.endswith("/")]) >= 2
        self._profile_row.set_visible(
            bool(
                self._active_recipe
                or self._is_fomod
                or self._variant_row.get_visible()
                or can_edit_recipe
                or has_toggleable_files
            )
        )

        # Hide the entire section when there are no applicable controls (e.g. downloaded-only mod)
        self.set_visible(
            bool(
                self._active_recipe
                or self._is_fomod
                or self._variant_row.get_visible()
                or can_edit_recipe
                or has_toggleable_files
            )
        )

    def _on_open_recipe_editor_clicked(self, _btn: Gtk.Button) -> None:
        item = self._current_item
        if not item or not self._game_name:
            return
        root_win = self._get_root_window()
        if not root_win:
            return

        from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog

        def _on_applied(_recipe: StagingRecipe) -> None:
            if self._on_recipe_applied:
                self._on_recipe_applied()
            self.bind_item(self._current_item, self._game_name)
            if hasattr(root_win, "show_toast"):
                root_win.show_toast(
                    translate("ui.recipe_editor.recipe_applied_toast", title=item.title)
                )

        dlg = RecipeEditorDialog(
            parent=root_win,
            manager=self.manager,
            game_name=self._game_name,
            mod_item=item,
            on_applied_callback=_on_applied,
            default_profile_specific=self.is_profile_specific,
        )
        dlg.present()

    def _on_variant_selected(self, _combo: Adw.ComboRow, _pspec: Any) -> None:
        if self._variant_signal_blocked or not self._current_item:
            return
        sel_idx = self._variant_row.get_selected()
        variants_list = list(self._detected_variants)
        if (
            self._active_recipe
            and self._active_recipe.root_subfolder
            and self._active_recipe.root_subfolder not in variants_list
        ):
            variants_list.insert(0, self._active_recipe.root_subfolder)

        win = self._get_root_window()
        if not win or not hasattr(win, "mod_actions"):
            return

        is_profile = self._profile_row.get_active()

        def _on_done():
            if self._on_recipe_applied:
                self._on_recipe_applied()

        if sel_idx == 0:
            if self._active_recipe and self._active_recipe.root_subfolder in variants_list:
                current_idx = variants_list.index(self._active_recipe.root_subfolder) + 1
                self._variant_signal_blocked = True
                try:
                    self._variant_row.set_selected(current_idx)
                finally:
                    self._variant_signal_blocked = False
                self._confirm_reset_configuration()
        elif 0 < sel_idx <= len(variants_list):
            chosen_variant = variants_list[sel_idx - 1]
            if self._active_recipe and chosen_variant == self._active_recipe.root_subfolder:
                return
            win.mod_actions.apply_variant_selection(
                self._game_name,
                self._current_item,
                chosen_variant,
                profile_specific=is_profile,
                on_finished=_on_done,
            )

    def _on_rerun_fomod_clicked(self, _btn: Gtk.Button) -> None:
        win = self._get_root_window()
        if win and hasattr(win, "mod_actions") and self._current_item:
            win.mod_actions.rerun_fomod_installer(self._game_name, self._current_item)

    def _on_profile_scope_toggled(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        if self._profile_signal_blocked or not self._current_item:
            return
        # When no recipe exists yet, hold the switch state for the next recipe action
        # instead of firing a silent no-op database update.
        if self._active_recipe is None:
            return
        win = self._get_root_window()
        if win and hasattr(win, "mod_actions"):
            is_profile = row.get_active()

            def _on_done():
                if self._on_recipe_applied:
                    self._on_recipe_applied()

            win.mod_actions.toggle_recipe_profile_scope(
                self._game_name, self._current_item, is_profile, on_finished=_on_done
            )

    def _on_reset_clicked(self, _btn: Gtk.Button) -> None:
        self._confirm_reset_configuration()

    def _confirm_reset_configuration(self) -> None:
        item = self._current_item
        if not item:
            return
        win = self._get_root_window()
        if not win:
            return

        is_auto_tx = bool(self._active_recipe and self._active_recipe.is_auto_transformed)
        is_disabled_tx = bool(
            self._active_recipe and self._active_recipe.is_auto_transform_disabled
        )
        is_profile_override = bool(self._active_recipe and self._active_recipe.profile_id)
        has_both_scopes = is_profile_override and self._has_global_fallback
        profile_label = self._active_profile_name or translate(
            "ui.recipe_editor.default_profile_name"
        )

        if is_auto_tx:
            heading = translate("ui.mod_details.configuration.revert_auto_structure_title")
            body = translate(
                "ui.mod_details.configuration.revert_auto_structure_body",
                title=item.title,
            )
            action_label = translate("ui.mod_details.configuration.revert_auto_structure_action")
            appearance = Adw.ResponseAppearance.DESTRUCTIVE
            default_scope = "all"
        elif is_disabled_tx:
            heading = translate("ui.mod_details.configuration.enable_auto_structure_title")
            body = translate(
                "ui.mod_details.configuration.enable_auto_structure_body",
                title=item.title,
            )
            action_label = translate("ui.mod_details.configuration.enable_auto_structure_action")
            appearance = Adw.ResponseAppearance.DEFAULT
            default_scope = "all"
        elif has_both_scopes:
            heading = translate("ui.mod_details.configuration.reset_confirm_title")
            body = translate(
                "ui.mod_details.configuration.reset_confirm_scoped_body",
                title=item.title,
                profile=profile_label,
            )
            action_label = translate("ui.mod_details.configuration.reset_both_scopes_action")
            appearance = Adw.ResponseAppearance.DESTRUCTIVE
            default_scope = "all"
        elif is_profile_override:
            heading = translate("ui.mod_details.configuration.reset_confirm_title")
            body = translate(
                "ui.mod_details.configuration.reset_confirm_profile_only_body",
                title=item.title,
                profile=profile_label,
            )
            action_label = translate("ui.mod_details.configuration.reset_override_only_action")
            appearance = Adw.ResponseAppearance.DESTRUCTIVE
            default_scope = "profile_only"
        else:
            heading = translate("ui.mod_details.configuration.reset_confirm_title")
            body = translate(
                "ui.mod_details.configuration.reset_confirm_global_body",
                title=item.title,
            )
            action_label = translate("ui.mod_details.configuration.reset_confirm_action")
            appearance = Adw.ResponseAppearance.DESTRUCTIVE
            default_scope = "all"

        dialog = Adw.AlertDialog.new(heading, body)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        if has_both_scopes:
            dialog.add_response(
                "reset_profile",
                translate("ui.mod_details.configuration.reset_override_only_action"),
            )
        dialog.add_response("reset", action_label)
        dialog.set_response_appearance("reset", appearance)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        generation = self._bind_generation
        game_name = self._game_name

        def _on_response(dlg: Any, response: str) -> None:
            if (
                response in ("reset", "reset_profile")
                and self._bind_generation == generation
                and self._current_item is item
                and hasattr(win, "mod_actions")
            ):
                chosen_scope = "profile_only" if response == "reset_profile" else default_scope

                def _on_done():
                    if self._on_recipe_applied:
                        self._on_recipe_applied()

                if chosen_scope == "profile_only":
                    win.mod_actions.reset_mod_configuration(
                        game_name, item, on_finished=_on_done, scope="profile_only"
                    )
                else:
                    win.mod_actions.reset_mod_configuration(game_name, item, on_finished=_on_done)

        dialog.connect("response", _on_response)
        dialog.present(win)


def __getattr__(name: str) -> Any:
    if name == "get_mod_staging_dir":
        from dunamodmanager.core.staging import get_mod_staging_dir

        return get_mod_staging_dir
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
