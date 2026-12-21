"""Controls for the backend-owned Nexus download information collection."""

from collections.abc import Callable
from typing import Any

from gi.repository import Gtk

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.async_helpers import run_in_background


class NexusFetchBanner(Gtk.Box):
    """Render memory snapshots; dispatch controls without touching storage on GTK."""

    def __init__(self, get_queue: Callable[[], Any]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._get_queue = get_queue
        self._closed = False
        self._busy = False
        self._action_error: str | None = None
        self._had_work = False

        self.add_css_class("card")
        self.set_margin_start(12)
        self.set_margin_end(12)
        self.set_margin_top(6)
        self.set_margin_bottom(6)

        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        content.set_margin_start(14)
        content.set_margin_end(14)
        content.set_margin_top(10)
        content.set_margin_bottom(10)
        self.append(content)

        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        info_box.set_hexpand(True)
        info_box.set_valign(Gtk.Align.CENTER)

        self.status_icon = icons.create_symbolic_icon(icons.PENDING)
        self.status_icon.set_pixel_size(20)
        self.status_icon.set_valign(Gtk.Align.CENTER)
        info_box.append(self.status_icon)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_box.set_hexpand(True)
        text_box.set_valign(Gtk.Align.CENTER)

        self.title_label = Gtk.Label(
            label=translate("ui.downloads.fetch_queue.title"),
            xalign=0,
            hexpand=True,
        )
        self.title_label.add_css_class("heading")
        text_box.append(self.title_label)

        self.label = Gtk.Label(xalign=0, wrap=True)
        self.label.add_css_class("dim-label")
        self.label.set_hexpand(True)
        text_box.append(self.label)

        info_box.append(text_box)
        content.append(info_box)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        controls.set_halign(Gtk.Align.END)
        controls.set_valign(Gtk.Align.CENTER)

        self.timer_pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.timer_pill.set_valign(Gtk.Align.CENTER)
        self.timer_pill.add_css_class("fetch-timer-pill")
        timer_icon = icons.create_symbolic_icon(icons.PENDING)
        timer_icon.set_pixel_size(16)
        self.timer_label = Gtk.Label()
        self.timer_label.add_css_class("numeric")
        self.timer_label.add_css_class("fetch-timer-label")
        self.timer_pill.append(timer_icon)
        self.timer_pill.append(self.timer_label)
        self.timer_pill.set_visible(False)
        controls.append(self.timer_pill)

        self.pause_button = icons.create_symbolic_button(
            icons.PAUSE,
            tooltip_text=translate("ui.downloads.fetch_queue.pause_timer"),
        )
        self._pause_icon = self.pause_button.get_child()
        self.pause_button.set_valign(Gtk.Align.CENTER)

        self.fetch_button = icons.create_symbolic_button(
            icons.REFRESH,
            tooltip_text=translate("ui.downloads.fetch_queue.fetch_now"),
        )
        self.fetch_button.set_valign(Gtk.Align.CENTER)

        self.retry_button = icons.create_symbolic_button(
            icons.RERUN,
            tooltip_text=translate("ui.downloads.fetch_queue.retry"),
        )
        self.retry_button.set_valign(Gtk.Align.CENTER)

        self.account_button = icons.create_symbolic_button(
            icons.SETTINGS,
            tooltip_text=translate("ui.downloads.fetch_queue.account"),
        )
        self.account_button.set_valign(Gtk.Align.CENTER)
        self.account_button.set_action_name("win.preferences")
        self.account_button.set_visible(False)

        self.pause_button.connect("clicked", self._toggle_pause)
        self.fetch_button.connect("clicked", lambda _btn: self._dispatch("fetch_now"))
        self.retry_button.connect("clicked", lambda _btn: self._dispatch("retry_failed"))
        for button in (
            self.pause_button,
            self.fetch_button,
            self.retry_button,
            self.account_button,
        ):
            controls.append(button)
        content.append(controls)

        self.connect("destroy", self._on_destroy)
        self.set_visible(False)

    def close(self) -> None:
        """Mark the banner closed when its owning pane tears down."""
        self._on_destroy()

    def _on_destroy(self, *_args: Any) -> None:
        self._closed = True

    def _toggle_pause(self, _button: Gtk.Button) -> None:
        queue = self._get_queue()
        if queue is not None:
            self._dispatch("resume" if queue.snapshot().paused else "pause")

    def _dispatch(self, action: str) -> None:
        queue = self._get_queue()
        if queue is None or self._busy or self._closed:
            return
        self._busy = True
        self._action_error = None
        self.refresh()

        def done(_result: Any) -> None:
            if not self._closed:
                self._busy = False
                self._action_error = None
                self.refresh()

        def failed(_error: Exception) -> None:
            if not self._closed:
                self._busy = False
                self._action_error = translate("ui.downloads.fetch_queue.action_failed")
                self.refresh()

        run_in_background(lambda: getattr(queue, action)(), done, failed)

    def refresh(self) -> None:
        if self._closed:
            return
        queue = self._get_queue()
        if queue is None:
            self._action_error = None
            self._had_work = False
            self.set_visible(False)
            return

        snapshot = queue.snapshot()
        has_work = bool(snapshot.pending or snapshot.active or snapshot.failed or snapshot.paused)
        if snapshot.active > 0 or (not has_work and self._had_work):
            self._action_error = None
        self._had_work = has_work
        self.set_visible(has_work or bool(self._action_error))

        seconds = max(0, int(snapshot.remaining_seconds + 0.999))
        clock = f"{seconds // 60:02d}:{seconds % 60:02d}"

        lines: list[str] = []
        if snapshot.active:
            lines.append(
                translate_plural(
                    "ui.downloads.fetch_queue.fetching",
                    snapshot.active,
                    completed=snapshot.completed,
                )
            )
        if snapshot.pending or snapshot.paused:
            lines.append(
                translate_plural(
                    "ui.downloads.fetch_queue.paused"
                    if snapshot.paused
                    else "ui.downloads.fetch_queue.collecting",
                    snapshot.pending,
                    remaining=clock,
                )
            )
        if snapshot.status in ("auth", "cooldown"):
            key = (
                "ui.downloads.fetch_queue.auth"
                if snapshot.status == "auth"
                else "ui.downloads.fetch_queue.cooldown"
            )
            lines.append(translate(key))
        if snapshot.status == "persistence":
            lines.append(translate("ui.downloads.fetch_queue.persistence_failed"))
        if snapshot.failed:
            lines.append(translate_plural("ui.downloads.fetch_queue.failed", snapshot.failed))
        if self._action_error:
            lines.append(self._action_error)

        self.label.set_text("\n".join(lines))
        self.label.set_visible(bool(lines))

        if self._action_error or snapshot.status == "auth":
            icon_name = icons.ERROR
            status_css = "error"
        elif snapshot.status in ("cooldown", "persistence"):
            icon_name = icons.WARNING
            status_css = "warning"
        elif snapshot.failed:
            icon_name = icons.ERROR
            status_css = "error"
        elif snapshot.active or snapshot.status == "fetching":
            icon_name = icons.REFRESH
            status_css = "accent"
        elif snapshot.paused:
            icon_name = icons.PAUSE
            status_css = "warning"
        else:
            icon_name = icons.PENDING
            status_css = "accent"
        self.status_icon.set_from_icon_name(icon_name)
        for cls in ("error", "warning", "accent"):
            if cls == status_css:
                self.status_icon.add_css_class(cls)
            else:
                self.status_icon.remove_css_class(cls)

        show_timer = bool(snapshot.pending)
        self.timer_pill.set_visible(show_timer)
        if show_timer:
            if snapshot.paused:
                self.timer_label.set_text(
                    translate("ui.downloads.fetch_queue.timer_paused", remaining=clock)
                )
                self.timer_pill.add_css_class("paused")
            else:
                self.timer_label.set_text(clock)
                self.timer_pill.remove_css_class("paused")

        pause_label = translate(
            "ui.downloads.fetch_queue.resume_timer"
            if snapshot.paused
            else "ui.downloads.fetch_queue.pause_timer"
        )
        if isinstance(self._pause_icon, Gtk.Image):
            self._pause_icon.set_from_icon_name(icons.PLAY if snapshot.paused else icons.PAUSE)
        self.pause_button.set_tooltip_text(
            f"{pause_label} — {translate('ui.downloads.fetch_queue.pause_tooltip')}"
        )
        self.pause_button.update_property([Gtk.AccessibleProperty.LABEL], [pause_label])
        self.pause_button.set_sensitive(not self._busy)
        has_pending = bool(snapshot.pending)
        self.fetch_button.set_sensitive(has_pending and not self._busy)
        self.retry_button.set_visible(bool(snapshot.failed))
        self.retry_button.set_sensitive(bool(snapshot.failed) and not self._busy)
        self.account_button.set_visible(snapshot.status == "auth")
