"""Batch Requirement & Dependency Assignment Dialog for GTK 4 / libadwaita."""

import logging
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.search_picker import SearchPickerRow
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.mod_display import EXTERNAL_OR_MISSING_STATUS
from dunamodmanager.gui.utils.text_overflow import configure_action_row_overflow

logger = logging.getLogger(__name__)


class BatchAssignRequirementsDialog(Adw.Window):
    """Dialog to search, stage, and atomically assign requirements to multiple mods."""

    def __init__(
        self,
        parent: Gtk.Window,
        game_name: str,
        target_mods: list[Any],
        manager: ModManager | None = None,
        on_applied: Callable[[], None] | None = None,
        on_assigned: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.pop("on_applied", None)
        kwargs.pop("on_assigned", None)
        super().__init__(**kwargs)
        self.set_transient_for(parent)
        self.set_modal(True)
        self.game_name = game_name
        self.target_mods = target_mods
        self.manager = manager or ModManager()
        self.on_applied = on_assigned or on_applied

        self.target_mod_uids: list[str] = []
        self.target_titles: list[str] = []
        for m in target_mods:
            mid = getattr(m, "mod_uid", None) or (m.get("mod_uid") if isinstance(m, dict) else None)
            title = getattr(m, "title", None) or (m.get("title") if isinstance(m, dict) else None)
            if mid:
                self.target_mod_uids.append(str(mid))
                self.target_titles.append(str(title or f"Mod #{mid}"))

        self.set_title(
            f"{translate('ui.batch_requirements.window_title')} ({len(self.target_mod_uids)})"
        )
        self.set_default_size(520, 620)
        self.set_size_request(440, 400)
        bind_escape_to_close(self)
        self._closed = False
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        self._staged_requirements: list[dict[str, Any]] = []
        self._staged_row_widgets: list[Adw.ActionRow] = []

        # UI Layout
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(main_box)

        # Header Bar
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        btn_cancel.connect("clicked", lambda _b: self.close())
        header.pack_start(btn_cancel)

        self.btn_apply = Gtk.Button(label=translate("ui.batch_requirements.assign_btn"))
        self.btn_apply.add_css_class("suggested-action")
        self.btn_apply.set_sensitive(False)
        self.btn_apply.connect("clicked", self._on_apply_clicked)
        header.pack_end(self.btn_apply)
        main_box.append(header)

        # Content Page
        page = Adw.PreferencesPage()
        main_box.append(page)

        # Target Mods Group
        targets_group = Adw.PreferencesGroup(
            title=translate("ui.batch_requirements.target_mods_title"),
            description=translate_markup(
                "ui.batch_requirements.target_mods_desc", count=len(self.target_mod_uids)
            ),
        )
        page.add(targets_group)

        summary_subtitle = ", ".join(self.target_titles[:4])
        if len(self.target_titles) > 4:
            summary_subtitle += translate(
                "ui.dependency_graph.multi_selected_more", count=len(self.target_titles) - 4
            )

        target_row = Adw.ActionRow(
            title=translate_markup(
                "ui.batch_requirements.target_mods_count", count=len(self.target_mod_uids)
            ),
            subtitle=safe_markup_escape(summary_subtitle),
        )
        targets_group.add(target_row)

        # Search & Add Group
        search_group = Adw.PreferencesGroup(
            title=translate("ui.batch_requirements.search_title"),
            description=translate("ui.batch_requirements.search_desc"),
        )
        page.add(search_group)

        self.selected_cand: dict[str, Any] | None = None

        def _on_cand_selected(chosen: dict[str, Any]) -> None:
            self.selected_cand = chosen
            self.add_btn.set_sensitive(True)

        self.picker_row = SearchPickerRow(
            placeholder_text=translate("ui.batch_requirements.search_placeholder"),
            items=[],
            on_item_selected=_on_cand_selected,
        )
        search_group.add(self.picker_row)

        # Load candidate search list asynchronously in background
        def _candidates_ready(items: Any) -> None:
            if not self._closed:
                self.picker_row.set_items(items)

        run_in_background(self._build_candidates_list, _candidates_ready)

        add_box_row = Adw.ActionRow(
            title=translate("ui.batch_requirements.stage_row_title"),
            subtitle=translate("ui.batch_requirements.stage_row_subtitle"),
        )
        self.add_btn = Gtk.Button(label=translate("ui.batch_requirements.stage_btn"))
        self.add_btn.set_valign(Gtk.Align.CENTER)
        self.add_btn.set_sensitive(False)
        self.add_btn.connect("clicked", self._on_stage_clicked)
        add_box_row.add_suffix(self.add_btn)
        search_group.add(add_box_row)

        # Staged Queue Group
        self.queue_group = Adw.PreferencesGroup(
            title=translate("ui.batch_requirements.staged_title"),
            description=translate("ui.batch_requirements.staged_desc"),
        )
        page.add(self.queue_group)

        self.empty_label = Gtk.Label(label=translate("ui.batch_requirements.staged_empty"))
        self.empty_label.add_css_class("dim-label")
        self.empty_label.set_margin_top(16)
        self.empty_label.set_margin_bottom(16)
        self.queue_group.add(self.empty_label)

    def _on_close_request(self, *_args: Any) -> bool:
        self._closed = True
        return False

    def _on_destroy(self, *_args: Any) -> None:
        self._closed = True

    def _build_candidates_list(self) -> list[dict[str, Any]]:
        game_dom = get_game_domain(self.game_name)

        local_mods = self.manager.db.get_installed_mod_summaries(game_dom)
        unresolved = self.manager.get_unresolved_external_requirements(self.game_name)

        seen_ids = set(self.target_mod_uids)
        cands: list[dict[str, Any]] = []

        for m in local_mods:
            mid = str(m.get("mod_uid") or "")
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                prov_id = m.get("provider_mod_id")
                fallback_id = prov_id or mid
                title = str(m.get("title") or f"Mod #{fallback_id}")
                cands.append(
                    {
                        "mod_uid": mid,
                        "provider_mod_id": prov_id,
                        "source": m.get("source"),
                        "title": title,
                        "name": title,
                        "status": str(m.get("status") or ModStatus.INSTALLED),
                    }
                )

        for u in unresolved:
            mid = str(u.get("mod_uid") or "")
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                prov_id = u.get("provider_mod_id")
                fallback_id = prov_id or mid
                title = str(u.get("title") or u.get("name") or f"Mod #{fallback_id}")
                cands.append(
                    {
                        "mod_uid": mid,
                        "provider_mod_id": prov_id,
                        "source": u.get("source"),
                        "title": title,
                        "name": title,
                        "status": EXTERNAL_OR_MISSING_STATUS,
                    }
                )

        return cands

    def _on_stage_clicked(self, _btn: Gtk.Button) -> None:
        if not self.selected_cand:
            return
        cand = self.selected_cand
        cand_id = str(cand.get("mod_uid") or "")
        if any(str(r["mod_uid"]) == cand_id for r in self._staged_requirements):
            return

        prov_id = cand.get("provider_mod_id")
        fallback_id = prov_id or cand_id
        item_dict = {
            "mod_uid": cand_id,
            "provider_mod_id": prov_id,
            "title": str(cand.get("title") or f"Mod #{fallback_id}"),
            "is_optional": False,
        }
        self._staged_requirements.append(item_dict)
        self._render_queue()
        self.add_btn.set_sensitive(False)
        self.btn_apply.set_sensitive(True)

    def _render_queue(self) -> None:
        self.empty_label.set_visible(len(self._staged_requirements) == 0)

        # Clear previously rendered rows from queue_group
        for row in self._staged_row_widgets:
            self.queue_group.remove(row)
        self._staged_row_widgets.clear()

        for req in self._staged_requirements:
            r_id = req["mod_uid"]
            r_disp = req.get("provider_mod_id") or r_id
            r_title = req["title"]

            row = Adw.ActionRow()
            configure_action_row_overflow(
                row,
                title=r_title,
                subtitle=translate("ui.batch_requirements.nexus_id_format", mod_id=r_disp),
                title_lines=1,
                subtitle_lines=1,
            )

            # Optional switch
            opt_label_text = translate("ui.batch_requirements.optional_label")
            opt_tooltip = translate("ui.batch_requirements.optional_tooltip")
            opt_accessible_label = f"{opt_label_text}: {r_title}"
            opt_label = Gtk.Label(label=opt_label_text)
            opt_label.add_css_class("dim-label")
            opt_label.set_valign(Gtk.Align.CENTER)
            opt_label.update_property([Gtk.AccessibleProperty.LABEL], [opt_accessible_label])

            opt_switch = Gtk.Switch()
            opt_switch.set_valign(Gtk.Align.CENTER)
            opt_switch.set_active(req["is_optional"])
            opt_switch.set_tooltip_text(opt_tooltip)
            opt_switch.update_relation(
                [Gtk.AccessibleRelation.LABELLED_BY],
                [Gtk.AccessibleList.new_from_list([opt_label])],
            )
            opt_switch.update_property(
                [Gtk.AccessibleProperty.LABEL],
                [opt_accessible_label],
            )

            def _on_opt_toggled(sw: Gtk.Switch, _pspec: Any, r_ref=req) -> None:
                r_ref["is_optional"] = sw.get_active()

            opt_switch.connect("notify::active", _on_opt_toggled)

            row.add_suffix(opt_label)
            row.add_suffix(opt_switch)

            # Remove from the pending queue
            remove_tip = translate("ui.batch_requirements.remove_tooltip")
            del_btn = icons.create_symbolic_button(
                icons.REMOVE_FROM_QUEUE,
                css_classes=["destructive-action"],
                tooltip_text=remove_tip,
            )
            del_btn.set_valign(Gtk.Align.CENTER)

            def _on_remove(_btn: Gtk.Button, target_id=r_id) -> None:
                self._staged_requirements = [
                    r for r in self._staged_requirements if r["mod_uid"] != target_id
                ]
                self._render_queue()
                self.btn_apply.set_sensitive(len(self._staged_requirements) > 0)

            del_btn.connect("clicked", _on_remove)
            row.add_suffix(del_btn)

            self.queue_group.add(row)
            self._staged_row_widgets.append(row)

    def _on_apply_clicked(self, _btn: Gtk.Button) -> None:
        if not self._staged_requirements or not self.target_mod_uids:
            return

        self.btn_apply.set_sensitive(False)
        staged_snapshot = list(self._staged_requirements)
        target_ids = list(self.target_mod_uids)

        def _task() -> None:
            for req in staged_snapshot:
                self.manager.add_custom_requirements_batch(
                    self.game_name,
                    target_ids,
                    req["mod_uid"],
                    req_mod_name=req["title"],
                    is_optional=req["is_optional"],
                )

        def _on_done(_res: Any) -> None:
            if self._closed:
                return
            for m in self.target_mods:
                if hasattr(m, "invalidate_requirements_cache"):
                    m.invalidate_requirements_cache()
            if self.on_applied:
                self.on_applied()
            self.close()

        def _on_error(err: Exception) -> None:
            if self._closed:
                return
            logger.error("Failed applying batch requirements: %s", err, exc_info=True)
            self.btn_apply.set_sensitive(True)

        run_in_background(_task, _on_done, _on_error)
