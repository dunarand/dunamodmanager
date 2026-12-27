"""GTK 4 / Libadwaita dialog for Duna Mod Manager application updates.

Displays upstream changelog notes via RichTextContainer and provides
one-click background update execution and seamless application restart.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from urllib.parse import quote

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.core.services.appimage_update import eligible_image
from dunamodmanager.core.services.dmm_update_service import (
    DmmReleaseInfo,
    DmmUpdateResult,
    DmmUpdateService,
)
from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.components.rich_text_viewer import RichTextContainer
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.window_sizing import set_clamped_default_size

if TYPE_CHECKING:
    from dunamodmanager.core.manager import ModManager

logger = logging.getLogger(__name__)


class DmmUpdateDialog(Adw.Window):
    """Dialog displaying release notes and managing the DMM update lifecycle."""

    def __init__(
        self,
        parent: Gtk.Window | None,
        release: DmmReleaseInfo,
        manager: ModManager | None = None,
        on_updated_callback: Callable[[DmmUpdateResult], None] | None = None,
    ) -> None:
        super().__init__(modal=True, transient_for=parent)
        self.release = release
        self.manager = manager
        self.on_updated_callback = on_updated_callback
        manager_service = (
            getattr(manager, "dmm_update_service", None) if manager is not None else None
        )
        self._update_service = (
            manager_service if isinstance(manager_service, DmmUpdateService) else DmmUpdateService()
        )
        self._manual_appimage_update = self._update_service.is_appimage()
        self._updating = False
        self._closed = False

        self.set_title(
            translate(
                "ui.dmm_update.dialog_title",
                default="Duna Mod Manager Update — v{version}",
                version=self.release.version,
            )
        )
        set_clamped_default_size(self, 680, 560, parent=parent)
        bind_escape_to_close(self)
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        self._build_ui()

    def _build_ui(self) -> None:
        """Constructs the layout with headerbar, rich text changelog, and action controls."""
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        # Header Bar
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        toolbar_view.add_top_bar(header)

        # Main Layout Container
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        toolbar_view.set_content(main_box)

        # Top Banner for error feedback
        self.banner = Adw.Banner(revealed=False)
        main_box.append(self.banner)

        # Release Info Bar
        info_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        info_bar.set_margin_start(16)
        info_bar.set_margin_end(16)
        info_bar.set_margin_top(12)
        info_bar.set_margin_bottom(8)

        title_label = Gtk.Label(xalign=0, hexpand=True)
        title_label.set_markup(
            translate_markup(
                "ui.dmm_update.header_info",
                default="<b>Release v{version}</b>",
                version=self.release.version,
            )
        )
        info_bar.append(title_label)

        if self.release.is_simulated:
            sim_badge = Gtk.Label(
                label=translate("ui.dmm_update.badge_simulation_mode", default="Simulation Mode")
            )
            sim_badge.add_css_class("accent")
            sim_badge.add_css_class("dim-label")
            info_bar.append(sim_badge)

        main_box.append(info_bar)

        # Rich Text Container for Changelog
        self.rich_text_container = RichTextContainer()
        self.rich_text_container.set_margin_start(16)
        self.rich_text_container.set_margin_end(16)
        self.rich_text_container.set_margin_top(4)
        self.rich_text_container.set_margin_bottom(12)
        self.rich_text_container.add_css_class("card")
        self.rich_text_container.set_hexpand(True)
        self.rich_text_container.set_vexpand(True)

        self.rich_text_container.content_box.set_margin_start(16)
        self.rich_text_container.content_box.set_margin_end(16)
        self.rich_text_container.content_box.set_margin_top(16)
        self.rich_text_container.content_box.set_margin_bottom(16)

        self.rich_text_container.set_rich_text(self.release.changelog_markdown, markdown=True)
        main_box.append(self.rich_text_container)

        # Reserve space for actions independently of the changelog and wrapped status.
        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        # GTK 4.14 needs the wrapping row measured at the actual content width.
        main_box.append(footer)
        bottom_box = CompactWrapBox(spacing=12)
        bottom_box.set_margin_start(16)
        bottom_box.set_margin_end(16)
        bottom_box.set_margin_bottom(16)

        # Long manual instructions and backup paths must not push actions off-screen.
        status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, hexpand=True)
        status_box.set_valign(Gtk.Align.CENTER)
        self.spinner = Gtk.Spinner(visible=False)
        self.spinner.set_valign(Gtk.Align.CENTER)
        status_box.append(self.spinner)

        self.status_label = Gtk.Label(
            xalign=0,
            hexpand=True,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            max_width_chars=36,
        )
        self.status_label.add_css_class("dim-label")
        status_box.append(self.status_label)
        self.status_scroll = Gtk.ScrolledWindow(
            visible=False,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True,
            max_content_height=96,
        )
        self.status_scroll.set_margin_start(16)
        self.status_scroll.set_margin_end(16)
        self.status_scroll.set_child(status_box)
        footer.append(self.status_scroll)

        self.btn_later = Gtk.Button(label=translate("ui.dmm_update.btn_later", default="Later"))
        self.btn_later.set_valign(Gtk.Align.CENTER)
        self.btn_later.connect("clicked", lambda _b: self.close())
        bottom_box.append(self.btn_later)

        self.btn_update: Gtk.Button
        if self._manual_appimage_update:
            self._set_status_text(translate("ui.dmm_update.appimage_manual"))
            self.btn_update = Gtk.LinkButton(
                uri=f"https://github.com/{self._update_service.repo}/releases/tag/"
                f"{quote(self.release.tag_name, safe='')}",
                label=translate("ui.dmm_update.btn_open_release"),
            )
        else:
            self.btn_update = Gtk.Button(
                label=translate("ui.dmm_update.btn_update_now", default="Update Now")
            )
            self.btn_update.connect("clicked", self._on_btn_update_clicked)
        self.btn_update.set_valign(Gtk.Align.CENTER)
        self.btn_update.add_css_class("suggested-action")
        bottom_box.append(self.btn_update)

        self.btn_restart = Gtk.Button(
            label=translate("ui.dmm_update.btn_restart", default="Restart Duna Mod Manager")
        )
        self.btn_restart.set_valign(Gtk.Align.CENTER)
        self.btn_restart.add_css_class("suggested-action")
        self.btn_restart.set_visible(False)
        bottom_box.append(self.btn_restart)

        footer.append(bottom_box)
        if (
            self._manual_appimage_update
            and self.release.image
            and not self.release.is_simulated
            and self.release.is_newer
        ):

            def offer(path: Path | None) -> None:
                if path is None or self._closed:
                    return
                self._set_status_text(translate("ui.dmm_update.image_available"))
                self.btn_update.remove_css_class("suggested-action")
                install = Gtk.Button(label=translate("ui.dmm_update.image_replace"))
                install.add_css_class("suggested-action")
                install.connect("clicked", lambda _btn: self._confirm_image(path))
                bottom_box.append(install)
                self.btn_update = install

            run_in_background(
                eligible_image,
                on_success=offer,
                on_error=lambda exc: logger.warning("AppImage preflight failed: %s", exc),
            )

    def _confirm_image(self, path: Path) -> None:
        dialog = Adw.AlertDialog(
            heading=translate("ui.dmm_update.image_replace"),
            body=translate("ui.dmm_update.image_confirm", path=str(path)),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("replace", translate("ui.dmm_update.image_replace"))
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def respond(_dialog: Adw.AlertDialog, response: str) -> None:
            if response == "replace":
                self._start_update(str(path))

        dialog.connect("response", respond)
        dialog.present(self)

    def close(self) -> None:
        """Prevent closing while an active update is in progress."""
        if self._updating:
            return
        self._closed = True
        super().close()

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        if self._updating:
            return True
        self._closed = True
        return False

    def _on_destroy(self, _widget: Gtk.Widget) -> None:
        self._updating = False
        self._closed = True

    def _set_status_text(self, text: str) -> None:
        """Update the wrapped status label and expose full text via tooltip."""
        self.status_label.set_text(text)
        self.status_scroll.set_visible(bool(text))
        self.status_label.set_tooltip_text(text if text else None)

    def _on_btn_update_clicked(self, _btn: Gtk.Button) -> None:
        """Dispatches update execution to background thread."""
        if not self._manual_appimage_update:
            self._start_update(None)

    def _start_update(self, approved_image: str | None) -> None:
        if self._updating or self._closed:
            return
        self._updating = True
        self.set_deletable(False)
        self.banner.set_revealed(False)
        self.btn_update.set_sensitive(False)
        self.btn_later.set_sensitive(False)
        self.spinner.set_visible(True)
        self.spinner.start()
        self._set_status_text(
            translate("ui.dmm_update.status_preparing", default="Preparing update...")
        )

        def worker() -> DmmUpdateResult:
            def on_progress(msg: str, _pct: float) -> None:
                if self._closed:
                    return

                def _apply_progress() -> bool:
                    if not self._closed:
                        self._set_status_text(msg)
                    return GLib.SOURCE_REMOVE

                GLib.idle_add(_apply_progress)

            if approved_image is not None:
                return self._update_service.apply_update(
                    self.release, on_progress=on_progress, approved_image=approved_image
                )
            if self.manager:
                return self.manager.apply_dmm_update(self.release, on_progress=on_progress)
            return self._update_service.apply_update(self.release, on_progress=on_progress)

        run_in_background(
            worker,
            on_success=self._on_update_success,
            on_error=self._on_update_error,
        )

    def _on_update_success(self, result: DmmUpdateResult) -> None:
        """Handles successful update execution."""
        self._updating = False
        if self._closed:
            return
        self.set_deletable(True)
        if not result.success:
            self._handle_failure(result.message)
            return

        self.spinner.stop()
        self.spinner.set_visible(False)
        self._set_status_text(result.message or translate("ui.dmm_update.status_complete"))
        self.btn_update.set_visible(False)
        self.btn_later.set_sensitive(True)
        self.btn_later.set_visible(not result.needs_restart)
        if result.needs_restart:
            self.btn_restart.connect("clicked", self._on_btn_restart_clicked, result.restart_digest)
        self.btn_restart.set_visible(result.needs_restart)

        if self.on_updated_callback:
            try:
                self.on_updated_callback(result)
            except Exception as e:
                logger.debug("on_updated_callback error: %s", e)

    def _on_update_error(self, error: Exception) -> None:
        """Handles background task exceptions during update."""
        self._updating = False
        if self._closed:
            return
        self.set_deletable(True)
        logger.exception("DMM update execution failed: %s", error)
        self._handle_failure(str(error))

    def _handle_failure(self, message: str) -> None:
        """Resets UI controls and presents error notification."""
        self.spinner.stop()
        self.spinner.set_visible(False)
        self.btn_restart.set_visible(False)
        self.btn_update.set_visible(True)
        self.btn_update.set_sensitive(True)
        self.btn_later.set_sensitive(True)
        self._set_status_text("")
        banner_title = translate(
            "ui.dmm_update.error_banner",
            default="Update failed: {message}",
            message=message,
        )
        self.banner.set_use_markup(False)
        self.banner.set_title(banner_title)
        self.banner.set_tooltip_text(banner_title)
        self.banner.set_revealed(True)

    def _on_btn_restart_clicked(self, _btn: Gtk.Button, image_digest: str | None = None) -> None:
        """Restarts the Duna Mod Manager application process seamlessly."""
        from dunamodmanager.gui.app import DunaModManagerApp

        if self._closed:
            return
        parent = self.get_transient_for()
        app = (parent.get_application() if parent is not None else None) or self.get_application()
        if isinstance(app, DunaModManagerApp):
            logger.info("Restarting Duna Mod Manager following update...")
            app.request_restart(image_digest)
        else:
            self.banner.set_title(
                translate(
                    "ui.dmm_update.restart_failed",
                    default="Automatic restart failed. Please restart the app manually.",
                )
            )
            self.banner.set_revealed(True)
