"""Central rich text rendering component for GTK 4 / Libadwaita.

Renders BBCode, HTML, and Markdown formatting into a native Gtk.TextView with
interactive link handling, code blocks, quotes, headers, and list formatting.
Designed for mod description rendering and the in-app documentation / wiki viewer.
"""

import logging
import weakref
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.components.rich_text_parser import (
    AlertData as AlertData,
)
from dunamodmanager.gui.components.rich_text_parser import (
    FormattedSpan as FormattedSpan,
)
from dunamodmanager.gui.components.rich_text_parser import (
    RichTextParser as RichTextParser,
)
from dunamodmanager.gui.components.rich_text_parser import (
    TableData as TableData,
)
from dunamodmanager.gui.components.rich_text_parser import (
    extract_description_summary as extract_description_summary,
)
from dunamodmanager.gui.symbolic_icons import (
    CAUTION,
    IMPORTANT,
    INFORMATION,
    TIP,
    WARNING,
    create_symbolic_icon,
)
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.desktop import open_path, open_url
from dunamodmanager.gui.utils.gtk_types import OrientationValue
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller
from dunamodmanager.gui.utils.text_overflow import TextKind, configure_label_overflow

logger = logging.getLogger(__name__)


def _connect_theme_listener(
    widget: "CodeBlockWidget | RichTextView", handlers: list[tuple[Adw.StyleManager, int]]
) -> None:
    widget_ref = weakref.ref(widget)

    def on_theme_changed(style_manager: Adw.StyleManager, _pspec: Any) -> None:
        viewer = widget_ref()
        if viewer is not None:
            viewer._apply_theme_colors()
            return
        for _, handler_id in handlers:
            if style_manager.handler_is_connected(handler_id):
                style_manager.disconnect(handler_id)
        handlers.clear()

    try:
        style_manager = Adw.StyleManager.get_default()
        for signal in ("notify::dark", "notify::high-contrast"):
            handlers.append((style_manager, style_manager.connect(signal, on_theme_changed)))
    except Exception as err:
        logger.debug("StyleManager connection skipped in %s: %s", type(widget).__name__, err)


def _get_rich_text_palette(style_manager: Any | None = None) -> dict[str, str]:
    """Return theme-adapted foreground/background hex colors for rich text elements."""
    if style_manager is None:
        try:
            style_manager = Adw.StyleManager.get_default()
        except Exception as err:
            logger.debug("StyleManager unavailable, falling back to dark palette: %s", err)
            style_manager = None

    is_dark = bool(style_manager.get_dark()) if style_manager is not None else True
    is_hc = bool(style_manager.get_high_contrast()) if style_manager is not None else False

    if is_dark:
        if is_hc:
            return {
                "code_widget_bg": "#0d0d10",
                "code_widget_fg": "#ffffff",
                "code_block_bg": "#0d0d10",
                "code_block_fg": "#ffffff",
                "code_inline_bg": "#1a1a20",
                "code_inline_fg": "#ffffff",
                "muted_fg": "#deddda",
                "highlight_bg": "#5c4d00",
                "highlight_fg": "#ffffff",
                "task_checked_fg": "#8ff0a4",
                "link_fg": "#99c1f1",
                "link_focus_bg": "#2b4263",
            }
        return {
            "code_widget_bg": "#181a20",
            "code_widget_fg": "#e8e8ec",
            "code_block_bg": "#1e2026",
            "code_block_fg": "#e8e8ec",
            "code_inline_bg": "#2c2e38",
            "code_inline_fg": "#f2f2f5",
            "muted_fg": "#9a9996",
            "highlight_bg": "#443c10",
            "highlight_fg": "#f8e45c",
            "task_checked_fg": "#57e389",
            "link_fg": "#78aeed",
            "link_focus_bg": "#24364d",
        }

    if is_hc:
        return {
            "code_widget_bg": "#f0f0f4",
            "code_widget_fg": "#000000",
            "code_block_bg": "#f0f0f4",
            "code_block_fg": "#000000",
            "code_inline_bg": "#e6e6ec",
            "code_inline_fg": "#000000",
            "muted_fg": "#241f31",
            "highlight_bg": "#f6d32d",
            "highlight_fg": "#000000",
            "task_checked_fg": "#0e5a22",
            "link_fg": "#1a5fb4",
            "link_focus_bg": "#cfe0f5",
        }

    return {
        "code_widget_bg": "#eceef2",
        "code_widget_fg": "#1e2026",
        "code_block_bg": "#eceef2",
        "code_block_fg": "#1e2026",
        "code_inline_bg": "#e4e7ed",
        "code_inline_fg": "#1e2026",
        "muted_fg": "#5e5c64",
        "highlight_bg": "#f9f06b",
        "highlight_fg": "#1e1e1e",
        "task_checked_fg": "#146c2e",
        "link_fg": "#1a5fb4",
        "link_focus_bg": "#dce8f8",
    }


DEFAULT_IMAGE_MAX_WIDTH: int = 960
DEFAULT_IMAGE_MAX_HEIGHT: int = 720


def _connect_weak(controller: Gtk.EventController, signal: str, method: Callable[..., Any]) -> int:
    """Connect an event controller signal through a weak method reference."""
    method_ref = weakref.WeakMethod(method)

    def dispatch(*args: Any) -> Any:
        callback = method_ref()
        return callback(*args) if callback is not None else False

    return controller.connect(signal, dispatch)


class _ScaledImagePicture(Gtk.Picture):
    """Gtk.Picture that scales proportionally to available width within maximum bounds."""

    def __init__(
        self,
        max_width: int = DEFAULT_IMAGE_MAX_WIDTH,
        max_height: int = DEFAULT_IMAGE_MAX_HEIGHT,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._max_width = max(1, int(max_width))
        self._max_height = max(1, int(max_height))
        self.set_can_shrink(True)
        self.set_content_fit(Gtk.ContentFit.CONTAIN)

    def _capped_natural_size(self) -> tuple[int, int]:
        paintable = self.get_paintable()
        if paintable is None:
            return 0, 0
        intrinsic_w = paintable.get_intrinsic_width()
        intrinsic_h = paintable.get_intrinsic_height()
        if intrinsic_w <= 0 or intrinsic_h <= 0:
            return 0, 0
        scale = min(1.0, self._max_width / intrinsic_w, self._max_height / intrinsic_h)
        return max(1, round(intrinsic_w * scale)), max(1, round(intrinsic_h * scale))

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: OrientationValue, for_size: int) -> tuple[int, int, int, int]:
        cap_w, cap_h = self._capped_natural_size()
        if cap_w <= 0 or cap_h <= 0:
            return 0, 0, -1, -1

        if orientation == Gtk.Orientation.HORIZONTAL:
            if for_size >= 0:
                eff_h = min(for_size, cap_h)
                if eff_h <= 0:
                    return 0, 0, -1, -1
                width = min(cap_w, max(1, round(eff_h * cap_w / cap_h)))
                return 0, width, -1, -1
            return 0, cap_w, -1, -1

        if for_size >= 0:
            eff_w = min(for_size, cap_w)
            if eff_w <= 0:
                return 0, 0, -1, -1
            height = min(cap_h, max(1, round(eff_w * cap_h / cap_w)))
            return height, height, -1, -1
        return 0, cap_h, -1, -1


