"""Unified modal dialogs for adding mods from external providers (GitHub, Thunderstore)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
from gi.repository import Adw, Gio, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import JAVA_MOD_EXTENSION
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.utils.strings import (
    parse_github_release_tag,
    parse_github_repo_url,
    parse_thunderstore_package_url,
)
from dunamodmanager.gui.constants import DIALOG_SIZE_STANDARD
from dunamodmanager.gui.utils.async_helpers import is_window_game_current, run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_combo_row_overflow

logger = logging.getLogger(__name__)

SUPPORTED_ARCHIVE_PATTERNS = [
    "*.zip",
    "*.7z",
    "*.rar",
    "*.tar",
    "*.tar.gz",
    "*.tgz",
    "*.tar.bz2",
    "*.tar.xz",
]


@dataclass(frozen=True)
class _ProviderDialogTexts:
    """Localized static and parameterized labels for a provider mod dialog."""

    title: str
    url_group_title: str
    url_group_desc: str
    url_row_title: str
    fetch_btn: str
    fetching_btn: str
    summary_group_title: str
    name_row_title: str
    author_row_title: str
    source_group_title: str
    mode_local_subtitle: str
    local_path_row_title: str
    local_path_none: str
    browse_archive_btn: str
    browse_folder_btn: str
    download_btn: str
    add_local_btn: str
    already_downloaded_btn: str
    invalid_url_toast: str
    fetch_failed_toast: Callable[[str], str]
    download_started_toast: Callable[[str], str]
    download_failed_toast: Callable[[str], str]


def _extract_asset_id(asset: Any) -> str | None:
    raw = (
        (asset.get("file_id") or asset.get("asset_id"))
        if isinstance(asset, dict)
        else (getattr(asset, "asset_id", "") or getattr(asset, "file_id", ""))
    )
    return str(raw or "") or None


def _extract_asset_name(asset: Any) -> str | None:
    raw = (
        (asset.get("file_name") or asset.get("name"))
        if isinstance(asset, dict)
        else (getattr(asset, "name", "") or getattr(asset, "file_name", ""))
    )
    return str(raw or "") or None


def _resolve_thunderstore_community(game_id: str, parsed_community: str | None) -> str | None:
    if parsed_community:
        return parsed_community
    plugin = plugin_registry.find_plugin(game_id) or plugin_registry.get_plugin(game_id)
    if plugin:
        return getattr(plugin, "thunderstore_community", None)
    return None


def _run_provider_confirm_state_check(
    dialog: Any,
    *,
    source_type: ModSourceType,
    url_provider_mod_id: str,
    check_downloaded: Callable[[str], str | None],
    selection_combo: Any,
    download_btn_label: str,
    already_downloaded_btn_label: str,
    already_downloaded_subtitle: Callable[[str], str],
    reset_subtitle: str,
    fetch_failed_toast: Callable[[str], str],
    log_label: str,
    generation: int,
) -> None:
    """Shared async already-downloaded check for GitHub and Thunderstore dialogs."""
    provider_mod_id = getattr(dialog.fetched_summary, "provider_mod_id", None)
    if provider_mod_id and provider_mod_id.casefold() != url_provider_mod_id.casefold():
        dialog.confirm_btn.set_sensitive(False)
        return

    reference = ProviderModReference(
        get_game_domain(dialog.game_id),
        source_type,
        provider_mod_id or url_provider_mod_id,
    )
    dialog.confirm_btn.set_sensitive(False)

    def _task() -> str | None:
        identity = dialog.manager.db.identities.get_by_provider(reference)
        if identity is None:
            return None
        return check_downloaded(identity.mod_uid)

    def _on_success(downloaded_file: str | None) -> None:
        if dialog._closed or generation != dialog._confirm_generation:
            return
        dialog.confirm_btn.set_sensitive(not bool(downloaded_file))
        if downloaded_file:
            dialog.confirm_btn.set_label(already_downloaded_btn_label)
            selection_combo.set_subtitle(already_downloaded_subtitle(downloaded_file))
        else:
            dialog.confirm_btn.set_label(download_btn_label)
            selection_combo.set_subtitle(reset_subtitle)

    def _on_error(err: Exception) -> None:
        if dialog._closed or generation != dialog._confirm_generation:
            return
        dialog.confirm_btn.set_label(download_btn_label)
        dialog.confirm_btn.set_sensitive(True)
        selection_combo.set_subtitle(reset_subtitle)
        logger.error("Could not check %s download", log_label, exc_info=err)
        dialog._show_dialog_toast(fetch_failed_toast(str(err)))

    run_in_background(_task, _on_success, _on_error)


class ProviderModDialog(Adw.Window):
    """Base modal dialog for adding a mod from an external provider or linking a local archive."""

    def __init__(
        self,
        controller: Any,
        game_id: str,
        parent: Gtk.Window | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._texts = self._build_texts()
        self.controller: Any = controller
        self.window: Any = getattr(controller, "window", parent)
        self.manager: Any = getattr(controller, "manager", None)
        self.game_id = game_id
        self.fetched_summary: Any = None
        self._confirm_generation = 0
        self._fetch_generation = 0
        self._closed = False
        self._confirming = False
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_close_request)
        self.selected_local_path: Path | None = None
        self._init_provider_state()

        if parent:
            self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title(self._texts.title)
        self.set_default_size(*DIALOG_SIZE_STANDARD)
        self.set_size_request(460, 380)
        bind_escape_to_close(self)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast_overlay.set_child(box)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        box.append(header)

        page = Adw.PreferencesPage()
        page.set_vexpand(True)
        box.append(page)

        # 1. URL / Slug Group
        url_group = Adw.PreferencesGroup(
            title=self._texts.url_group_title,
            description=self._texts.url_group_desc,
        )
        page.add(url_group)

        self.url_row = Adw.EntryRow(title=self._texts.url_row_title)
        self.fetch_btn = Gtk.Button(label=self._texts.fetch_btn)
        self.fetch_btn.set_valign(Gtk.Align.CENTER)
        self.fetch_btn.add_css_class("suggested-action")
        self.fetch_btn.connect("clicked", self._on_fetch_clicked)
        self.url_row.add_suffix(self.fetch_btn)
        self.url_row.connect("apply", self._on_fetch_clicked)
        url_group.add(self.url_row)

        # 2. Fetched Summary & Selection Group
        self.summary_group = Adw.PreferencesGroup(title=self._texts.summary_group_title)
        self.summary_group.set_visible(False)
        page.add(self.summary_group)

        self.name_row = Adw.EntryRow(title=self._texts.name_row_title)
        self.summary_group.add(self.name_row)

        self.author_row = Adw.ActionRow(title=self._texts.author_row_title, subtitle="")
        self.summary_group.add(self.author_row)

        self._build_selection_rows()

        # 3. Optional Local Archive/Folder Link Group
        self.source_group = Adw.PreferencesGroup(
            title=self._texts.source_group_title,
            description=self._texts.mode_local_subtitle,
        )
        page.add(self.source_group)

        self.local_path_row = Adw.ActionRow(
            title=self._texts.local_path_row_title,
            subtitle=self._texts.local_path_none,
        )
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_box.set_valign(Gtk.Align.CENTER)

        self.browse_archive_btn = Gtk.Button(label=self._texts.browse_archive_btn)
        self.browse_archive_btn.set_valign(Gtk.Align.CENTER)
        self.browse_archive_btn.connect("clicked", self._on_browse_archive_clicked)
        btn_box.append(self.browse_archive_btn)

        self.browse_folder_btn = Gtk.Button(label=self._texts.browse_folder_btn)
        self.browse_folder_btn.set_valign(Gtk.Align.CENTER)
        self.browse_folder_btn.connect("clicked", self._on_browse_folder_clicked)
        btn_box.append(self.browse_folder_btn)

        self.local_path_row.add_suffix(btn_box)
        self.source_group.add(self.local_path_row)

        # Action Bar
        action_bar = Gtk.ActionBar()
        self.cancel_btn = Gtk.Button(label=translate("ui.common.cancel"))
        self.cancel_btn.connect("clicked", lambda _: self.close())

        self.confirm_btn = Gtk.Button(label=self._texts.download_btn)
        self.confirm_btn.add_css_class("suggested-action")
        self.confirm_btn.set_sensitive(False)
        self.confirm_btn.connect("clicked", self._on_confirm_clicked)

        action_bar.pack_end(self.confirm_btn)
        action_bar.pack_end(self.cancel_btn)
        box.append(action_bar)

        self.url_row.connect("notify::text", self._on_url_text_changed)

    def _build_texts(self) -> _ProviderDialogTexts:
        raise NotImplementedError

    def _init_provider_state(self) -> None:
        pass

    def _build_selection_rows(self) -> None:
        raise NotImplementedError

    def _parse_url(self, url: str) -> Any:
        raise NotImplementedError

    def _fetch_summary_in_background(self, url: str, parsed: Any) -> Any:
        raise NotImplementedError

    def _ingest_local_in_background(
        self,
        local_path: Path,
        url: str,
        custom_name: str | None,
        selected_version: str | None,
        summary: Any,
    ) -> str:
        raise NotImplementedError

    def _capture_download_options(self, parsed: Any) -> Any:
        del parsed
        return None

    def _download_in_background(
        self,
        url: str,
        parsed: Any,
        custom_name: str | None,
        selected_version: str | None,
        download_options: Any = None,
    ) -> str:
        raise NotImplementedError

    def _resolve_display_name(self, custom_name: str | None, url: str) -> str:
        return (
            custom_name
            or (getattr(self.fetched_summary, "name", "") if self.fetched_summary else "")
            or url
        )

    def get_selected_version(self) -> str | None:
        raise NotImplementedError

    def apply_fetched_summary(self, summary: Any) -> None:
        raise NotImplementedError

    def _update_confirm_state(self) -> None:
        raise NotImplementedError

    def _show_dialog_toast(self, message: str) -> None:
        self.toast_overlay.add_toast(make_plain_toast(message))

    def _on_url_text_changed(self, _entry: Adw.EntryRow, _pspec: Any) -> None:
        if self._closed:
            return
        self._fetch_generation += 1
        if not self.fetch_btn.get_sensitive():
            self.fetch_btn.set_sensitive(True)
            self.fetch_btn.set_label(self._texts.fetch_btn)
        self._update_confirm_state()

    def _on_close_request(self, _window: Adw.Window) -> bool:
        self._closed = True
        self._confirm_generation += 1
        self._fetch_generation += 1
        return False

    def set_local_path(self, path: Path | None) -> None:
        """Set or clear the local archive/folder path to link to the provider mod."""
        self.selected_local_path = path
        if path is not None:
            self.local_path_row.set_subtitle(safe_markup_escape(str(path)))
        else:
            self.local_path_row.set_subtitle(self._texts.local_path_none)
        self._update_confirm_state()

    def _on_fetch_clicked(self, _widget: Any = None) -> None:
        if self._closed:
            return
        url = self.url_row.get_text().strip()
        parsed = self._parse_url(url)
        if not parsed:
            self._show_dialog_toast(self._texts.invalid_url_toast)
            return

        self._fetch_generation += 1
        generation = self._fetch_generation
        self.fetch_btn.set_sensitive(False)
        self.fetch_btn.set_label(self._texts.fetching_btn)

        def _task() -> Any:
            return self._fetch_summary_in_background(url, parsed)

        def _on_success(summary: Any) -> None:
            if self._closed or generation != self._fetch_generation:
                return
            self.fetch_btn.set_sensitive(True)
            self.fetch_btn.set_label(self._texts.fetch_btn)
            self.apply_fetched_summary(summary)

        def _on_error(err: Exception) -> None:
            if self._closed or generation != self._fetch_generation:
                return
            self.fetch_btn.set_sensitive(True)
            self.fetch_btn.set_label(self._texts.fetch_btn)
            self._show_dialog_toast(self._texts.fetch_failed_toast(str(err)))

        run_in_background(_task, _on_success, _on_error)

    def _on_browse_archive_clicked(self, _btn: Gtk.Button) -> None:
        file_dialog = getattr(Gtk, "FileDialog", None)
        if not file_dialog:
            return
        fd = Gtk.FileDialog.new()
        fd.set_title(translate("ui.controllers.mod_actions.ingestion.dialog_add_archive_title"))
        try:
            filters = Gio.ListStore.new(Gtk.FileFilter)
            f_archives = Gtk.FileFilter()
            f_archives.set_name(
                translate("ui.controllers.mod_actions.ingestion.file_filter_archives")
            )
            for pat in SUPPORTED_ARCHIVE_PATTERNS:
                f_archives.add_pattern(pat)
            f_archives.add_suffix(JAVA_MOD_EXTENSION.removeprefix("."))
            filters.append(f_archives)
            fd.set_filters(filters)
            fd.set_default_filter(f_archives)
        except Exception as e:
            logger.debug("Could not configure FileDialog filters: %s", e)

        def _on_open_finish(_fd: Any, task_res: Any) -> None:
            if self._closed:
                return
            try:
                gfile = fd.open_finish(task_res)
                if gfile and hasattr(gfile, "get_path"):
                    p = gfile.get_path()
                    if p:
                        self.set_local_path(Path(p))
            except Exception as e:
                logger.debug("Archive selection cancelled: %s", e)

        fd.open(self, None, _on_open_finish)

    def _on_browse_folder_clicked(self, _btn: Gtk.Button) -> None:
        file_dialog = getattr(Gtk, "FileDialog", None)
        if not file_dialog:
            return
        fd = Gtk.FileDialog.new()
        fd.set_title(translate("ui.controllers.mod_actions.ingestion.dialog_add_folder_title"))

        def _on_select_finish(_fd: Any, task_res: Any) -> None:
            if self._closed:
                return
            try:
                gfile = fd.select_folder_finish(task_res)
                if gfile and hasattr(gfile, "get_path"):
                    p = gfile.get_path()
                    if p:
                        self.set_local_path(Path(p))
            except Exception as e:
                logger.debug("Folder selection cancelled: %s", e)

        fd.select_folder(self, None, _on_select_finish)

    def _on_confirm_clicked(self, _btn: Gtk.Button | None = None) -> None:
        if self._closed or self._confirming:
            return
        url = self.url_row.get_text().strip()
        parsed = self._parse_url(url)
        if not parsed:
            self._show_dialog_toast(self._texts.invalid_url_toast)
            return

        custom_name = self.name_row.get_text().strip() or None
        self._confirming = True
        self._confirm_generation += 1
        self.confirm_btn.set_sensitive(False)

        if self.selected_local_path is not None:
            local_path = self.selected_local_path
            summary = self.fetched_summary
            selected_version = self.get_selected_version()

            def _ingest_task() -> str:
                return self._ingest_local_in_background(
                    local_path, url, custom_name, selected_version, summary
                )

            def _on_ingest_success(mod_uid: str) -> None:
                if self._closed:
                    return
                if not is_window_game_current(
                    self.window, self.game_id, config.get_active_game_id()
                ):
                    self.close()
                    return
                self.controller.show_toast(
                    translate(
                        "ui.controllers.mod_actions.ingestion.ingest_success_single",
                        name=custom_name or local_path.stem,
                    )
                )

                def _on_loaded() -> None:
                    if is_window_game_current(
                        self.window, self.game_id, config.get_active_game_id()
                    ) and hasattr(self.window, "navigation"):
                        self.window.navigation.switch_to_mods_list(self.game_id, mod_uid)

                self.window.load_mods_from_db(on_loaded=_on_loaded)
                self.close()

            def _on_ingest_error(err: Exception) -> None:
                if self._closed:
                    return
                self._confirming = False
                self._update_confirm_state()
                self._show_dialog_toast(
                    translate("ui.controllers.mod_actions.ingestion.ingest_failed", error=str(err))
                )

            run_in_background(_ingest_task, _on_ingest_success, _on_ingest_error)
            return

        selected_version = self.get_selected_version()
        download_options = self._capture_download_options(parsed)

        def _download_task() -> str:
            return self._download_in_background(
                url, parsed, custom_name, selected_version, download_options
            )

        def _on_download_queued(_mod_uid: str) -> None:
            if self._closed:
                return
            if not is_window_game_current(self.window, self.game_id, config.get_active_game_id()):
                self.close()
                return
            display_name = self._resolve_display_name(custom_name, url)
            self.controller.show_toast(self._texts.download_started_toast(display_name))
            if config.focus_downloads_on_start and self.window is not None:
                self.window.switch_to_downloads()
            self.close()

        def _on_download_error(err: Exception) -> None:
            if self._closed:
                return
            self._confirming = False
            self._update_confirm_state()
            self._show_dialog_toast(self._texts.download_failed_toast(str(err)))

        run_in_background(_download_task, _on_download_queued, _on_download_error)


class AddGitHubModDialog(ProviderModDialog):
    """Modal dialog for adding a mod from a GitHub repository or linking a local archive."""

    def _build_texts(self) -> _ProviderDialogTexts:
        return _ProviderDialogTexts(
            title=translate("ui.dialogs.add_github_mod.title"),
            url_group_title=translate("ui.dialogs.add_github_mod.repo_group_title"),
            url_group_desc=translate("ui.dialogs.add_github_mod.repo_group_desc"),
            url_row_title=translate("ui.dialogs.add_github_mod.url_row_title"),
            fetch_btn=translate("ui.dialogs.add_github_mod.fetch_btn"),
            fetching_btn=translate("ui.dialogs.add_github_mod.fetching_btn"),
            summary_group_title=translate("ui.dialogs.add_github_mod.summary_group_title"),
            name_row_title=translate("ui.dialogs.add_github_mod.name_row_title"),
            author_row_title=translate("ui.dialogs.add_github_mod.author_row_title"),
            source_group_title=translate("ui.dialogs.add_github_mod.source_group_title"),
            mode_local_subtitle=translate("ui.dialogs.add_github_mod.mode_local_subtitle"),
            local_path_row_title=translate("ui.dialogs.add_github_mod.local_path_row_title"),
            local_path_none=translate("ui.dialogs.add_github_mod.local_path_none"),
            browse_archive_btn=translate("ui.dialogs.add_github_mod.browse_archive_btn"),
            browse_folder_btn=translate("ui.dialogs.add_github_mod.browse_folder_btn"),
            download_btn=translate("ui.dialogs.add_github_mod.download_btn"),
            add_local_btn=translate("ui.dialogs.add_github_mod.add_local_btn"),
            already_downloaded_btn=translate("ui.dialogs.add_github_mod.already_downloaded_btn"),
            invalid_url_toast=translate("ui.dialogs.add_github_mod.invalid_url_toast"),
            fetch_failed_toast=lambda err: translate(
                "ui.dialogs.add_github_mod.fetch_failed_toast", error=err
            ),
            download_started_toast=lambda name: translate(
                "ui.dialogs.add_github_mod.download_started_toast", name=name
            ),
            download_failed_toast=lambda err: translate(
                "ui.dialogs.add_github_mod.download_failed_toast", error=err
            ),
        )

    def _init_provider_state(self) -> None:
        self.available_releases: list[Any] = []
        self.available_assets: list[Any] = []

    def _build_selection_rows(self) -> None:
        self.release_combo = Adw.ComboRow(
            title=translate("ui.dialogs.add_github_mod.release_row_title"),
            subtitle=translate("ui.dialogs.add_github_mod.release_row_subtitle"),
        )
        configure_combo_row_overflow(self.release_combo, kind=TextKind.IDENTIFIER)
        self.release_combo.connect("notify::selected", self._on_release_selected)
        self.summary_group.add(self.release_combo)
        self.version_row = self.release_combo

        self.asset_combo = Adw.ComboRow(
            title=translate("ui.dialogs.add_github_mod.asset_row_title"),
            subtitle=translate("ui.dialogs.add_github_mod.asset_row_subtitle"),
        )
        configure_combo_row_overflow(self.asset_combo, kind=TextKind.IDENTIFIER)
        self.asset_combo.connect("notify::selected", lambda *_: self._update_confirm_state())
        self.summary_group.add(self.asset_combo)

    def _parse_url(self, url: str) -> Any:
        return parse_github_repo_url(url)

    def _fetch_summary_in_background(self, url: str, parsed: Any) -> Any:
        del parsed
        return self.manager.fetch_github_repo_summary(url, include_readme=True)

    def _ingest_local_in_background(
        self,
        local_path: Path,
        url: str,
        custom_name: str | None,
        selected_version: str | None,
        summary: Any,
    ) -> str:
        return self.manager.ingest_github_mod_from_path(
            self.game_id,
            local_path,
            url,
            custom_name=custom_name,
            custom_version=selected_version,
            summary=summary,
        )

    def _capture_download_options(self, parsed: Any) -> str | None:
        del parsed
        selected_idx = int(self.asset_combo.get_selected())
        if 0 <= selected_idx < len(self.available_assets):
            return _extract_asset_id(self.available_assets[selected_idx])
        return None

    def _download_in_background(
        self,
        url: str,
        parsed: Any,
        custom_name: str | None,
        selected_version: str | None,
        download_options: Any = None,
    ) -> str:
        del parsed
        asset_id: str | None = download_options
        return self.manager.download_github_release_asset(
            self.game_id,
            url,
            asset_id=asset_id,
            custom_name=custom_name,
            custom_version=selected_version,
        )

    def _update_confirm_state(self) -> None:
        if self._closed or self._confirming:
            return
        self._confirm_generation += 1
        generation = self._confirm_generation
        url_text = self.url_row.get_text().strip()
        parsed = parse_github_repo_url(url_text)
        is_valid_url = parsed is not None

        if self.selected_local_path is not None:
            self.confirm_btn.set_label(translate("ui.dialogs.add_github_mod.add_local_btn"))
            self.confirm_btn.set_sensitive(is_valid_url)
            self.asset_combo.set_subtitle(translate("ui.dialogs.add_github_mod.asset_row_subtitle"))
            return

        if not is_valid_url or not self.available_assets:
            self.confirm_btn.set_label(translate("ui.dialogs.add_github_mod.download_btn"))
            self.confirm_btn.set_sensitive(False)
            if not self.available_assets and self.fetched_summary:
                self.asset_combo.set_subtitle(translate("ui.dialogs.add_github_mod.no_assets"))
            else:
                self.asset_combo.set_subtitle(
                    translate("ui.dialogs.add_github_mod.asset_row_subtitle")
                )
            return

        if parsed is None:
            return
        selected_idx = int(self.asset_combo.get_selected())
        selected_asset = (
            self.available_assets[selected_idx]
            if 0 <= selected_idx < len(self.available_assets)
            else None
        )
        asset_id = _extract_asset_id(selected_asset) if selected_asset is not None else None
        asset_name = _extract_asset_name(selected_asset) if selected_asset is not None else None
        selected_version = self.get_selected_version()

        _run_provider_confirm_state_check(
            self,
            source_type=ModSourceType.GITHUB,
            url_provider_mod_id=f"{parsed[0]}/{parsed[1]}",
            check_downloaded=lambda mod_uid: self.manager.is_github_asset_downloaded(
                self.game_id,
                mod_uid,
                asset_id=asset_id,
                file_name=asset_name,
                version=selected_version,
            ),
            selection_combo=self.asset_combo,
            download_btn_label=translate("ui.dialogs.add_github_mod.download_btn"),
            already_downloaded_btn_label=translate(
                "ui.dialogs.add_github_mod.already_downloaded_btn"
            ),
            already_downloaded_subtitle=lambda downloaded_file: translate_markup(
                "ui.dialogs.add_github_mod.asset_already_downloaded",
                filename=asset_name or downloaded_file,
            ),
            reset_subtitle="",
            fetch_failed_toast=lambda err: translate(
                "ui.dialogs.add_github_mod.fetch_failed_toast", error=err
            ),
            log_label="GitHub asset",
            generation=generation,
        )

    def _on_release_selected(self, _combo: Adw.ComboRow, _pspec: Any) -> None:
        if self._closed or self._confirming:
            return
        self._update_assets_for_selected_release()
        self._update_confirm_state()

    def _update_assets_for_selected_release(self) -> None:
        idx = int(self.release_combo.get_selected())
        assets: list[Any] = []
        if 0 <= idx < len(self.available_releases):
            rel = self.available_releases[idx]
            assets = list(getattr(rel, "assets", []) or [])
        elif self.fetched_summary:
            assets = list(
                getattr(self.fetched_summary, "latest_assets", None)
                or getattr(self.fetched_summary, "all_files", None)
                or []
            )

        self.available_assets = assets
        if assets:
            labels = [
                str(
                    (
                        a.get("file_name")
                        or a.get("display_name")
                        or a.get("name")
                        or a.get("file_id")
                        or a.get("asset_id")
                    )
                    if isinstance(a, dict)
                    else (
                        getattr(a, "name", "")
                        or getattr(a, "display_name", "")
                        or getattr(a, "asset_id", "")
                        or getattr(a, "file_id", "")
                    )
                    or ""
                )
                for a in assets
            ]
            self.asset_combo.set_model(Gtk.StringList.new(labels))
            self.asset_combo.set_selected(0)
            self.asset_combo.set_sensitive(len(assets) > 1)
            self.asset_combo.set_subtitle(translate("ui.dialogs.add_github_mod.asset_row_subtitle"))
        else:
            self.asset_combo.set_model(Gtk.StringList.new([]))
            self.asset_combo.set_sensitive(False)
            self.asset_combo.set_subtitle(translate("ui.dialogs.add_github_mod.no_assets"))

    def get_selected_version(self) -> str | None:
        """Return the version string corresponding to the currently selected release."""
        idx = int(self.release_combo.get_selected())
        if 0 <= idx < len(self.available_releases):
            rel = self.available_releases[idx]
            ver = getattr(rel, "version", "") or getattr(rel, "tag_name", "")
            if ver:
                return str(ver).strip()
        if self.fetched_summary:
            ver = getattr(self.fetched_summary, "latest_version", None)
            if ver:
                return str(ver).strip()
        return None

    def apply_fetched_summary(self, summary: Any) -> None:
        """Populate the dialog fields from a fetched GitHubRepoSummary."""
        self.fetched_summary = summary
        self.summary_group.set_visible(True)
        if not self.name_row.get_text().strip():
            self.name_row.set_text(str(getattr(summary, "name", "") or ""))
        self.author_row.set_subtitle(safe_markup_escape(str(getattr(summary, "author", "") or "")))

        raw_releases = list(getattr(summary, "releases", None) or [])
        if not raw_releases:
            latest_ver = str(getattr(summary, "latest_version", "") or "1.0")
            latest_assets = list(
                getattr(summary, "latest_assets", None) or getattr(summary, "all_files", None) or []
            )
            raw_releases = [
                SimpleNamespace(
                    release_id="latest",
                    tag_name=latest_ver,
                    name=latest_ver,
                    version=latest_ver,
                    published_at="",
                    is_prerelease=False,
                    assets=latest_assets,
                )
            ]
        self.available_releases = raw_releases

        release_labels: list[str] = []
        for idx, rel in enumerate(self.available_releases):
            tag = str(getattr(rel, "tag_name", "") or getattr(rel, "version", "") or "").strip()
            name = str(getattr(rel, "name", "") or "").strip()
            version = str(getattr(rel, "version", "") or "").strip()
            is_prerelease = bool(getattr(rel, "is_prerelease", False))
            is_latest = idx == 0

            if name and name != tag and name != version:
                base_label = f"{tag or version} - {name}"
            else:
                base_label = tag or name or version or translate("ui.common.unknown")

            badges: list[str] = []
            if is_latest:
                badges.append(translate("ui.dialogs.add_github_mod.latest_release_badge"))
            if is_prerelease:
                badges.append(translate("ui.dialogs.add_github_mod.prerelease_badge"))

            label = f"{base_label} ({', '.join(badges)})" if badges else base_label
            release_labels.append(label)

        self.release_combo.set_model(Gtk.StringList.new(release_labels))
        self.release_combo.set_sensitive(len(self.available_releases) > 1)

        target_tag = parse_github_release_tag(self.url_row.get_text().strip())
        default_idx = 0
        if target_tag:
            target_norm = target_tag.lower().lstrip("v")
            for idx, rel in enumerate(self.available_releases):
                rel_tag = str(getattr(rel, "tag_name", "") or "").lower().lstrip("v")
                rel_ver = str(getattr(rel, "version", "") or "").lower().lstrip("v")
                if rel_tag == target_norm or rel_ver == target_norm:
                    default_idx = idx
                    break

        self.release_combo.set_selected(default_idx)
        self._update_assets_for_selected_release()
        self._update_confirm_state()


class AddThunderstoreModDialog(ProviderModDialog):
    """Modal dialog for adding a mod from Thunderstore or linking a local archive."""

    def _build_texts(self) -> _ProviderDialogTexts:
        return _ProviderDialogTexts(
            title=translate("ui.dialogs.add_thunderstore_mod.title"),
            url_group_title=translate("ui.dialogs.add_thunderstore_mod.package_group_title"),
            url_group_desc=translate("ui.dialogs.add_thunderstore_mod.package_group_desc"),
            url_row_title=translate("ui.dialogs.add_thunderstore_mod.url_row_title"),
            fetch_btn=translate("ui.dialogs.add_thunderstore_mod.fetch_btn"),
            fetching_btn=translate("ui.dialogs.add_thunderstore_mod.fetching_btn"),
            summary_group_title=translate("ui.dialogs.add_thunderstore_mod.summary_group_title"),
            name_row_title=translate("ui.dialogs.add_thunderstore_mod.name_row_title"),
            author_row_title=translate("ui.dialogs.add_thunderstore_mod.author_row_title"),
            source_group_title=translate("ui.dialogs.add_thunderstore_mod.source_group_title"),
            mode_local_subtitle=translate("ui.dialogs.add_thunderstore_mod.mode_local_subtitle"),
            local_path_row_title=translate("ui.dialogs.add_thunderstore_mod.local_path_row_title"),
            local_path_none=translate("ui.dialogs.add_thunderstore_mod.local_path_none"),
            browse_archive_btn=translate("ui.dialogs.add_thunderstore_mod.browse_archive_btn"),
            browse_folder_btn=translate("ui.dialogs.add_thunderstore_mod.browse_folder_btn"),
            download_btn=translate("ui.dialogs.add_thunderstore_mod.download_btn"),
            add_local_btn=translate("ui.dialogs.add_thunderstore_mod.add_local_btn"),
            already_downloaded_btn=translate(
                "ui.dialogs.add_thunderstore_mod.already_downloaded_btn"
            ),
            invalid_url_toast=translate("ui.dialogs.add_thunderstore_mod.invalid_url_toast"),
            fetch_failed_toast=lambda err: translate(
                "ui.dialogs.add_thunderstore_mod.fetch_failed_toast", error=err
            ),
            download_started_toast=lambda name: translate(
                "ui.dialogs.add_thunderstore_mod.download_started_toast", name=name
            ),
            download_failed_toast=lambda err: translate(
                "ui.dialogs.add_thunderstore_mod.download_failed_toast", error=err
            ),
        )

    def _init_provider_state(self) -> None:
        self.available_versions: list[Any] = []

    def _build_selection_rows(self) -> None:
        self.version_combo = Adw.ComboRow(
            title=translate("ui.dialogs.add_thunderstore_mod.version_row_title"),
            subtitle=translate("ui.dialogs.add_thunderstore_mod.version_row_subtitle"),
        )
        configure_combo_row_overflow(self.version_combo, kind=TextKind.IDENTIFIER)
        self.version_combo.connect("notify::selected", lambda *_: self._update_confirm_state())
        self.summary_group.add(self.version_combo)
        self.version_row = self.version_combo

    def _parse_url(self, url: str) -> Any:
        return parse_thunderstore_package_url(url)

    def _fetch_summary_in_background(self, url: str, parsed: Any) -> Any:
        community = _resolve_thunderstore_community(self.game_id, parsed[0])
        return self.manager.fetch_thunderstore_package_summary(
            url, community=community, include_readme=True
        )

    def _ingest_local_in_background(
        self,
        local_path: Path,
        url: str,
        custom_name: str | None,
        selected_version: str | None,
        summary: Any,
    ) -> str:
        return self.manager.ingest_thunderstore_mod_from_path(
            self.game_id,
            local_path,
            thunderstore_url=url,
            custom_name=custom_name,
            custom_version=selected_version,
            summary=summary,
        )

    def _download_in_background(
        self,
        url: str,
        parsed: Any,
        custom_name: str | None,
        selected_version: str | None,
        download_options: Any = None,
    ) -> str:
        del download_options
        community = _resolve_thunderstore_community(self.game_id, parsed[0])
        return self.manager.download_thunderstore_package(
            self.game_id,
            url,
            version=selected_version,
            community=community,
            custom_name=custom_name,
        )

    def _resolve_display_name(self, custom_name: str | None, url: str) -> str:
        return (
            custom_name
            or (getattr(self.fetched_summary, "display_name", "") if self.fetched_summary else "")
            or (getattr(self.fetched_summary, "name", "") if self.fetched_summary else "")
            or url
        )

    def _update_confirm_state(self) -> None:
        if self._closed or self._confirming:
            return
        self._confirm_generation += 1
        generation = self._confirm_generation
        url_text = self.url_row.get_text().strip()
        parsed = parse_thunderstore_package_url(url_text)
        is_valid_url = parsed is not None
        default_subtitle = translate("ui.dialogs.add_thunderstore_mod.version_row_subtitle")

        if self.selected_local_path is not None:
            self.confirm_btn.set_label(translate("ui.dialogs.add_thunderstore_mod.add_local_btn"))
            self.confirm_btn.set_sensitive(is_valid_url)
            self.version_combo.set_subtitle(default_subtitle)
            return

        if not is_valid_url or (self.fetched_summary and not self.available_versions):
            self.confirm_btn.set_label(translate("ui.dialogs.add_thunderstore_mod.download_btn"))
            self.confirm_btn.set_sensitive(False)
            self.version_combo.set_subtitle(default_subtitle)
            return

        if parsed is None:
            return
        selected_version = self.get_selected_version()

        _run_provider_confirm_state_check(
            self,
            source_type=ModSourceType.THUNDERSTORE,
            url_provider_mod_id=f"{parsed[1]}/{parsed[2]}",
            check_downloaded=lambda mod_uid: self.manager.is_thunderstore_package_downloaded(
                self.game_id, mod_uid, version=selected_version
            ),
            selection_combo=self.version_combo,
            download_btn_label=translate("ui.dialogs.add_thunderstore_mod.download_btn"),
            already_downloaded_btn_label=translate(
                "ui.dialogs.add_thunderstore_mod.already_downloaded_btn"
            ),
            already_downloaded_subtitle=lambda downloaded_file: translate_markup(
                "ui.dialogs.add_thunderstore_mod.package_already_downloaded",
                filename=downloaded_file,
            ),
            reset_subtitle=default_subtitle,
            fetch_failed_toast=lambda err: translate(
                "ui.dialogs.add_thunderstore_mod.fetch_failed_toast", error=err
            ),
            log_label="Thunderstore package",
            generation=generation,
        )

    def get_selected_version(self) -> str | None:
        """Return the version string corresponding to the currently selected version."""
        idx = int(self.version_combo.get_selected())
        if 0 <= idx < len(self.available_versions):
            v_obj = self.available_versions[idx]
            ver = (
                getattr(v_obj, "version_number", None)
                or getattr(v_obj, "version", None)
                or getattr(v_obj, "tag_name", None)
            )
            if ver:
                return str(ver).strip()
        if self.fetched_summary:
            ver = getattr(self.fetched_summary, "latest_version", None)
            if ver:
                return str(ver).strip()
        return None

    def apply_fetched_summary(self, summary: Any) -> None:
        """Populate the dialog fields from a fetched ThunderstorePackageSummary."""
        self.fetched_summary = summary
        self.summary_group.set_visible(True)
        if not self.name_row.get_text().strip():
            self.name_row.set_text(
                str(getattr(summary, "display_name", "") or getattr(summary, "name", "") or "")
            )
        author_text = str(getattr(summary, "author", "") or getattr(summary, "namespace", "") or "")
        self.author_row.set_subtitle(safe_markup_escape(author_text))

        raw_versions = list(getattr(summary, "versions", None) or [])
        if not raw_versions:
            latest_ver = str(getattr(summary, "latest_version", "") or "1.0.0")
            raw_versions = [
                SimpleNamespace(
                    version_number=latest_ver,
                    version=latest_ver,
                    full_name=f"{author_text}-{summary.name}-{latest_ver}",
                    description="",
                    icon=None,
                    download_url="",
                )
            ]
        self.available_versions = raw_versions

        version_labels: list[str] = []
        for idx, ver_item in enumerate(self.available_versions):
            ver_num = str(
                getattr(ver_item, "version_number", "") or getattr(ver_item, "version", "") or ""
            ).strip()
            label = ver_num or translate("ui.common.unknown")
            badges: list[str] = []
            if idx == 0:
                badges.append(translate("ui.dialogs.add_thunderstore_mod.latest_release_badge"))
            if getattr(summary, "is_deprecated", False):
                badges.append(translate("ui.dialogs.add_thunderstore_mod.deprecated_badge"))
            if getattr(summary, "has_nsfw_content", False):
                badges.append(translate("ui.dialogs.add_thunderstore_mod.nsfw_badge"))
            if badges:
                label = f"{label} ({', '.join(badges)})"
            version_labels.append(label)

        self.version_combo.set_model(Gtk.StringList.new(version_labels))
        self.version_combo.set_sensitive(len(self.available_versions) > 1)

        target_ver = None
        parsed = parse_thunderstore_package_url(self.url_row.get_text().strip())
        if parsed and parsed[3]:
            target_ver = parsed[3]

        default_idx = 0
        if target_ver:
            norm_target = target_ver.lower().lstrip("v")
            for idx, ver_item in enumerate(self.available_versions):
                v_str = (
                    str(
                        getattr(ver_item, "version_number", "")
                        or getattr(ver_item, "version", "")
                        or ""
                    )
                    .lower()
                    .lstrip("v")
                )
                if v_str == norm_target:
                    default_idx = idx
                    break

        self.version_combo.set_selected(default_idx)
        self._update_confirm_state()
