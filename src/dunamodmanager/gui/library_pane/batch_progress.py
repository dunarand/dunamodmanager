from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")

from gi.repository import Gdk, GLib, Gtk, Pango  # type: ignore

from dunamodmanager.core.events import DownloadQueueChanged, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.utils.formatting import format_speed
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_label_overflow

logger = logging.getLogger(__name__)


class TaskProgressRow(Gtk.Box):
    """Encapsulates a single active task row with progress bar, labels, and cancel button."""

    def __init__(
        self,
        task_id: str,
        title: str,
        total: int = 0,
        on_cancel: Callable[[], None] | None = None,
        parent_widget: BatchProgressWidget | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2, **kwargs)
        self.task_id = task_id
        self.title = title
        self.total = total
        self.on_cancel = on_cancel
        self.parent_widget = parent_widget
        self._hide_timer_id: int | None = None
        self._pulse_timer_id: int | None = None

        self.add_css_class("task-progress-row")
        self.set_margin_top(2)
        self.set_margin_bottom(2)

        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header_box.set_size_request(-1, 20)

        self.status_label = Gtk.Label(label=title)
        self.status_label.set_halign(Gtk.Align.START)
        self.status_label.set_hexpand(True)
        self.status_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.status_label.add_css_class("caption")
        self.status_label.add_css_class("heading")

        self.counter_label = Gtk.Label(label=f"0/{total}" if total > 0 else "")
        self.counter_label.set_halign(Gtk.Align.END)
        self.counter_label.add_css_class("caption")
        self.counter_label.add_css_class("dim-label")

        cancel_tooltip = translate("ui.library_pane.cancel_operation")
        self.cancel_btn = icons.create_symbolic_button(
            icons.STOP,
            css_classes=["flat", "circular", "compact-cancel-btn"],
            tooltip_text=cancel_tooltip,
        )
        self.cancel_btn.update_property([Gtk.AccessibleProperty.LABEL], [cancel_tooltip])
        self.cancel_btn.set_valign(Gtk.Align.CENTER)
        self.cancel_btn.set_visible(on_cancel is not None)
        self.cancel_btn.connect("clicked", self._on_cancel_clicked)

        header_box.append(self.status_label)
        header_box.append(self.counter_label)
        header_box.append(self.cancel_btn)
        self.append(header_box)

        self.item_label = Gtk.Label(label="")
        self.item_label.set_halign(Gtk.Align.START)
        configure_label_overflow(
            self.item_label,
            "",
            kind=TextKind.IDENTIFIER,
            hexpand=True,
        )
        self.item_label.add_css_class("caption")
        self.item_label.add_css_class("dim-label")
        self.append(self.item_label)

        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_hexpand(True)
        self.append(self.progress_bar)

        self.connect("destroy", self._on_destroy)

        if self.total <= 0:
            self.start_pulsing()

        if self.task_id == "downloads":
            self.set_cursor_from_name("pointer")
            view_downloads_label = translate("ui.library_pane.view_downloads")
            self.set_tooltip_text(view_downloads_label)
            self.set_focusable(True)
            self.set_property("accessible-role", Gtk.AccessibleRole.BUTTON)
            self.update_property([Gtk.AccessibleProperty.LABEL], [view_downloads_label])
            click_gesture = Gtk.GestureClick.new()
            click_gesture.set_button(1)
            click_gesture.connect("released", self._on_row_clicked)
            self.add_controller(click_gesture)

            key_controller = Gtk.EventControllerKey.new()
            key_controller.connect("key-pressed", self._on_row_key_pressed)
            self.add_controller(key_controller)

    def _on_destroy(self, *_args: Any) -> None:
        self.stop_pulsing()
        if self._hide_timer_id:
            GLib.source_remove(self._hide_timer_id)
            self._hide_timer_id = None

    def start_pulsing(self, interval_ms: int = 30, step: float = 0.04) -> None:
        """Start smooth high-frequency pulsing for indeterminate progress."""
        if self._pulse_timer_id is not None:
            return
        self.progress_bar.set_pulse_step(step)
        self.progress_bar.pulse()

        def _tick() -> bool:
            self.progress_bar.pulse()
            return GLib.SOURCE_CONTINUE

        self._pulse_timer_id = GLib.timeout_add(interval_ms, _tick)

    def stop_pulsing(self) -> None:
        """Stop indeterminate pulsing animation."""
        if self._pulse_timer_id is not None:
            try:
                GLib.source_remove(self._pulse_timer_id)
            except Exception as e:
                logger.debug("Failed to remove pulse timer: %s", e)
            self._pulse_timer_id = None

    def _activate_row(self) -> None:
        """Navigate to the downloads tab when activating the downloads progress row."""
        if self.task_id != "downloads":
            return
        win: Any = None
        if self.parent_widget and getattr(self.parent_widget, "window", None):
            win = self.parent_widget.window
        else:
            root = self.get_root()
            if root and isinstance(root, Gtk.Window):
                win = root
        if win and hasattr(win, "navigation") and win.navigation:
            win.navigation.switch_to_downloads()

    def _on_row_clicked(
        self,
        _gesture: Gtk.GestureClick,
        _n_press: int,
        _x: float,
        _y: float,
    ) -> None:
        """Navigate to the downloads tab when clicking the downloads progress row."""
        self._activate_row()

    def _on_row_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        """Activate the downloads progress row with Enter or Space."""
        if self.cancel_btn.has_focus():
            return False
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space):
            self._activate_row()
            return True
        return False

    def _on_cancel_clicked(self, _btn: Gtk.Button) -> None:
        """Handle user clicking the cancel button."""
        self.stop_pulsing()
        self.cancel_btn.set_sensitive(False)
        self.item_label.set_text(translate("ui.library_pane.cancelling"))
        if self.on_cancel:
            try:
                self.on_cancel()
            except Exception as e:
                logger.error(f"Error executing cancel callback for task {self.task_id}: {e}")

    def update_progress(self, current: int, total: int, item_name: str = "") -> None:
        """Update progress bar fraction and labels."""
        self.total = total
        if total > 0:
            self.stop_pulsing()
            fraction = min(1.0, max(0.0, current / total))
            self.progress_bar.set_fraction(fraction)
            self.counter_label.set_text(f"{current}/{total}")
        else:
            self.start_pulsing()
            self.counter_label.set_text(f"{current}" if current > 0 else "")

        if item_name:
            self.item_label.set_text(item_name)
            self.item_label.set_tooltip_text(item_name)

    def finish_progress(
        self,
        summary: str = "Complete",
        hide_delay_sec: int = 3,
        *,
        generation: int | None = None,
    ) -> None:
        """Complete progress and schedule row auto-removal."""
        self.stop_pulsing()
        self.progress_bar.set_fraction(1.0)
        self.item_label.set_text(summary)
        self.cancel_btn.set_visible(False)

        if self._hide_timer_id:
            try:
                GLib.source_remove(self._hide_timer_id)
            except Exception as e:
                logger.debug("Failed to remove hide timer: %s", e)
            self._hide_timer_id = None

        def _remove() -> bool:
            self._hide_timer_id = None
            if self.parent_widget:
                self.parent_widget.remove_task(self.task_id, expected_generation=generation)
            return GLib.SOURCE_REMOVE

        self._hide_timer_id = GLib.timeout_add_seconds(hide_delay_sec, _remove)