class ImageBlockWidget(Gtk.Box):
    """Displays a local documentation image with responsive scaling, caption, and actions."""

    def __init__(
        self,
        image_path: Path,
        alt_text: str = "",
        url: str | None = None,
        on_link_clicked: Callable[[str], bool | None] | None = None,
        max_width: int = DEFAULT_IMAGE_MAX_WIDTH,
        max_height: int = DEFAULT_IMAGE_MAX_HEIGHT,
        **kwargs: Any,
    ) -> None:
        if url and "accessible_role" not in kwargs:
            kwargs["accessible_role"] = Gtk.AccessibleRole.LINK
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4, **kwargs)
        self.add_css_class("markdown-image-box")
        self.set_halign(Gtk.Align.FILL)
        self.set_hexpand(True)
        self.set_margin_top(8)
        self.set_margin_bottom(8)

        picture_kwargs: dict[str, Any] = {}
        if not url:
            picture_kwargs["accessible_role"] = Gtk.AccessibleRole.BUTTON
        picture = _ScaledImagePicture(
            max_width=max_width,
            max_height=max_height,
            **picture_kwargs,
        )
        picture.set_halign(Gtk.Align.CENTER)
        picture.add_css_class("markdown-image")
        self.append(picture)

        self._image_path: Path = Path(image_path)
        self._url: str | None = url
        self._picture: _ScaledImagePicture | None = picture
        self._click_owner: Gtk.Widget | None = None
        self._click_gesture: Gtk.GestureClick | None = None
        self._click_handler_id: int = 0
        self._key_owner: Gtk.Widget | None = None
        self._key_controller: Gtk.EventControllerKey | None = None
        self._key_handler_id: int = 0
        self._on_link_clicked = on_link_clicked
        self._cleaned_up = False

        if alt_text and alt_text.strip():
            caption = Gtk.Label(label=alt_text.strip())
            caption.add_css_class("caption")
            caption.add_css_class("dim-label")
            caption.set_halign(Gtk.Align.CENTER)
            caption.set_justify(Gtk.Justification.CENTER)
            caption.set_wrap(True)
            caption.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.append(caption)

        if url:
            self.set_focusable(True)
            picture.set_cursor_from_name("pointer")
            a11y_label = alt_text.strip() if alt_text and alt_text.strip() else url
            self.update_property([Gtk.AccessibleProperty.LABEL], [a11y_label])
            click = Gtk.GestureClick.new()
            click.set_button(1)
            self._click_handler_id = _connect_weak(click, "released", self._on_click_released)
            self.add_controller(click)
            self._click_gesture = click
            self._click_owner = self

            key_ctrl = Gtk.EventControllerKey.new()
            self._key_handler_id = _connect_weak(key_ctrl, "key-pressed", self._on_key_pressed)
            self.add_controller(key_ctrl)
            self._key_controller = key_ctrl
            self._key_owner = self

        owner_ref = weakref.ref(self)

        def loaded(texture: Gdk.Texture | None) -> None:
            owner = owner_ref()
            if owner is None or owner._cleaned_up or owner._picture is None or texture is None:
                return
            picture = owner._picture
            picture.set_paintable(texture)
            if url:
                return
            open_tooltip = translate("ui.common.rich_text.double_click_image_tooltip")
            picture.set_tooltip_text(open_tooltip)
            picture.set_cursor_from_name("pointer")
            picture.set_focusable(True)
            a11y_label = (
                alt_text.strip() if alt_text and alt_text.strip() else owner._image_path.name
            )
            picture.update_property(
                [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                [a11y_label, open_tooltip],
            )
            click = Gtk.GestureClick.new()
            click.set_button(1)
            owner._click_handler_id = _connect_weak(click, "pressed", owner._on_image_click_pressed)
            picture.add_controller(click)
            owner._click_gesture = click
            owner._click_owner = picture

            key_ctrl = Gtk.EventControllerKey.new()
            owner._key_handler_id = _connect_weak(key_ctrl, "key-pressed", owner._on_key_pressed)
            picture.add_controller(key_ctrl)
            owner._key_controller = key_ctrl
            owner._key_owner = picture

        def _load_bounded_texture() -> Gdk.Texture | None:
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf

            from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture

            path_str = str(image_path)
            target_w = max_width * 2
            target_h = max_height * 2
            fmt, img_w, img_h = GdkPixbuf.Pixbuf.get_file_info(path_str)
            if fmt is not None and img_w > 0 and img_h > 0:
                if img_w <= target_w and img_h <= target_h:
                    return Gdk.Texture.new_from_filename(path_str)
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(path_str, target_w, target_h, True)
                return pixbuf_to_texture(pixbuf) if pixbuf is not None else None
            return Gdk.Texture.new_from_filename(path_str)

        self._load_task: Any = run_in_background(
            _load_bounded_texture,
            loaded,
            lambda err: logger.warning("Cannot decode documentation image %s: %s", image_path, err),
        )

    def _activate_link(self) -> None:
        if self._cleaned_up:
            return
        url = self._url
        if not url:
            return
        handled = False
        if self._on_link_clicked:
            try:
                handled = bool(self._on_link_clicked(url))
            except Exception as e:
                logger.debug("Image link click handler failed for '%s': %s", url, e)
        if not handled:
            open_url(url)

    def _open_image(self) -> None:
        if self._cleaned_up or self._picture is None or self._picture.get_paintable() is None:
            return
        open_path(self._image_path)

    def _on_click_released(
        self, _gest: Gtk.GestureClick, n_press: int, _x: float, _y: float
    ) -> None:
        if n_press == 1:
            self._activate_link()

    def _on_image_click_pressed(
        self, _gest: Gtk.GestureClick, n_press: int, _x: float, _y: float
    ) -> None:
        if n_press == 2:
            self._open_image()

    def _on_key_pressed(
        self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, state: Gdk.ModifierType
    ) -> bool:
        mods = state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK)
        if mods:
            return False
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space):
            if self._url:
                self._activate_link()
            else:
                self._open_image()
            return True
        return False

    def cleanup(self) -> None:
        """Disconnect signal handlers and release picture paintable."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        load_task = getattr(self, "_load_task", None)
        if load_task is not None:
            self._load_task = None
            cancel = getattr(load_task, "cancel", None)
            if callable(cancel):
                cancel()
        if self._click_gesture is not None:
            if self._click_handler_id and self._click_gesture.handler_is_connected(
                self._click_handler_id
            ):
                self._click_gesture.disconnect(self._click_handler_id)
            if self._click_owner is not None:
                self._click_owner.remove_controller(self._click_gesture)
            self._click_gesture = None
            self._click_owner = None
            self._click_handler_id = 0
        if self._key_controller is not None:
            if self._key_handler_id and self._key_controller.handler_is_connected(
                self._key_handler_id
            ):
                self._key_controller.disconnect(self._key_handler_id)
            if self._key_owner is not None:
                self._key_owner.remove_controller(self._key_controller)
            self._key_controller = None
            self._key_owner = None
            self._key_handler_id = 0
        if self._picture is not None:
            self._picture.set_cursor(None)
            self._picture.set_paintable(None)
            self._picture = None
        self._on_link_clicked = None


class _AutoReserveHScrollWindow(Gtk.ScrolledWindow):
    """ScrolledWindow that reserves non-overlay horizontal scrollbar height when overflowing.

    GTK 4 does not include an AUTOMATIC horizontal scrollbar's height in vertical
    ``measure()`` requests. On single-line code blocks or compact tables with
    ``overlay-scrolling`` disabled, the scrollbar otherwise consumes the viewport's
    height and hides the content behind the bar.
    """

    def __init__(self) -> None:
        super().__init__()
        self._reserving_hbar = False
        self._hadj_cids: list[tuple[Gtk.Adjustment, int]] = []
        self.connect("notify::hadjustment", self._on_hadj_replaced)
        self.connect("destroy", self._on_destroy)
        self._bind_hadj(self.get_hadjustment())

    def _unbind_hadj(self) -> None:
        for adj, cid in self._hadj_cids:
            if adj.handler_is_connected(cid):
                adj.disconnect(cid)
        self._hadj_cids.clear()

    def _bind_hadj(self, adj: Gtk.Adjustment | None) -> None:
        if adj is None:
            return
        for prop in ("notify::upper", "notify::page-size"):
            self._hadj_cids.append((adj, adj.connect(prop, self._on_hadj_bounds_changed)))

    def _on_hadj_replaced(self, *_args: Any) -> None:
        self._unbind_hadj()
        self._bind_hadj(self.get_hadjustment())
        self._sync_hbar_reserve()

    def _on_hadj_bounds_changed(self, *_args: Any) -> None:
        self._sync_hbar_reserve()

    def _on_destroy(self, *_args: Any) -> None:
        self._unbind_hadj()

    def _needs_hbar(self) -> bool:
        if self.get_overlay_scrolling() or self.get_policy()[0] != Gtk.PolicyType.AUTOMATIC:
            return False
        adj = self.get_hadjustment()
        if adj is None or adj.get_page_size() <= 0:
            return False
        return (adj.get_upper() - adj.get_page_size()) > 0.5

    def _sync_hbar_reserve(self) -> None:
        needed = self._needs_hbar()
        if needed != self._reserving_hbar:
            self._reserving_hbar = needed
            self.queue_resize()

    def do_measure(self, orientation: OrientationValue, for_size: int) -> tuple[int, int, int, int]:
        min_s, nat_s, _min_b, _nat_b = Gtk.ScrolledWindow.do_measure(self, orientation, for_size)
        if orientation == Gtk.Orientation.HORIZONTAL:
            return min_s, nat_s, -1, -1
        if self._reserving_hbar:
            hbar = self.get_hscrollbar()
            if hbar is not None:
                h_min, h_nat, _, _ = hbar.measure(Gtk.Orientation.VERTICAL, -1)
                return min_s + h_min, nat_s + h_nat, -1, -1
        return min_s, nat_s, -1, -1


class CodeBlockWidget(Gtk.Frame):
    """Monospace code block widget with dedicated scrolling and theme-aware styling."""

    def __init__(self, code_text: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.add_css_class("code-block-frame")
        self.set_hexpand(True)
        self.set_halign(Gtk.Align.FILL)
        self.set_margin_top(4)
        self.set_margin_bottom(4)

        clean_code = code_text.strip("\r\n")
        lines = clean_code.split("\n") if clean_code else []
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        clean_code = "\n".join(lines)
        line_count = max(1, len(lines))

        scroller = _AutoReserveHScrollWindow()
        v_policy = Gtk.PolicyType.AUTOMATIC if line_count > 10 else Gtk.PolicyType.NEVER
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, v_policy)
        scroller.set_propagate_natural_height(True)
        scroller.set_propagate_natural_width(False)
        configure_touch_friendly_nested_scroller(scroller)

        calc_height = line_count * 19 + 16
        scroller.set_max_content_height(240)
        scroller.set_min_content_height(min(calc_height, 240))
        scroller.set_hexpand(True)

        text_view = Gtk.TextView()
        text_view.set_editable(False)
        text_view.set_cursor_visible(False)
        text_view.set_focusable(True)
        text_view.set_wrap_mode(Gtk.WrapMode.NONE)
        text_view.set_monospace(True)
        text_view.set_top_margin(8)
        text_view.set_bottom_margin(8)
        text_view.set_left_margin(12)
        text_view.set_right_margin(12)
        text_view.set_hexpand(True)
        text_view.add_css_class("code-block-view")

        palette = _get_rich_text_palette()
        buf = text_view.get_buffer()
        self._code_tag = buf.create_tag(
            "code_text",
            family="monospace",
            scale=1.0,
            foreground=palette["code_widget_fg"],
            background=palette["code_widget_bg"],
        )
        buf.insert_with_tags_by_name(buf.get_end_iter(), clean_code, "code_text")

        self._text_view = text_view
        self._style_handler_ids: list[tuple[Adw.StyleManager, int]] = []
        self._cleaned_up = False
        _connect_theme_listener(self, self._style_handler_ids)

        scroller.set_child(text_view)
        child = scroller.get_child()
        if isinstance(child, Gtk.Viewport):
            child.set_scroll_to_focus(False)
        self.set_child(scroller)

    def _apply_theme_colors(self, *_args: Any) -> None:
        if self._cleaned_up or self._code_tag is None:
            return
        palette = _get_rich_text_palette()
        self._code_tag.set_property("foreground", palette["code_widget_fg"])
        self._code_tag.set_property("background", palette["code_widget_bg"])

    def cleanup(self) -> None:
        """Disconnect theme listener signal handlers."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        for sm, hid in self._style_handler_ids:
            if hid and sm.handler_is_connected(hid):
                sm.disconnect(hid)
        self._style_handler_ids.clear()
        self._code_tag = None


