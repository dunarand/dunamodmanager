"""Collapsible, path-compressed file tree widget supporting read-only and toggle modes."""

from __future__ import annotations

import weakref
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")

from gi.repository import Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.file_icons import get_file_icon_name
from dunamodmanager.gui.mod_details.utils import build_nested_file_tree
from dunamodmanager.gui.utils.markup import sanitize_display_text
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_label_overflow


def _compress_directory_chain(key: str, node: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Collapse single-child directory chains (e.g. archive/pc/mod) into one display segment."""
    display_key = key
    current = node
    while isinstance(current, dict) and len(current) == 1:
        only_key, only_val = next(iter(current.items()))
        if isinstance(only_val, dict):
            display_key = f"{display_key}/{only_key}"
            current = only_val
        else:
            break
    return display_key, current


def _apply_excluded_label_style(label: Gtk.Label, excluded: bool) -> None:
    """Apply dimmed strikethrough styling to excluded file labels."""
    if excluded:
        label.add_css_class("dim-label")
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_strikethrough_new(True))
        label.set_attributes(attrs)
    else:
        label.remove_css_class("dim-label")
        label.set_attributes(None)


class FileStructureWidget(Gtk.Box):
    """Collapsible, path-compressed tree view representing archive or staged files.

    Supports both read-only inspection and interactive per-file / per-folder checkboxes
    with 3-state folder indicators, dimmed excluded files, and lazy subtree materialization.
    """

    INITIAL_FILE_LIMIT = 60

    def __init__(self, paths: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.set_spacing(2)
        self.set_margin_start(4)
        self.set_margin_end(4)
        self.set_margin_top(4)
        self.set_margin_bottom(4)
        self._cleaned_up: bool = False
        self._render_generation: int = 0
        self._signal_connections: dict[tuple[int, int], tuple[Any, int]] = {}
        self._deferred_subtrees: dict[
            Gtk.Expander, tuple[dict[str, Any], int, int | None, int, str]
        ] = {}
        self._pending_all_paths: list[str] | None = None

        # Interactive toggle state
        self._selectable: bool = False
        self._all_file_paths: list[str] = []
        self._excluded_paths: set[str] = set()
        self._on_exclusions_changed: Callable[[set[str]], None] | None = None
        self._syncing_checks: bool = False
        self._file_checks: dict[str, tuple[Gtk.CheckButton, Gtk.Label]] = {}
        self._folder_checks: dict[str, tuple[Gtk.CheckButton, Gtk.Label, list[str]]] = {}

        self._destroy_handler_id: int = self.connect("destroy", self._on_destroy)
        if paths is not None:
            self.set_paths(paths)

    @property
    def is_cleaned_up(self) -> bool:
        return self._cleaned_up

    def _on_destroy(self, *_args: Any) -> None:
        if not self.__dict__ or self._cleaned_up:
            return
        self._cleaned_up = True
        self._render_generation += 1
        self._disconnect_all_child_signals()
        self._deferred_subtrees.clear()
        self._pending_all_paths = None
        self._file_checks.clear()
        self._folder_checks.clear()
        self._on_exclusions_changed = None
        self._destroy_handler_id = 0

    def _connect_child_signal(self, owner: Any, signal_name: str, callback: Any) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections[(id(owner), handler_id)] = (owner, handler_id)
        return handler_id

    def _disconnect_child_signal(self, owner: Any, handler_id: int) -> None:
        self._signal_connections.pop((id(owner), handler_id), None)
        if handler_id and owner.handler_is_connected(handler_id):
            owner.disconnect(handler_id)

    def _disconnect_all_child_signals(self) -> None:
        connections = list(self._signal_connections.values())
        self._signal_connections.clear()
        for owner, handler_id in connections:
            if handler_id and hash(owner) != 0 and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)

    def _clear_children(self) -> None:
        self._render_generation += 1
        self._disconnect_all_child_signals()
        self._deferred_subtrees.clear()
        self._pending_all_paths = None
        self._file_checks.clear()
        self._folder_checks.clear()
        child = self.get_first_child()
        while child:
            next_child = child.get_next_sibling()
            self.remove(child)
            child = next_child

    def cleanup(self) -> None:
        """Idempotently disconnect owned handlers and release children and deferred data."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._clear_children()
        self._on_exclusions_changed = None
        self._all_file_paths = []
        self._excluded_paths.clear()
        if self._destroy_handler_id and self.handler_is_connected(self._destroy_handler_id):
            self.disconnect(self._destroy_handler_id)
        self._destroy_handler_id = 0

    def set_paths(
        self,
        paths: list[str],
        *,
        selectable: bool = False,
        excluded_paths: set[str] | None = None,
        on_exclusions_changed: Callable[[set[str]], None] | None = None,
    ) -> None:
        """Render the file hierarchy, optionally with interactive exclusion checkboxes."""
        if self._cleaned_up:
            return
        self._clear_children()

        self._selectable = bool(selectable)
        self._on_exclusions_changed = on_exclusions_changed

        # Normalize paths and extract actual file entries (filtering out directory markers)
        norm_file_paths: list[str] = []
        seen_files: set[str] = set()
        for raw in paths:
            if not raw or raw.endswith(("/", "\\")):
                continue
            norm = raw.replace("\\", "/").strip("/")
            if norm and norm not in seen_files:
                seen_files.add(norm)
                norm_file_paths.append(norm)
        norm_file_paths.sort()

        self._all_file_paths = norm_file_paths
        self._excluded_paths = {
            p.replace("\\", "/").strip("/")
            for p in (excluded_paths or set())
            if p.replace("\\", "/").strip("/") in seen_files
        }

        effective_paths = norm_file_paths if norm_file_paths else list(paths)

        if not effective_paths:
            empty_lbl = Gtk.Label(label=translate("ui.mod_details.file_structure_empty"))
            empty_lbl.add_css_class("dim-label")
            empty_lbl.set_margin_top(8)
            empty_lbl.set_margin_bottom(8)
            self.append(empty_lbl)
            return

        if len(effective_paths) > self.INITIAL_FILE_LIMIT:
            truncated = effective_paths[: self.INITIAL_FILE_LIMIT]
            tree = build_nested_file_tree(truncated)
            self._build_ui_nodes(tree, self, depth=0, prefix="")

            more_btn = Gtk.Button()
            more_btn.add_css_class("flat")
            more_btn.set_margin_top(8)
            more_btn.set_margin_bottom(8)
            more_lbl = Gtk.Label(
                label=translate(
                    "ui.mod_details.showing_first_files",
                    count=self.INITIAL_FILE_LIMIT,
                    total=len(effective_paths),
                )
            )
            more_lbl.set_wrap(True)
            more_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            more_lbl.set_justify(Gtk.Justification.CENTER)
            more_btn.set_child(more_lbl)
            self._pending_all_paths = list(effective_paths)
            widget_ref = weakref.ref(self)
            gen = self._render_generation

            def _on_show_all_clicked(_btn: Gtk.Button) -> None:
                owner = widget_ref()
                if owner is None or owner._cleaned_up or owner._render_generation != gen:
                    return
                pending_paths = owner._pending_all_paths
                if pending_paths is None:
                    return
                owner._show_all_paths(pending_paths)

            self._connect_child_signal(more_btn, "clicked", _on_show_all_clicked)
            self.append(more_btn)
        else:
            tree = build_nested_file_tree(effective_paths)
            self._build_ui_nodes(tree, self, depth=0, prefix="")

    def _show_all_paths(self, paths: list[str]) -> None:
        if self._cleaned_up:
            return
        all_paths = list(paths)
        self._clear_children()
        tree = build_nested_file_tree(all_paths)
        self._build_ui_nodes(tree, self, depth=0, lazy_from_depth=1, prefix="")

    def _populate_deferred_subtree(self, expander: Gtk.Expander) -> None:
        if self._cleaned_up:
            return
        deferred = self._deferred_subtrees.pop(expander, None)
        if deferred is None:
            return
        subtree, next_depth, lazy_from_depth, handler_id, prefix = deferred
        self._disconnect_child_signal(expander, handler_id)
        sub_box = expander.get_child()
        if isinstance(sub_box, Gtk.Box):
            self._build_ui_nodes(
                subtree, sub_box, next_depth, lazy_from_depth=lazy_from_depth, prefix=prefix
            )

    def _files_under_prefix(self, folder_prefix: str) -> list[str]:
        """Return all file paths residing under folder_prefix across the complete file list."""
        needle = f"{folder_prefix}/"
        return [p for p in self._all_file_paths if p.startswith(needle)]

    def _sync_folder_check_visual(self, folder_prefix: str) -> None:
        entry = self._folder_checks.get(folder_prefix)
        if entry is None:
            return
        check, count_lbl, files = entry
        total = len(files)
        active = sum(1 for p in files if p not in self._excluded_paths)
        self._syncing_checks = True
        try:
            if total == 0 or active == 0:
                check.set_inconsistent(False)
                check.set_active(False)
            elif active == total:
                check.set_inconsistent(False)
                check.set_active(True)
            else:
                check.set_active(False)
                check.set_inconsistent(True)
        finally:
            self._syncing_checks = False
        count_lbl.set_text(f"{active}/{total}")
        count_lbl.set_tooltip_text(
            translate(
                "ui.mod_details.configuration.folder_toggle_tooltip",
                active=active,
                total=total,
            )
        )

    def _sync_all_materialized_checks(self) -> None:
        self._syncing_checks = True
        try:
            for path, (check, label) in self._file_checks.items():
                is_excluded = path in self._excluded_paths
                check.set_active(not is_excluded)
                _apply_excluded_label_style(label, is_excluded)
                clean_path = sanitize_display_text(path)
                if is_excluded:
                    label.set_tooltip_text(
                        f"{clean_path}\n"
                        f"{translate('ui.mod_details.configuration.file_excluded_tooltip')}"
                    )
                else:
                    label.set_tooltip_text(clean_path)
        finally:
            self._syncing_checks = False

        for folder_prefix in list(self._folder_checks):
            self._sync_folder_check_visual(folder_prefix)

    def _notify_exclusions_changed(self) -> None:
        cb = self._on_exclusions_changed
        if cb is not None:
            cb(set(self._excluded_paths))

    def set_file_active(self, rel_path: str, active: bool) -> None:
        """Programmatically include or exclude a single file path."""
        if self._cleaned_up or not self._selectable:
            return
        norm = rel_path.replace("\\", "/").strip("/")
        if active:
            self._excluded_paths.discard(norm)
        else:
            self._excluded_paths.add(norm)
        self._sync_all_materialized_checks()
        self._notify_exclusions_changed()

    def set_folder_active(self, folder_prefix: str, active: bool) -> None:
        """Programmatically include or exclude every file under folder_prefix."""
        if self._cleaned_up or not self._selectable:
            return
        norm = folder_prefix.replace("\\", "/").strip("/")
        descendants = self._files_under_prefix(norm)
        if active:
            self._excluded_paths.difference_update(descendants)
        else:
            self._excluded_paths.update(descendants)
        self._sync_all_materialized_checks()
        self._notify_exclusions_changed()

    def select_all(self) -> None:
        """Mark every file in the tree active (clear exclusions)."""
        if self._cleaned_up or not self._selectable:
            return
        self._excluded_paths.clear()
        self._sync_all_materialized_checks()
        self._notify_exclusions_changed()

    def deselect_all(self) -> None:
        """Mark every file in the tree excluded."""
        if self._cleaned_up or not self._selectable:
            return
        self._excluded_paths.update(self._all_file_paths)
        self._sync_all_materialized_checks()
        self._notify_exclusions_changed()

    def get_file_counts(self) -> tuple[int, int]:
        """Return (active_count, total_file_count)."""
        total = len(self._all_file_paths)
        active = sum(1 for p in self._all_file_paths if p not in self._excluded_paths)
        return active, total

    def _build_ui_nodes(
        self,
        node: dict[str, Any],
        container: Gtk.Box,
        depth: int,
        *,
        lazy_from_depth: int | None = None,
        prefix: str = "",
    ) -> None:
        sorted_keys = sorted(node.keys(), key=lambda k: (node[k] is None, k.lower()))
        widget_ref = weakref.ref(self)
        gen = self._render_generation

        for key in sorted_keys:
            val = node[key]
            is_dir = isinstance(val, dict)

            if is_dir:
                display_key, compressed_val = _compress_directory_chain(key, val)
                full_dir_path = f"{prefix}/{display_key}" if prefix else display_key

                expander = Gtk.Expander()
                defer_children = (
                    lazy_from_depth is not None
                    and depth >= lazy_from_depth
                    and bool(compressed_val)
                )
                expander.set_expanded(not defer_children)

                header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                header_box.set_margin_start(depth * 10)
                header_box.set_hexpand(True)

                if self._selectable:
                    descendants = self._files_under_prefix(full_dir_path)
                    folder_check = Gtk.CheckButton()
                    folder_check.set_valign(Gtk.Align.CENTER)
                    folder_check.update_property(
                        [Gtk.AccessibleProperty.LABEL], [sanitize_display_text(full_dir_path)]
                    )

                    count_lbl = Gtk.Label()
                    count_lbl.add_css_class("dim-label")
                    count_lbl.add_css_class("caption")
                    count_lbl.set_valign(Gtk.Align.CENTER)

                    self._folder_checks[full_dir_path] = (folder_check, count_lbl, descendants)
                    self._sync_folder_check_visual(full_dir_path)

                    def _on_folder_check_toggled(
                        btn: Gtk.CheckButton, dir_path: str = full_dir_path
                    ) -> None:
                        owner = widget_ref()
                        if (
                            owner is None
                            or owner._cleaned_up
                            or owner._render_generation != gen
                            or owner._syncing_checks
                        ):
                            return
                        owner.set_folder_active(dir_path, btn.get_active())

                    self._connect_child_signal(folder_check, "toggled", _on_folder_check_toggled)
                    header_box.append(folder_check)
                else:
                    count_lbl = None

                icon_name = icons.FOLDER if compressed_val else icons.FOLDER_EMPTY
                icon = icons.create_symbolic_icon(icon_name, ["accent"])
                icon.set_valign(Gtk.Align.CENTER)
                header_box.append(icon)

                name_lbl = Gtk.Label()
                name_lbl.add_css_class("heading")
                name_lbl.set_xalign(0.0)
                configure_label_overflow(
                    name_lbl,
                    display_key,
                    kind=TextKind.IDENTIFIER,
                    hexpand=True,
                    tooltip=full_dir_path,
                )
                header_box.append(name_lbl)

                if count_lbl is not None:
                    header_box.append(count_lbl)

                expander.set_label_widget(header_box)

                sub_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                expander.set_child(sub_box)

                if defer_children:

                    def _on_expander_notify(exp: Gtk.Expander, _pspec: Any) -> None:
                        owner = widget_ref()
                        if owner is None or owner._cleaned_up or owner._render_generation != gen:
                            return
                        if exp.get_expanded():
                            owner._populate_deferred_subtree(exp)

                    handler_id = self._connect_child_signal(
                        expander, "notify::expanded", _on_expander_notify
                    )
                    self._deferred_subtrees[expander] = (
                        compressed_val,
                        depth + 1,
                        lazy_from_depth,
                        handler_id,
                        full_dir_path,
                    )
                else:
                    self._build_ui_nodes(
                        compressed_val,
                        sub_box,
                        depth + 1,
                        lazy_from_depth=lazy_from_depth,
                        prefix=full_dir_path,
                    )

                container.append(expander)
            else:
                full_file_path = f"{prefix}/{key}" if prefix else key
                is_excluded = self._selectable and (full_file_path in self._excluded_paths)

                row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                row_box.set_margin_start(depth * 10 + (12 if self._selectable else 18))
                row_box.set_margin_top(2)
                row_box.set_margin_bottom(2)

                file_check: Gtk.CheckButton | None = None
                if self._selectable:
                    file_check = Gtk.CheckButton()
                    file_check.set_valign(Gtk.Align.CENTER)
                    file_check.set_active(not is_excluded)
                    file_check.update_property(
                        [Gtk.AccessibleProperty.LABEL], [sanitize_display_text(full_file_path)]
                    )
                    row_box.append(file_check)

                icon = icons.create_symbolic_icon(get_file_icon_name(key), ["dim-label"])
                icon.set_valign(Gtk.Align.CENTER)
                row_box.append(icon)

                clean_full = sanitize_display_text(full_file_path)
                file_tip = (
                    f"{clean_full}\n"
                    f"{translate('ui.mod_details.configuration.file_excluded_tooltip')}"
                    if is_excluded
                    else clean_full
                )
                name_lbl = Gtk.Label()
                name_lbl.set_xalign(0.0)
                configure_label_overflow(
                    name_lbl,
                    key,
                    kind=TextKind.IDENTIFIER,
                    hexpand=True,
                    tooltip=file_tip,
                )
                if is_excluded:
                    _apply_excluded_label_style(name_lbl, True)
                row_box.append(name_lbl)

                if file_check is not None:
                    self._file_checks[full_file_path] = (file_check, name_lbl)

                    def _on_file_check_toggled(
                        btn: Gtk.CheckButton, file_path: str = full_file_path
                    ) -> None:
                        owner = widget_ref()
                        if (
                            owner is None
                            or owner._cleaned_up
                            or owner._render_generation != gen
                            or owner._syncing_checks
                        ):
                            return
                        owner.set_file_active(file_path, btn.get_active())

                    self._connect_child_signal(file_check, "toggled", _on_file_check_toggled)

                container.append(row_box)

    def expand_all(self) -> None:
        if self._cleaned_up:
            return
        while self._deferred_subtrees:
            for exp in list(self._deferred_subtrees):
                self._populate_deferred_subtree(exp)
        self._set_all_expanded(True)

    def collapse_all(self) -> None:
        if self._cleaned_up:
            return
        self._set_all_expanded(False)

    def _set_all_expanded(self, expanded: bool) -> None:
        def _walk(w: Gtk.Widget) -> None:
            if isinstance(w, Gtk.Expander):
                w.set_expanded(expanded)
                ch = w.get_child()
                if ch:
                    _walk(ch)
            child = w.get_first_child()
            while child:
                _walk(child)
                child = child.get_next_sibling()

        _walk(self)


__all__ = ["FileStructureWidget"]