class BatchProgressWidget(Gtk.Revealer):
    """
    Multi-task batch operations coordinator for the sidebar.
    Displays one or more concurrent operations with individual progress bars and cancel buttons,
    strictly bounding vertical space with a scrollable container.
    """

    def __init__(self, window: Any | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.window = window
        self.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.set_reveal_child(False)

        self._tasks: dict[str, TaskProgressRow] = {}
        self._task_generations: dict[str, int] = {}
        self._task_lock = threading.Lock()
        self._last_task_update_times: dict[str, float] = {}

        self._downloads_poll_id: int | None = None
        self._downloads_monitor_closed = False
        self._had_active_downloads: bool = False

        progress_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        progress_card.add_css_class("card")
        progress_card.set_margin_start(8)
        progress_card.set_margin_end(8)
        progress_card.set_margin_top(4)
        progress_card.set_margin_bottom(6)

        # ScrolledWindow with max_content_height to bound vertical space
        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroller.set_max_content_height(120)
        self.scroller.set_propagate_natural_height(True)
        configure_touch_friendly_nested_scroller(self.scroller)
        progress_card.append(self.scroller)

        self.tasks_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.tasks_box.set_margin_start(8)
        self.tasks_box.set_margin_end(8)
        self.tasks_box.set_margin_top(6)
        self.tasks_box.set_margin_bottom(6)
        self.scroller.set_child(self.tasks_box)

        self.set_child(progress_card)
        self._unsub_download_queue = event_bus.subscribe(
            DownloadQueueChanged, lambda _event: self.start_downloads_monitor(), dispatch_to_ui=True
        )
        self.connect("destroy", self._on_destroy)
        self.start_downloads_monitor()

    def _on_destroy(self, *_args: Any) -> None:
        with self._task_lock:
            self._downloads_monitor_closed = True
        self._unsub_download_queue()
        self.stop_downloads_monitor()
        self._tasks.clear()

    # Multi-task API
    def start_task(
        self,
        task_id: str,
        title: str,
        total: int = 0,
        on_cancel: Callable[[], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> None:
        """Start or restart a named progress task."""
        resolved_on_cancel = cancel_token.set if cancel_token is not None else on_cancel

        with self._task_lock:
            if self._downloads_monitor_closed:
                return
            generation = self._task_generations.get(task_id, 0) + 1
            self._task_generations[task_id] = generation
            self._last_task_update_times.pop(task_id, None)

        def _apply():
            with self._task_lock:
                if self._downloads_monitor_closed or generation != self._task_generations.get(
                    task_id, 0
                ):
                    return GLib.SOURCE_REMOVE
            task = self._tasks.get(task_id)
            if task is not None:
                if task._hide_timer_id:
                    try:
                        GLib.source_remove(task._hide_timer_id)
                    except Exception as e:
                        logger.debug("Failed to remove task hide timer: %s", e)
                    task._hide_timer_id = None
                task.title = title
                task.total = total
                task.on_cancel = resolved_on_cancel
                task.status_label.set_text(title)
                task.counter_label.set_text(f"0/{total}" if total > 0 else "")
                task.item_label.set_text("")
                task.cancel_btn.set_visible(resolved_on_cancel is not None)
                task.cancel_btn.set_sensitive(True)
                if total > 0:
                    task.stop_pulsing()
                    task.progress_bar.set_fraction(0.0)
                else:
                    task.start_pulsing()
            else:
                task = TaskProgressRow(
                    task_id=task_id,
                    title=title,
                    total=total,
                    on_cancel=resolved_on_cancel,
                    parent_widget=self,
                )
                self._tasks[task_id] = task
                self.tasks_box.append(task)

            self.set_reveal_child(True)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_apply)

    def update_task(self, task_id: str, current: int, total: int, item_name: str = "") -> None:
        """Update progress on a specific named task with rate-limiting."""
        now = time.monotonic()
        with self._task_lock:
            if self._downloads_monitor_closed:
                return
            last_time = self._last_task_update_times.get(task_id, 0.0)
            if total > 0 and current < total and (now - last_time) < 0.05:
                return
            self._last_task_update_times[task_id] = now
            generation = self._task_generations.get(task_id, 0)

        def _apply():
            with self._task_lock:
                if self._downloads_monitor_closed or generation != self._task_generations.get(
                    task_id, 0
                ):
                    return GLib.SOURCE_REMOVE
            task = self._tasks.get(task_id)
            if task:
                task.update_progress(current, total, item_name)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_apply)

    def finish_task(
        self,
        task_id: str,
        summary: str = "Complete",
        hide_delay_sec: int = 3,
    ) -> None:
        """Finish a specific named task and schedule its auto-removal."""

        with self._task_lock:
            if self._downloads_monitor_closed:
                return
            generation = self._task_generations.get(task_id, 0)

        def _apply():
            with self._task_lock:
                if self._downloads_monitor_closed or generation != self._task_generations.get(
                    task_id, 0
                ):
                    return GLib.SOURCE_REMOVE
            task = self._tasks.get(task_id)
            if task:
                task.finish_progress(summary, hide_delay_sec=hide_delay_sec, generation=generation)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_apply)

    def remove_task(self, task_id: str, *, expected_generation: int | None = None) -> None:
        """Remove a task from display and hide container if empty."""
        with self._task_lock:
            current_gen = self._task_generations.get(task_id, 0)
            if expected_generation is not None and current_gen != expected_generation:
                return
            self._task_generations[task_id] = current_gen + 1
            self._last_task_update_times.pop(task_id, None)
        task = self._tasks.pop(task_id, None)
        if task:
            task.stop_pulsing()
            if task._hide_timer_id:
                try:
                    GLib.source_remove(task._hide_timer_id)
                except Exception as e:
                    logger.debug("Failed to remove task hide timer: %s", e)
                task._hide_timer_id = None
            try:
                self.tasks_box.remove(task)
            except Exception as e:
                logger.debug("Failed to remove task row: %s", e)

        if not self._tasks:
            self.set_reveal_child(False)

    # Downloads queue background monitor
    def start_downloads_monitor(self, poll_interval_ms: int = 1000) -> None:
        """Start polling the downloader queue to automatically reflect downloads progress."""
        if self._downloads_poll_id is not None or self._downloads_monitor_closed:
            return
        self._downloads_poll_id = GLib.timeout_add(poll_interval_ms, self._poll_downloads)

    def stop_downloads_monitor(self) -> None:
        """Stop polling the downloader queue and cancel pending hide timers."""
        if self._downloads_poll_id is not None:
            try:
                GLib.source_remove(self._downloads_poll_id)
            except Exception as e:
                logger.debug("Failed to remove downloads poll timer: %s", e)
            self._downloads_poll_id = None

        for task in list(self._tasks.values()):
            task.stop_pulsing()
            if task._hide_timer_id:
                try:
                    GLib.source_remove(task._hide_timer_id)
                except Exception as e:
                    logger.debug("Failed to remove task hide timer: %s", e)
                task._hide_timer_id = None

    def _poll_downloads(self) -> bool:
        try:
            from dunamodmanager.core.downloader import downloader
            from dunamodmanager.core.models.enums import DownloadStatus

            jobs = downloader.get_jobs()
            active_jobs = [
                j
                for j in jobs
                if j.status
                in (DownloadStatus.DOWNLOADING, DownloadStatus.QUEUED, DownloadStatus.PAUSED)
            ]

            if active_jobs:
                active_count = len(active_jobs)
                total_downloaded = sum(j.downloaded_bytes for j in active_jobs)
                total_expected = sum(j.total_bytes for j in active_jobs if j.total_bytes > 0)
                speed = downloader.get_total_speed()

                if all(j.status == DownloadStatus.PAUSED for j in active_jobs):
                    speed_str = translate("ui.navigation.sidebar.batch_progress.downloads_paused")
                else:
                    speed_str = format_speed(speed)

                if active_count > 1:
                    task_title = translate("ui.navigation.sidebar.batch_progress.downloads_title")
                    desc_text = translate(
                        "ui.navigation.sidebar.batch_progress.downloads_count_speed",
                        count=active_count,
                        speed=speed_str,
                    )
                else:
                    task_title = translate("ui.navigation.sidebar.batch_progress.downloading_title")
                    downloading_job = next(
                        (j for j in active_jobs if j.status == DownloadStatus.DOWNLOADING),
                        active_jobs[0],
                    )
                    raw_title = (
                        downloading_job.title
                        or downloading_job.expected_filename
                        or f"Mod {downloading_job.mod_uid}"
                    )
                    desc_text = translate(
                        "ui.navigation.sidebar.batch_progress.downloads_item_speed",
                        title=raw_title,
                        speed=speed_str,
                    )

                task_id = "downloads"
                if task_id not in self._tasks:

                    def _pause_downloads() -> None:
                        downloader.pause_all()

                    self.start_task(
                        task_id=task_id,
                        title=task_title,
                        total=total_expected,
                        on_cancel=_pause_downloads,
                    )

                dl_mb = total_downloaded / (1024 * 1024)
                tot_mb = total_expected / (1024 * 1024)
                counter_str = f"{dl_mb:.1f}/{tot_mb:.1f} MB" if total_expected > 0 else speed_str

                def _apply_download_update():
                    if self._downloads_monitor_closed:
                        return GLib.SOURCE_REMOVE
                    task = self._tasks.get(task_id)
                    if task:
                        task.status_label.set_text(task_title)
                        if total_expected > 0:
                            task.stop_pulsing()
                            fraction = min(1.0, max(0.0, total_downloaded / total_expected))
                            task.progress_bar.set_fraction(fraction)
                        else:
                            task.start_pulsing()
                        task.counter_label.set_text(counter_str)
                        task.item_label.set_text(desc_text)
                        task.item_label.set_tooltip_text(desc_text)
                        pause_tooltip = translate(
                            "ui.navigation.sidebar.batch_progress.pause_all_tooltip"
                        )
                        task.cancel_btn.set_tooltip_text(pause_tooltip)
                        task.cancel_btn.update_property(
                            [Gtk.AccessibleProperty.LABEL], [pause_tooltip]
                        )
                    return GLib.SOURCE_REMOVE

                GLib.idle_add(_apply_download_update)
                self._had_active_downloads = True
            elif getattr(self, "_had_active_downloads", False):
                self._had_active_downloads = False
                if "downloads" in self._tasks:
                    self.finish_task(
                        "downloads",
                        summary=translate(
                            "ui.navigation.sidebar.batch_progress.all_downloads_complete"
                        ),
                        hide_delay_sec=3,
                    )
            if not active_jobs:
                self._downloads_poll_id = None
                return GLib.SOURCE_REMOVE
        except Exception as e:
            logger.debug("Downloads monitor error: %s", e)
        return True

    # Single-task convenience API
    def start_progress(
        self,
        title: str,
        total: int = 0,
        on_cancel: Callable[[], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> None:
        self.start_task("default", title, total, on_cancel=on_cancel, cancel_token=cancel_token)

    def update_progress(self, current: int, total: int, item_name: str = "") -> None:
        self.update_task("default", current, total, item_name)

    def finish_progress(self, summary: str = "Complete") -> None:
        self.finish_task("default", summary, hide_delay_sec=5)

    # Aliases
    start_batch_progress = start_progress
    update_batch_progress = update_progress
    finish_batch_progress = finish_progress
    start_batch_task = start_task
    update_batch_task = update_task
    finish_batch_task = finish_task