class SpoilerBlockWidget(Gtk.Expander):
    """Collapsible spoiler expander widget."""

    def __init__(
        self,
        title: str,
        content: str,
        on_url_hover: Callable[[str | None], None] | None = None,
        on_link_clicked: Callable[[str], bool | None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.set_expanded(False)
        self.set_hexpand(True)
        self.set_halign(Gtk.Align.FILL)
        self.set_margin_top(4)
        self.set_margin_bottom(4)

        title_text = (title or "").strip() or "Spoiler"
        esc_title = safe_markup_escape(title_text)
        lbl_header = Gtk.Label()
        lbl_header.set_markup(f"<i>{esc_title}</i>")
        lbl_header.add_css_class("dim-label")
        lbl_header.set_xalign(0.0)
        self.set_label_widget(lbl_header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_hexpand(True)
        box.set_halign(Gtk.Align.FILL)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(16)
        box.set_margin_end(8)

        tv = RichTextView(on_link_clicked=on_link_clicked)
        tv.on_url_hover = on_url_hover
        tv.set_hexpand(True)
        tv.set_editable(False)
        tv.set_cursor_visible(False)
        tv.set_top_margin(0)
        tv.set_bottom_margin(0)
        tv.set_rich_text(content.strip())
        box.append(tv)
        self._body_view: RichTextView | None = tv
        self._cleaned_up = False

        self.set_child(box)

    def cleanup(self) -> None:
        """Clean up the nested rich text view so spoiler contents can be collected."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        if self._body_view is not None:
            self._body_view.cleanup()
            self._body_view = None


class TableBlockWidget(Gtk.Frame):
    """Render structured tabular data with zebra striping and column alignments."""

    def __init__(
        self,
        table_data: TableData,
        on_url_hover: Callable[[str | None], None] | None = None,
        on_link_clicked: Callable[[str], bool | None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.add_css_class("markdown-table-frame")
        self.set_hexpand(True)
        self.set_halign(Gtk.Align.FILL)
        self.set_margin_top(6)
        self.set_margin_bottom(6)

        scroller = _AutoReserveHScrollWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        scroller.set_propagate_natural_height(True)
        scroller.set_propagate_natural_width(True)
        scroller.set_hexpand(True)
        configure_touch_friendly_nested_scroller(scroller)

        grid = Gtk.Grid()
        grid.set_column_spacing(0)
        grid.set_row_spacing(0)
        grid.set_hexpand(True)

        headers = table_data.headers
        rows = table_data.rows
        alignments = table_data.alignments
        parser = RichTextParser()
        self._signal_connections: list[tuple[Any, int]] = []
        self._hover_controllers: list[Gtk.EventControllerMotion] = []
        self._cleaned_up = False

        def _on_cell_motion(
            _controller: Gtk.EventControllerMotion, _x: float, _y: float, label: Gtk.Label
        ) -> None:
            if on_url_hover:
                on_url_hover(label.get_current_uri())

        def _on_cell_leave(_controller: Gtk.EventControllerMotion) -> None:
            if on_url_hover:
                on_url_hover(None)

        def _connect_cell_hover(cell: Gtk.Box, label: Gtk.Label) -> None:
            if on_url_hover is None:
                return
            motion = Gtk.EventControllerMotion.new()
            self._signal_connections.append(
                (motion, motion.connect("motion", _on_cell_motion, label))
            )
            self._signal_connections.append((motion, motion.connect("leave", _on_cell_leave)))
            # Bubble from the label so GTK has already updated its active link.
            cell.add_controller(motion)
            self._hover_controllers.append(motion)

        def _handle_table_link(_lbl: Gtk.Label, uri: str) -> bool:
            if on_link_clicked:
                try:
                    if on_link_clicked(uri):
                        return True
                except Exception as e:
                    logger.debug("Table link activation failed for '%s': %s", uri, e)
            open_url(uri)
            return True

        # 1. Header row
        for col_idx, h_text in enumerate(headers):
            align = alignments[col_idx] if col_idx < len(alignments) else Gtk.Align.START
            xalign = (
                0.0 if align == Gtk.Align.START else (0.5 if align == Gtk.Align.CENTER else 1.0)
            )

            header_cell = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
            header_cell.add_css_class("markdown-table-header")
            header_cell.add_css_class("markdown-table-cell")
            header_cell.set_halign(Gtk.Align.FILL)
            header_cell.set_hexpand(True)

            lbl = Gtk.Label()
            lbl.set_use_markup(True)
            lbl.set_xalign(xalign)
            lbl.set_halign(align)
            lbl.set_hexpand(True)
            h_spans = parser.parse_inline(h_text)
            lbl.set_markup(self._spans_to_markup(h_spans, bold=True))
            self._signal_connections.append((lbl, lbl.connect("activate-link", _handle_table_link)))
            _connect_cell_hover(header_cell, lbl)

            header_cell.append(lbl)
            grid.attach(header_cell, col_idx, 0, 1, 1)

        # 2. Data rows
        for row_idx, row in enumerate(rows, start=1):
            is_alt = row_idx % 2 == 0
            for col_idx in range(len(headers)):
                cell_text = row[col_idx] if col_idx < len(row) else ""
                align = alignments[col_idx] if col_idx < len(alignments) else Gtk.Align.START
                xalign = (
                    0.0 if align == Gtk.Align.START else (0.5 if align == Gtk.Align.CENTER else 1.0)
                )

                data_cell = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
                data_cell.add_css_class("markdown-table-cell")
                if is_alt:
                    data_cell.add_css_class("markdown-table-row-alt")
                data_cell.set_halign(Gtk.Align.FILL)
                data_cell.set_hexpand(True)

                lbl = Gtk.Label()
                lbl.set_use_markup(True)
                lbl.set_xalign(xalign)
                lbl.set_halign(align)
                lbl.set_hexpand(True)
                c_spans = parser.parse_inline(cell_text)
                lbl.set_markup(self._spans_to_markup(c_spans))
                self._signal_connections.append(
                    (lbl, lbl.connect("activate-link", _handle_table_link))
                )
                _connect_cell_hover(data_cell, lbl)

                data_cell.append(lbl)
                grid.attach(data_cell, col_idx, row_idx, 1, 1)

        scroller.set_child(grid)
        self.set_child(scroller)

    def cleanup(self) -> None:
        """Disconnect cell link signal handlers."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        for owner, handler_id in self._signal_connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._signal_connections.clear()
        for controller in self._hover_controllers:
            cell = controller.get_widget()
            if cell is not None:
                cell.remove_controller(controller)
        self._hover_controllers.clear()

    @staticmethod
    def _spans_to_markup(spans: list[FormattedSpan], bold: bool = False) -> str:
        """Converts FormattedSpan objects into valid Pango markup for Gtk.Label."""
        res: list[str] = []
        for s in spans:
            escaped = safe_markup_escape(s.text)
            txt = escaped
            if "code_inline" in s.tags:
                txt = f"<tt>{txt}</tt>"
            if "bold" in s.tags or bold:
                txt = f"<b>{txt}</b>"
            if "italic" in s.tags:
                txt = f"<i>{txt}</i>"
            if "strike" in s.tags:
                txt = f"<s>{txt}</s>"
            if "sub" in s.tags:
                txt = f"<sub>{txt}</sub>"
            if "sup" in s.tags:
                txt = f"<sup>{txt}</sup>"
            if s.url:
                esc_url = safe_markup_escape(s.url)
                txt = f'<a href="{esc_url}">{txt}</a>'
            res.append(txt)
        return "".join(res)


class AlertBlockWidget(Gtk.Frame):
    """Render a GitHub/Obsidian-style alert/callout block with icon and accent border."""

    _ALERT_ICONS: dict[str, str] = {
        "NOTE": INFORMATION,
        "TIP": TIP,
        "IMPORTANT": IMPORTANT,
        "WARNING": WARNING,
        "CAUTION": CAUTION,
    }

    _ALERT_CSS: dict[str, str] = {
        "NOTE": "alert-block-note",
        "TIP": "alert-block-tip",
        "IMPORTANT": "alert-block-important",
        "WARNING": "alert-block-warning",
        "CAUTION": "alert-block-caution",
    }

    def __init__(
        self,
        alert_data: AlertData,
        on_url_hover: Callable[[str | None], None] | None = None,
        on_link_clicked: Callable[[str], bool | None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.add_css_class("alert-block-frame")
        css_type = self._ALERT_CSS.get(alert_data.alert_type, "alert-block-note")
        self.add_css_class(css_type)
        self.set_hexpand(True)
        self.set_halign(Gtk.Align.FILL)
        self.set_margin_top(6)
        self.set_margin_bottom(6)

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        vbox.set_hexpand(True)
        vbox.set_margin_top(6)
        vbox.set_margin_bottom(6)
        vbox.set_margin_start(10)
        vbox.set_margin_end(10)

        # Header: Icon + Title
        hbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hbar.set_hexpand(True)

        icon_name = self._ALERT_ICONS.get(alert_data.alert_type, INFORMATION)
        icon = create_symbolic_icon(icon_name)
        icon.set_pixel_size(16)
        hbar.append(icon)

        title_lbl = Gtk.Label()
        title_lbl.add_css_class("alert-title")
        title_lbl.set_text(alert_data.title)
        title_lbl.set_xalign(0.0)
        hbar.append(title_lbl)

        vbox.append(hbar)

        # Body content
        self._body_box: Gtk.Box | None = None
        self._body_widgets: list[Gtk.Widget] = []
        self._cleaned_up = False
        if alert_data.content.strip():
            body_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            body_box.set_hexpand(True)
            body_box.set_margin_top(2)
            body_box.set_margin_bottom(2)
            spans = RichTextParser().parse(alert_data.content, markdown=alert_data.markdown)
            # A text view's child anchors only reserve each block's natural width.
            self._body_widgets = _append_document_blocks(
                body_box, spans, on_url_hover, on_link_clicked
            )
            vbox.append(body_box)
            self._body_box = body_box

        self.set_child(vbox)

    def cleanup(self) -> None:
        """Clean up the alert's nested blocks."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        if self._body_box is not None:
            _clear_document_blocks(self._body_box)
            self._body_box = None
        self._body_widgets.clear()


def _dispatch_link_activation(
    on_link_clicked: Callable[[str], bool | None] | None, url: str
) -> None:
    """Invoke custom link callback or open external URL via desktop helper."""
    handled = False
    if on_link_clicked:
        try:
            handled = bool(on_link_clicked(url))
        except Exception as e:
            logger.debug("Custom on_link_clicked failed for '%s': %s", url, e)
    if not handled:
        try:
            open_url(url)
        except Exception as e:
            logger.debug("Failed opening rich text link '%s': %s", url, e)


class RichTextView(Gtk.TextView):
    """A GTK 4 rich text view supporting BBCode, HTML, and Markdown."""

    def __init__(
        self,
        on_link_clicked: Callable[[str], bool | None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.set_editable(False)
        self.set_cursor_visible(False)
        self.set_focusable(False)
        self.set_left_margin(0)
        self.set_right_margin(0)
        self.set_top_margin(0)
        self.set_bottom_margin(0)
        self.remove_css_class("view")
        self.add_css_class("rich-text-view")

        self.on_link_clicked = on_link_clicked
        self.parser = RichTextParser()
        self._link_tag_counter = 0
        self._link_ranges: list[tuple[Gtk.TextMark, Gtk.TextMark, str]] = []
        self._focused_link_index: int = -1
        self._load_generation: int = 0
        self._pointer_cursor: Gdk.Cursor | None = Gdk.Cursor.new_from_name("pointer")
        self._embedded_children: list[Gtk.Widget] = []
        self._click_gesture: Gtk.GestureClick | None = None
        self._click_released_handler_id: int = 0
        self._pointer_gesture: Gtk.GestureClick | None = None
        self._pointer_pressed_handler_id: int = 0
        self._pointer_stopped_handler_id: int = 0
        self._pointer_focus_pending: bool = False
        self._motion_controller: Gtk.EventControllerMotion | None = None
        self._motion_handler_id: int = 0
        self._leave_handler_id: int = 0
        self._key_controller: Gtk.EventControllerKey | None = None
        self._key_pressed_handler_id: int = 0
        self._focus_controller: Gtk.EventControllerFocus | None = None
        self._focus_enter_handler_id: int = 0
        self._focus_leave_handler_id: int = 0
        self._style_handler_ids: list[tuple[Adw.StyleManager, int]] = []
        self._cleaned_up: bool = False
        self.on_url_hover: Callable[[str | None], None] | None = None
        self._layout_width: int = 0
        self._resize_idle_id: int = 0

        self._init_tags()
        self._init_controllers()
        _connect_theme_listener(self, self._style_handler_ids)

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        Gtk.TextView.do_size_allocate(self, width, height, baseline)
        # TextView can measure wrapped text before its first usable width is
        # allocated. Re-measure afterward so stacked document blocks do not
        # retain that height or leave the scroller with an invalid allocation.
        if not self._cleaned_up and width != self._layout_width:
            self._layout_width = width
            if not self._resize_idle_id:
                view_ref = weakref.ref(self)
                completed = [False]

                def resize_after_allocation() -> bool:
                    completed[0] = True
                    view = view_ref()
                    if view is not None:
                        view._resize_idle_id = 0
                        if not view._cleaned_up:
                            view.queue_resize()
                    return GLib.SOURCE_REMOVE

                source_id = GLib.idle_add(resize_after_allocation)
                if not completed[0]:
                    self._resize_idle_id = source_id

    def _apply_theme_colors(self, *_args: Any) -> None:
        if self._cleaned_up:
            return
        buf = self.get_buffer()
        if buf is None:
            return
        table = buf.get_tag_table()
        palette = _get_rich_text_palette()

        for tag_name in ("h6", "muted", "spoiler", "task_unchecked"):
            tag = table.lookup(tag_name)
            if tag is not None:
                tag.set_property("foreground", palette["muted_fg"])

        code_block = table.lookup("code_block")
        if code_block is not None:
            code_block.set_property("background", palette["code_block_bg"])
            code_block.set_property("foreground", palette["code_block_fg"])

        code_inline = table.lookup("code_inline")
        if code_inline is not None:
            code_inline.set_property("background", palette["code_inline_bg"])
            code_inline.set_property("foreground", palette["code_inline_fg"])

        highlight = table.lookup("highlight")
        if highlight is not None:
            highlight.set_property("background", palette["highlight_bg"])
            highlight.set_property("foreground", palette["highlight_fg"])

        task_checked = table.lookup("task_checked")
        if task_checked is not None:
            task_checked.set_property("foreground", palette["task_checked_fg"])

        link_focus = table.lookup("_link_focus")
        if link_focus is not None:
            link_focus.set_property("background", palette["link_focus_bg"])

        for index in range(1, self._link_tag_counter + 1):
            ltag = table.lookup(f"_link_tag_{index}")
            if ltag is not None:
                ltag.set_property("foreground", palette["link_fg"])

    def _init_tags(self) -> None:
        """Initializes standard presentation tags in the text buffer."""
        buf = self.get_buffer()
        palette = _get_rich_text_palette()
        buf.create_tag(
            "h1",
            weight=Pango.Weight.BOLD,
            scale=1.45,
            pixels_above_lines=12,
            pixels_below_lines=4,
        )
        buf.create_tag(
            "h2",
            weight=Pango.Weight.BOLD,
            scale=1.25,
            pixels_above_lines=8,
            pixels_below_lines=3,
        )
        buf.create_tag(
            "h3",
            weight=Pango.Weight.BOLD,
            scale=1.12,
            pixels_above_lines=6,
            pixels_below_lines=2,
        )
        buf.create_tag(
            "h4",
            weight=Pango.Weight.BOLD,
            scale=1.05,
            pixels_above_lines=4,
            pixels_below_lines=2,
        )
        buf.create_tag(
            "h5",
            weight=Pango.Weight.BOLD,
            scale=1.0,
            pixels_above_lines=3,
            pixels_below_lines=1,
        )
        buf.create_tag(
            "h6",
            weight=Pango.Weight.BOLD,
            scale=0.92,
            foreground=palette["muted_fg"],
            pixels_above_lines=2,
            pixels_below_lines=1,
        )
        buf.create_tag("bold", weight=Pango.Weight.BOLD)
        buf.create_tag("italic", style=Pango.Style.ITALIC)
        buf.create_tag("underline", underline=Pango.Underline.SINGLE)
        buf.create_tag("strike", strikethrough=True)
        buf.create_tag(
            "quote",
            style=Pango.Style.ITALIC,
            left_margin=36,
            indent=-16,
            right_margin=12,
            pixels_above_lines=2,
            pixels_below_lines=2,
        )
        buf.create_tag("muted", foreground=palette["muted_fg"])
        buf.create_tag("center", justification=Gtk.Justification.CENTER)
        buf.create_tag("right", justification=Gtk.Justification.RIGHT)
        buf.create_tag("justify", justification=Gtk.Justification.FILL)
        buf.create_tag(
            "code_block",
            family="monospace",
            background=palette["code_block_bg"],
            foreground=palette["code_block_fg"],
            left_margin=16,
            right_margin=16,
            pixels_above_lines=6,
            pixels_below_lines=6,
            wrap_mode=Gtk.WrapMode.NONE,
        )
        buf.create_tag(
            "code_inline",
            family="monospace",
            background=palette["code_inline_bg"],
            foreground=palette["code_inline_fg"],
            scale=0.92,
        )
        # Unordered list tags (•)
        buf.create_tag("bullet", left_margin=26, indent=-10)
        for lvl in range(1, 5):
            buf.create_tag(f"bullet_{lvl}", left_margin=26 + lvl * 16, indent=-10)

        # Ordered list tags (1., 2., etc.)
        buf.create_tag("bullet_num", left_margin=30, indent=-14)
        for lvl in range(1, 5):
            buf.create_tag(f"bullet_num_{lvl}", left_margin=30 + lvl * 16, indent=-14)

        # Task list tags (☐, ☑)
        buf.create_tag("bullet_task", left_margin=29, indent=-13)
        for lvl in range(1, 5):
            buf.create_tag(f"bullet_task_{lvl}", left_margin=29 + lvl * 16, indent=-13)
        buf.create_tag("spoiler", foreground=palette["muted_fg"], style=Pango.Style.ITALIC)
        buf.create_tag("sub", rise=-5000, scale=0.8)
        buf.create_tag("sup", rise=5000, scale=0.8)
        buf.create_tag(
            "highlight", background=palette["highlight_bg"], foreground=palette["highlight_fg"]
        )
        buf.create_tag("task_checked", foreground=palette["task_checked_fg"])
        buf.create_tag("task_unchecked", foreground=palette["muted_fg"])
        buf.create_tag("_link_focus", background=palette["link_focus_bg"])

    def _init_controllers(self) -> None:
        """Initializes click gesture, motion, focus, and keyboard controllers."""
        click_gesture = Gtk.GestureClick.new()
        click_gesture.set_button(1)
        self._click_released_handler_id = _connect_weak(
            click_gesture, "released", self._on_click_released
        )
        self.add_controller(click_gesture)
        self._click_gesture = click_gesture

        pointer_gesture = Gtk.GestureClick.new()
        pointer_gesture.set_button(0)
        pointer_gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self._pointer_pressed_handler_id = _connect_weak(
            pointer_gesture, "pressed", self._on_pointer_pressed
        )
        self._pointer_stopped_handler_id = _connect_weak(
            pointer_gesture, "stopped", self._on_pointer_stopped
        )
        self.add_controller(pointer_gesture)
        self._pointer_gesture = pointer_gesture

        motion_controller = Gtk.EventControllerMotion.new()
        self._motion_handler_id = _connect_weak(motion_controller, "motion", self._on_motion)
        self._leave_handler_id = _connect_weak(motion_controller, "leave", self._on_leave)
        self.add_controller(motion_controller)
        self._motion_controller = motion_controller

        key_controller = Gtk.EventControllerKey.new()
        self._key_pressed_handler_id = _connect_weak(
            key_controller, "key-pressed", self._on_key_pressed
        )
        self.add_controller(key_controller)
        self._key_controller = key_controller

        focus_controller = Gtk.EventControllerFocus.new()
        self._focus_enter_handler_id = _connect_weak(
            focus_controller, "enter", self._on_focus_enter
        )
        self._focus_leave_handler_id = _connect_weak(
            focus_controller, "leave", self._on_focus_leave
        )
        self.add_controller(focus_controller)
        self._focus_controller = focus_controller

    def cleanup(self) -> None:
        """Disconnect event controllers and release embedded child and callback references."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        if self._resize_idle_id:
            GLib.source_remove(self._resize_idle_id)
            self._resize_idle_id = 0
        self._load_generation += 1
        for sm, hid in self._style_handler_ids:
            if hid and sm.handler_is_connected(hid):
                sm.disconnect(hid)
        self._style_handler_ids.clear()
        if self._click_gesture is not None:
            if self._click_released_handler_id and self._click_gesture.handler_is_connected(
                self._click_released_handler_id
            ):
                self._click_gesture.disconnect(self._click_released_handler_id)
            self.remove_controller(self._click_gesture)
            self._click_gesture = None
            self._click_released_handler_id = 0
        if self._pointer_gesture is not None:
            if self._pointer_pressed_handler_id and self._pointer_gesture.handler_is_connected(
                self._pointer_pressed_handler_id
            ):
                self._pointer_gesture.disconnect(self._pointer_pressed_handler_id)
            if self._pointer_stopped_handler_id and self._pointer_gesture.handler_is_connected(
                self._pointer_stopped_handler_id
            ):
                self._pointer_gesture.disconnect(self._pointer_stopped_handler_id)
            self.remove_controller(self._pointer_gesture)
            self._pointer_gesture = None
            self._pointer_pressed_handler_id = 0
            self._pointer_stopped_handler_id = 0
        self._pointer_focus_pending = False
        if self._motion_controller is not None:
            if self._motion_handler_id and self._motion_controller.handler_is_connected(
                self._motion_handler_id
            ):
                self._motion_controller.disconnect(self._motion_handler_id)
            if self._leave_handler_id and self._motion_controller.handler_is_connected(
                self._leave_handler_id
            ):
                self._motion_controller.disconnect(self._leave_handler_id)
            self.remove_controller(self._motion_controller)
            self._motion_controller = None
            self._motion_handler_id = 0
            self._leave_handler_id = 0
        if self._key_controller is not None:
            if self._key_pressed_handler_id and self._key_controller.handler_is_connected(
                self._key_pressed_handler_id
            ):
                self._key_controller.disconnect(self._key_pressed_handler_id)
            self.remove_controller(self._key_controller)
            self._key_controller = None
            self._key_pressed_handler_id = 0
        if self._focus_controller is not None:
            if self._focus_enter_handler_id and self._focus_controller.handler_is_connected(
                self._focus_enter_handler_id
            ):
                self._focus_controller.disconnect(self._focus_enter_handler_id)
            if self._focus_leave_handler_id and self._focus_controller.handler_is_connected(
                self._focus_leave_handler_id
            ):
                self._focus_controller.disconnect(self._focus_leave_handler_id)
            self.remove_controller(self._focus_controller)
            self._focus_controller = None
            self._focus_enter_handler_id = 0
            self._focus_leave_handler_id = 0
        self._clear_dynamic_content()
        buf = self.get_buffer()
        if buf is not None:
            buf.set_text("")
        self.on_link_clicked = None
        self.on_url_hover = None
        self._pointer_cursor = None

    def _clear_link_focus(self) -> None:
        buf = self.get_buffer()
        if buf is not None:
            focus_tag = buf.get_tag_table().lookup("_link_focus")
            if focus_tag is not None:
                buf.remove_tag(focus_tag, buf.get_start_iter(), buf.get_end_iter())
        self._focused_link_index = -1

    def _focus_link(self, index: int) -> None:
        if not (0 <= index < len(self._link_ranges)):
            return
        buf = self.get_buffer()
        if buf is None:
            return
        self._clear_link_focus()
        start_mark, end_mark, url = self._link_ranges[index]
        start_it = buf.get_iter_at_mark(start_mark)
        end_it = buf.get_iter_at_mark(end_mark)
        focus_tag = buf.get_tag_table().lookup("_link_focus")
        if focus_tag is not None:
            buf.apply_tag(focus_tag, start_it, end_it)
        buf.place_cursor(start_it)
        self._focused_link_index = index
        if self.on_url_hover:
            self.on_url_hover(url)

    def _on_pointer_pressed(
        self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float
    ) -> None:
        """Distinguish pointer clicks from keyboard focus traversal and clear stale link focus."""
        self._pointer_focus_pending = True
        if self._focused_link_index >= 0:
            self._clear_link_focus()
            if self.on_url_hover:
                self.on_url_hover(None)

    def _on_pointer_stopped(self, _gesture: Gtk.GestureClick) -> None:
        self._pointer_focus_pending = False

    def _on_focus_enter(self, _ctrl: Gtk.EventControllerFocus) -> None:
        if self._cleaned_up or not self._link_ranges or self._pointer_focus_pending:
            return
        if self._focused_link_index < 0:
            self._focus_link(0)

    def _on_focus_leave(self, _ctrl: Gtk.EventControllerFocus) -> None:
        if self._cleaned_up:
            return
        self._clear_link_focus()
        if self.on_url_hover:
            self.on_url_hover(None)

    def _get_url_at_cursor(self) -> str | None:
        buf = self.get_buffer()
        if buf is not None:
            ins = buf.get_insert()
            if ins is not None:
                it = buf.get_iter_at_mark(ins)
                for tag in it.get_tags():
                    url = getattr(tag, "_url", None)
                    if url:
                        return url
        if 0 <= self._focused_link_index < len(self._link_ranges):
            return self._link_ranges[self._focused_link_index][2]
        return None

    def _on_key_pressed(
        self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, state: Gdk.ModifierType
    ) -> bool:
        if self._cleaned_up:
            return False
        mods = state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK)
        if mods:
            return False
        is_shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval == Gdk.KEY_Tab and not is_shift:
            if self._link_ranges and self._focused_link_index + 1 < len(self._link_ranges):
                self._focus_link(self._focused_link_index + 1)
                return True
            return False
        if keyval == Gdk.KEY_ISO_Left_Tab or (keyval == Gdk.KEY_Tab and is_shift):
            if self._link_ranges and self._focused_link_index > 0:
                self._focus_link(self._focused_link_index - 1)
                return True
            return False
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space):
            url = self._get_url_at_cursor()
            if url:
                _dispatch_link_activation(self.on_link_clicked, url)
                return True
        return False

    def _get_url_at_coords(self, x: float, y: float) -> str | None:
        """Resolves target URL from text tag under widget coordinates."""
        bx, by = self.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        success, text_iter = self.get_iter_at_location(bx, by)
        if not success:
            return None
        for tag in text_iter.get_tags():
            url = getattr(tag, "_url", None)
            if url:
                return url
        return None

    def _on_click_released(
        self, _gesture: Gtk.GestureClick, _n_press: int, x: float, y: float
    ) -> None:
        """Launches link in desktop browser or dispatches to on_link_clicked."""
        url = self._get_url_at_coords(x, y)
        if url:
            _dispatch_link_activation(self.on_link_clicked, url)

    def _on_leave(self, _controller: Gtk.EventControllerMotion) -> None:
        """Clears status bar hover URL when pointer leaves viewer."""
        self.set_cursor(None)
        if self.on_url_hover:
            self.on_url_hover(None)

    def _on_motion(self, controller: Gtk.EventControllerMotion, x: float, y: float) -> None:
        """Switches cursor to pointer on link hover and notifies hover listener."""
        # Embedded blocks report their own links before motion bubbles to this view.
        if controller is not None and not controller.is_pointer():
            return
        url = self._get_url_at_coords(x, y)
        if url:
            self.set_cursor(self._pointer_cursor)
        else:
            self.set_cursor(None)
        if self.on_url_hover:
            self.on_url_hover(url)

    def render_spans(self, spans: list[FormattedSpan]) -> None:
        """Renders pre-parsed formatted spans into the buffer."""
        self._load_generation += 1
        buf = self.get_buffer()
        palette = _get_rich_text_palette()
        self._clear_dynamic_content()
        buf.set_text("")
        for span in spans:
            if "image_block" in span.tags and span.image_path:
                img_widget = ImageBlockWidget(
                    image_path=span.image_path,
                    alt_text=span.text,
                    url=span.url,
                    on_link_clicked=self.on_link_clicked,
                )
                anchor = buf.create_child_anchor(buf.get_end_iter())
                self.add_child_at_anchor(img_widget, anchor)
                self._embedded_children.append(img_widget)
                buf.insert(buf.get_end_iter(), "\n")
                continue

            if "horizontal_rule" in span.tags:
                sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
                sep.set_hexpand(True)
                sep.set_margin_top(8)
                sep.set_margin_bottom(8)
                anchor = buf.create_child_anchor(buf.get_end_iter())
                self.add_child_at_anchor(sep, anchor)
                self._embedded_children.append(sep)
                buf.insert(buf.get_end_iter(), "\n")
                continue

            if not span.text:
                continue

            tag_objs: list[Gtk.TextTag] = []
            for tag_name in span.tags:
                tag = buf.get_tag_table().lookup(tag_name)
                if tag:
                    tag_objs.append(tag)

            if span.url:
                self._link_tag_counter += 1
                link_tag_name = f"_link_tag_{self._link_tag_counter}"
                link_tag = buf.create_tag(
                    link_tag_name,
                    foreground=palette["link_fg"],
                    underline=Pango.Underline.SINGLE,
                )
                link_tag._url = span.url
                tag_objs.append(link_tag)

            start_mark = buf.create_mark(None, buf.get_end_iter(), True) if span.url else None
            end_iter = buf.get_end_iter()
            if tag_objs:
                buf.insert_with_tags(end_iter, span.text, *tag_objs)
            else:
                buf.insert(end_iter, span.text)
            if span.url and start_mark is not None:
                end_mark = buf.create_mark(None, buf.get_end_iter(), True)
                self._link_ranges.append((start_mark, end_mark, span.url))

        while True:
            end_iter = buf.get_end_iter()
            prev_iter = end_iter.copy()
            if prev_iter.backward_char() and prev_iter.get_char() in ("\n", "\r"):
                buf.delete(prev_iter, end_iter)
            else:
                break
        self.set_focusable(bool(self._link_ranges))

    def set_rich_text(self, raw_text: str, *, markdown: bool = False) -> None:
        """Parses and renders formatted rich text into the buffer."""
        self._load_generation += 1
        buf = self.get_buffer()
        self._clear_dynamic_content()

        buf.set_text("")

        spans = self.parser.parse(raw_text or "", markdown=markdown)
        self._render_document_spans(spans)

    def _clear_dynamic_content(self) -> None:
        buf = self.get_buffer()
        self._clear_link_focus()
        for start_mark, end_mark, _url in self._link_ranges:
            if not start_mark.get_deleted():
                buf.delete_mark(start_mark)
            if not end_mark.get_deleted():
                buf.delete_mark(end_mark)
        self._link_ranges.clear()
        for child in self._embedded_children:
            cleanup_fn = getattr(child, "cleanup", None)
            if callable(cleanup_fn):
                cleanup_fn()
            self.remove(child)
        self._embedded_children.clear()
        table = buf.get_tag_table()
        for index in range(1, self._link_tag_counter + 1):
            tag = table.lookup(f"_link_tag_{index}")
            if tag is not None:
                table.remove(tag)
        self._link_tag_counter = 0

    def _render_document_spans(self, spans: list[FormattedSpan]) -> None:
        buf = self.get_buffer()
        palette = _get_rich_text_palette()
        for span in spans:
            if "image_block" in span.tags and span.image_path:
                img_widget = ImageBlockWidget(
                    image_path=span.image_path,
                    alt_text=span.text,
                    url=span.url,
                    on_link_clicked=self.on_link_clicked,
                )
                anchor = buf.create_child_anchor(buf.get_end_iter())
                self.add_child_at_anchor(img_widget, anchor)
                self._embedded_children.append(img_widget)
                buf.insert(buf.get_end_iter(), "\n")
                continue

            if "code_block" in span.tags:
                code_widget = CodeBlockWidget(span.text)
                anchor = buf.create_child_anchor(buf.get_end_iter())
                self.add_child_at_anchor(code_widget, anchor)
                self._embedded_children.append(code_widget)
                buf.insert(buf.get_end_iter(), "\n")
                continue

            if "spoiler_block" in span.tags:
                spoiler_widget = SpoilerBlockWidget(
                    title=span.title or translate("ui.common.rich_text.spoiler_default"),
                    content=span.text,
                    on_url_hover=self.on_url_hover,
                    on_link_clicked=self.on_link_clicked,
                )
                anchor = buf.create_child_anchor(buf.get_end_iter())
                self.add_child_at_anchor(spoiler_widget, anchor)
                self._embedded_children.append(spoiler_widget)
                buf.insert(buf.get_end_iter(), "\n")
                continue

            if "table_block" in span.tags:
                t_data = span.table_data or TableData(headers=[], rows=[])
                table_widget = TableBlockWidget(
                    t_data,
                    on_url_hover=self.on_url_hover,
                    on_link_clicked=self.on_link_clicked,
                )
                anchor = buf.create_child_anchor(buf.get_end_iter())
                self.add_child_at_anchor(table_widget, anchor)
                self._embedded_children.append(table_widget)
                buf.insert(buf.get_end_iter(), "\n")
                continue

            if "alert_block" in span.tags:
                a_data = span.alert_data or AlertData(
                    alert_type="NOTE",
                    title=span.title or translate("ui.common.rich_text.note_default"),
                    content=span.text,
                )
                alert_widget = AlertBlockWidget(
                    a_data,
                    on_url_hover=self.on_url_hover,
                    on_link_clicked=self.on_link_clicked,
                )
                anchor = buf.create_child_anchor(buf.get_end_iter())
                self.add_child_at_anchor(alert_widget, anchor)
                self._embedded_children.append(alert_widget)
                buf.insert(buf.get_end_iter(), "\n")
                continue

            if "horizontal_rule" in span.tags:
                sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
                sep.set_hexpand(True)
                sep.set_margin_top(8)
                sep.set_margin_bottom(8)
                anchor = buf.create_child_anchor(buf.get_end_iter())
                self.add_child_at_anchor(sep, anchor)
                self._embedded_children.append(sep)
                buf.insert(buf.get_end_iter(), "\n")
                continue

            if not span.text:
                continue

            tag_objs: list[Gtk.TextTag] = []
            for tag_name in span.tags:
                tag = buf.get_tag_table().lookup(tag_name)
                if tag:
                    tag_objs.append(tag)

            if span.url:
                self._link_tag_counter += 1
                link_tag_name = f"_link_tag_{self._link_tag_counter}"
                link_tag = buf.create_tag(
                    link_tag_name,
                    foreground=palette["link_fg"],
                    underline=Pango.Underline.SINGLE,
                )
                link_tag._url = span.url
                tag_objs.append(link_tag)

            start_mark = buf.create_mark(None, buf.get_end_iter(), True) if span.url else None
            end_iter = buf.get_end_iter()
            if tag_objs:
                buf.insert_with_tags(end_iter, span.text, *tag_objs)
            else:
                buf.insert(end_iter, span.text)
            if span.url and start_mark is not None:
                end_mark = buf.create_mark(None, buf.get_end_iter(), True)
                self._link_ranges.append((start_mark, end_mark, span.url))

        while True:
            end_iter = buf.get_end_iter()
            prev_iter = end_iter.copy()
            if prev_iter.backward_char() and prev_iter.get_char() in ("\n", "\r"):
                buf.delete(prev_iter, end_iter)
            else:
                break
        self.set_focusable(bool(self._link_ranges))

    def load_markdown_file_async(
        self, path: Path | str, on_loaded: Callable[[], None] | None = None
    ) -> None:
        """Read and parse a local markdown file off the main thread before rendering."""
        self._load_generation += 1
        gen = self._load_generation
        target_path = Path(path)
        parser = self.parser

        def _task() -> tuple[str, list[FormattedSpan] | None]:
            p = target_path.resolve()
            if not p.exists() or not p.is_file():
                logger.warning("Markdown file does not exist: %s", p)
                return f"Document not found: {p.name}", None
            content = p.read_text(encoding="utf-8", errors="replace")
            return content, parser.parse(content, markdown=True)

        def _on_success(res: tuple[str, list[FormattedSpan] | None]) -> None:
            if self._cleaned_up or self._load_generation != gen:
                return
            content, spans = res
            if spans is None:
                self.set_rich_text(content)
            else:
                buf = self.get_buffer()
                self._clear_dynamic_content()
                buf.set_text("")
                self._render_document_spans(spans)
            if on_loaded:
                on_loaded()

        def _on_error(err: Exception) -> None:
            logger.error("Failed reading markdown file %s: %s", target_path, err)
            if self._cleaned_up or self._load_generation != gen:
                return
            self.set_rich_text(f"Error loading document: {err}")
            if on_loaded:
                on_loaded()

        run_in_background(_task, _on_success, _on_error)


def _append_document_blocks(
    box: Gtk.Box,
    spans: list[FormattedSpan],
    on_url_hover: Callable[[str | None], None] | None,
    on_link_clicked: Callable[[str], bool | None] | None,
    anchors: dict[str, Gtk.Widget] | None = None,
) -> list[Gtk.Widget]:
    # Keep Python wrappers alive for the widgets' weakly bound signal handlers.
    widgets: list[Gtk.Widget] = []
    current_text_spans: list[FormattedSpan] = []

    pending: list[str] = []

    def append_block(widget: Gtk.Widget) -> None:
        if anchors is not None:
            for name in pending:
                anchors[name] = widget
            pending.clear()
        widgets.append(widget)
        box.append(widget)

    def flush_text() -> None:
        while current_text_spans and not current_text_spans[0].text.strip():
            current_text_spans.pop(0)
        while current_text_spans and not current_text_spans[-1].text.strip():
            current_text_spans.pop()

        if not current_text_spans:
            return

        last = current_text_spans[-1]
        if last.text.endswith("\n"):
            current_text_spans[-1] = FormattedSpan(
                text=last.text.rstrip("\n"),
                tags=last.tags,
                url=last.url,
                title=last.title,
            )

        tv = RichTextView(on_link_clicked=on_link_clicked)
        tv.set_hexpand(True)
        tv.on_url_hover = on_url_hover
        tv.render_spans(current_text_spans)
        append_block(tv)
        current_text_spans.clear()

    for span in spans:
        if "anchor" in span.tags and span.title:
            if anchors is not None:
                flush_text()
                pending.append(span.title)
            continue
        if "image_block" in span.tags and span.image_path:
            flush_text()
            append_block(
                ImageBlockWidget(
                    image_path=span.image_path,
                    alt_text=span.text,
                    url=span.url,
                    on_link_clicked=on_link_clicked,
                )
            )
        elif "code_block" in span.tags:
            flush_text()
            append_block(CodeBlockWidget(span.text))
        elif "spoiler_block" in span.tags:
            flush_text()
            append_block(
                SpoilerBlockWidget(
                    title=span.title or translate("ui.common.rich_text.spoiler_default"),
                    content=span.text,
                    on_url_hover=on_url_hover,
                    on_link_clicked=on_link_clicked,
                )
            )
        elif "table_block" in span.tags:
            flush_text()
            t_data = span.table_data or TableData(headers=[], rows=[])
            append_block(
                TableBlockWidget(t_data, on_url_hover=on_url_hover, on_link_clicked=on_link_clicked)
            )
        elif "alert_block" in span.tags:
            flush_text()
            a_data = span.alert_data or AlertData(
                alert_type="NOTE",
                title=span.title or translate("ui.common.rich_text.note_default"),
                content=span.text,
            )
            append_block(
                AlertBlockWidget(a_data, on_url_hover=on_url_hover, on_link_clicked=on_link_clicked)
            )
        elif "horizontal_rule" in span.tags:
            flush_text()
            sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
            sep.set_hexpand(True)
            sep.set_margin_top(6)
            sep.set_margin_bottom(6)
            append_block(sep)
        else:
            current_text_spans.append(span)

    flush_text()
    return widgets


def _clear_document_blocks(box: Gtk.Box) -> None:
    child = box.get_first_child()
    while child:
        next_child = child.get_next_sibling()
        cleanup_fn = getattr(child, "cleanup", None)
        if callable(cleanup_fn):
            cleanup_fn()
        box.remove(child)
        child = next_child


class RichTextContainer(Gtk.Overlay):
    """Container managing structured rich text blocks (paragraphs, tables, alerts, spoilers)
    with an opaque bottom-left preview for hovered and focused link destinations."""

    def __init__(
        self,
        render_local_images: bool = False,
        base_dir: Path | None = None,
        on_link_clicked: Callable[[str], bool | None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.render_local_images = render_local_images
        self.base_dir = base_dir
        self.on_link_clicked = on_link_clicked
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.parser = RichTextParser(
            render_local_images=render_local_images,
            base_dir=base_dir,
        )
        self._raw_text: str = ""
        self._markdown: bool = False
        self._anchors: dict[str, Gtk.Widget] = {}
        self._anchor_tick = 0
        self._scroll_idle_id: int = 0
        self._load_generation: int = 0
        self._cleaned_up: bool = False

        self.content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.content_box.set_hexpand(True)
        self._content_widgets: list[Gtk.Widget] = []

        self._reader_view: RichTextView | None = None

        container_ref = weakref.ref(self)

        def on_url_hover(url: str | None) -> None:
            container = container_ref()
            if container is not None:
                container._handle_url_hover(url)

        self._on_url_hover = on_url_hover

        self._url_label = Gtk.Label(xalign=0.0)
        self._url_label.add_css_class("rich-text-url-preview")
        self._url_label.set_halign(Gtk.Align.START)
        self._url_label.set_valign(Gtk.Align.END)
        self._url_label.set_margin_start(8)
        self._url_label.set_margin_end(8)
        self._url_label.set_margin_bottom(8)
        # The preview must not steal hover or clicks from links beneath it.
        self._url_label.set_can_target(False)
        self._url_label.set_visible(False)
        self.add_overlay(self._url_label)
        self.set_clip_overlay(self._url_label, True)

    @property
    def reader_view(self) -> RichTextView:
        """Construct the alternate reader only when a caller opens it."""
        if self._reader_view is None:
            self._reader_view = RichTextView(on_link_clicked=self.on_link_clicked)
            self._reader_view.on_url_hover = self._on_url_hover
            self._reader_view.set_rich_text(self._raw_text, markdown=self._markdown)
        return self._reader_view

    def _handle_url_hover(self, url: str | None) -> None:
        if self._cleaned_up:
            return
        configure_label_overflow(
            self._url_label, url or "", kind=TextKind.IDENTIFIER, lines=2, max_width_chars=72
        )
        self._url_label.set_visible(bool(url))

    def load_markdown_file_async(
        self, path: Path | str, on_loaded: Callable[[], None] | None = None
    ) -> None:
        """Read and parse a local markdown file off the main thread before rendering."""
        self._load_generation += 1
        gen = self._load_generation
        target_path = Path(path)
        parser = self.parser

        def _task() -> tuple[str, list[FormattedSpan] | None]:
            p = target_path.resolve()
            if not p.exists() or not p.is_file():
                logger.warning("Markdown file does not exist: %s", p)
                return f"Document not found: {p.name}", None
            content = p.read_text(encoding="utf-8", errors="replace")
            return content, parser.parse(content, markdown=True)

        def _on_success(res: tuple[str, list[FormattedSpan] | None]) -> None:
            if self._cleaned_up or self._load_generation != gen:
                return
            content, spans = res
            if spans is None:
                self.set_rich_text(content)
            else:
                self._render_parsed_spans(content, spans, markdown=True)
            if on_loaded:
                on_loaded()

        def _on_error(err: Exception) -> None:
            logger.error("Failed reading markdown file %s: %s", target_path, err)
            if self._cleaned_up or self._load_generation != gen:
                return
            self.set_rich_text(f"Error loading document: {err}")
            if on_loaded:
                on_loaded()

        run_in_background(_task, _on_success, _on_error)

    def _cancel_anchor_scroll(self) -> None:
        if self._anchor_tick:
            self.remove_tick_callback(self._anchor_tick)
            self._anchor_tick = 0

    def scroll_to_anchor(self, name: str) -> bool:
        """Position the viewport once the target block has a layout."""
        target = self._anchors.get(name.lower())
        scroller = self.get_child()
        if target is None or not isinstance(scroller, Gtk.ScrolledWindow):
            return False
        self._cancel_anchor_scroll()
        if self._scroll_idle_id:
            GLib.source_remove(self._scroll_idle_id)
            self._scroll_idle_id = 0

        wait_for_layout = True

        def position(_widget: Gtk.Widget, _clock: Gdk.FrameClock) -> bool:
            nonlocal wait_for_layout
            if wait_for_layout or (isinstance(target, Gtk.TextView) and target.get_height() <= 0):
                wait_for_layout = False
                return GLib.SOURCE_CONTINUE
            ok, bounds = target.compute_bounds(self.content_box)
            if ok:
                scroller.get_vadjustment().set_value(bounds.origin.y)
            self._anchor_tick = 0
            return GLib.SOURCE_REMOVE

        self._anchor_tick = self.add_tick_callback(position)
        return True

    def scroll_to_top(self) -> None:
        """Scrolls the document viewport cleanly to the top."""
        self._cancel_anchor_scroll()

        def _get_scroller() -> Gtk.ScrolledWindow | None:
            c = self.get_child()
            if isinstance(c, Gtk.ScrolledWindow):
                return c
            p = self.content_box.get_parent()
            while p is not None:
                if isinstance(p, Gtk.ScrolledWindow):
                    return p
                p = p.get_parent()
            parent = self.get_parent()
            while parent is not None:
                if isinstance(parent, Gtk.ScrolledWindow):
                    return parent
                parent = parent.get_parent()
            return None

        scroller = _get_scroller()
        if scroller:
            adj = scroller.get_vadjustment()
            if adj:
                adj.set_value(adj.get_lower())

        def _deferred_scroll() -> bool:
            self._scroll_idle_id = 0
            if self._cleaned_up:
                return GLib.SOURCE_REMOVE
            s = _get_scroller()
            if s:
                adj = s.get_vadjustment()
                if adj:
                    adj.set_value(adj.get_lower())
            return GLib.SOURCE_REMOVE

        if self._scroll_idle_id:
            GLib.source_remove(self._scroll_idle_id)
            self._scroll_idle_id = 0
        completed = [False]

        def _run_deferred_scroll() -> bool:
            completed[0] = True
            return _deferred_scroll()

        sid = GLib.idle_add(_run_deferred_scroll)
        if isinstance(sid, int) and sid > 0 and not completed[0]:
            self._scroll_idle_id = sid

    def cleanup(self) -> None:
        """Cancel pending scroll callbacks and clean up owned rich text views."""
        if self._cleaned_up:
            return
        self._handle_url_hover(None)
        self._cleaned_up = True
        self._load_generation += 1
        if self._scroll_idle_id:
            sid = self._scroll_idle_id
            self._scroll_idle_id = 0
            GLib.source_remove(sid)
        self._cancel_anchor_scroll()
        self._anchors.clear()
        _clear_document_blocks(self.content_box)
        self._content_widgets.clear()
        if self._reader_view is not None:
            self._reader_view.cleanup()
            self._reader_view = None
        self.on_link_clicked = None

    def set_rich_text_async(self, text: str, on_loaded: Callable[[], None] | None = None) -> None:
        """Parse rich text off the main thread before updating the container."""
        self._load_generation += 1
        gen = self._load_generation
        raw = text or ""
        parser = self.parser

        def _task() -> list[FormattedSpan]:
            return parser.parse(raw)

        def _on_success(spans: list[FormattedSpan]) -> None:
            if self._cleaned_up or self._load_generation != gen:
                return
            self._render_parsed_spans(raw, spans)
            if on_loaded:
                on_loaded()

        def _on_error(err: Exception) -> None:
            logger.error("Failed parsing rich text: %s", err, exc_info=True)
            if self._cleaned_up or self._load_generation != gen:
                return
            self.set_rich_text(raw)
            if on_loaded:
                on_loaded()

        run_in_background(_task, _on_success, _on_error)

    def set_rich_text(self, text: str, *, markdown: bool = False) -> None:
        self._load_generation += 1
        raw = text or ""
        spans = self.parser.parse(raw, markdown=markdown)
        self._render_parsed_spans(raw, spans, markdown=markdown)

    def set_markdown_spans(self, raw: str, spans: list[FormattedSpan]) -> None:
        """Publish a document parsed by a worker."""
        self._load_generation += 1
        self._render_parsed_spans(raw, spans, markdown=True)

    def _render_parsed_spans(
        self, raw_text: str, spans: list[FormattedSpan], *, markdown: bool = False
    ) -> None:
        self._raw_text = raw_text
        self._markdown = markdown
        self._handle_url_hover(None)
        if self._reader_view is not None:
            buf = self._reader_view.get_buffer()
            self._reader_view._clear_dynamic_content()
            buf.set_text("")
            self._reader_view._render_document_spans(spans)

        # Clear existing dynamic block children from content_box
        self._cancel_anchor_scroll()
        self._anchors.clear()
        _clear_document_blocks(self.content_box)

        # Host the document unless the caller supplied its own scrolling layout.
        if self.get_child() is None and self.content_box.get_parent() is None:
            default_scroll = Gtk.ScrolledWindow()
            default_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            default_scroll.set_vexpand(True)
            default_scroll.set_hexpand(True)
            default_scroll.set_child(self.content_box)
            child_vp = default_scroll.get_child()
            if isinstance(child_vp, Gtk.Viewport):
                child_vp.set_scroll_to_focus(False)
            self.set_child(default_scroll)

        self._content_widgets = _append_document_blocks(
            self.content_box, spans, self._on_url_hover, self.on_link_clicked, self._anchors
        )
