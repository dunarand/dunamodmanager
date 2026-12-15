"""Pure GUI regression tests for hostile metadata sinks and display boundaries.

Validates that hostile titles, authors, descriptions, requirement notes, and staged
paths render across normal GTK widgets without Pango XML parse errors, without
silent C-string null byte truncation, and without plain-text double-escaping.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.gui.components.rich_text_viewer import RichTextView
from dunamodmanager.gui.mod_details.pane import ModDetailsPane
from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow
from dunamodmanager.gui.mod_details.requirements_section import RequirementCardRow
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane
from dunamodmanager.gui.views.text_cells import (
    bind_text_cell,
    setup_text_cell,
    teardown_text_cell,
    unbind_text_cell,
)
from tests.async_helpers import find_widgets


def _pump_main_loop(iterations: int = 5) -> None:
    """Pump default GLib MainContext to process queued events without arbitrary sleeps."""
    from gi.repository import GLib

    ctx = GLib.MainContext.default()
    for _ in range(iterations):
        while ctx.pending():
            ctx.iteration(False)


def test_mod_details_files_tab_displays_hostile_staged_paths() -> None:
    """Verify file names and path tooltips preserve literal punctuation and text after NUL."""
    from gi.repository import Gtk

    item = ModItem(
        mod_uid=str(uuid.uuid4()),
        title="Sample Mod",
        game_id="test_game",
        active_status=ModStatus.STAGED,
    )
    item.cached_staged_entries = ["safe/path.txt", "sub/<folder & name>/<b>broken\x00.png"]
    manager = MagicMock()
    manager.resolve_staging_recipe.return_value = None
    pane = ModDetailsPane(manager=manager, is_popup=False)

    try:
        # Exercise the cached staged files while a fresh inspection is pending.
        with patch("dunamodmanager.gui.mod_details.pane.run_in_background"):
            pane.bind_item(item)
            pane.view_stack.set_visible_child_name("files")
        assert pane.page_files.get_badge_number() == 2
        file_labels = {
            label.get_text(): label.get_tooltip_text()
            for label in find_widgets(pane.view_stack.get_visible_child(), Gtk.Label)
        }
        assert file_labels["path.txt"] == "safe/path.txt"
        assert file_labels["<b>broken\ufffd.png"] == "sub/<folder & name>/<b>broken\ufffd.png"
    finally:
        pane.cleanup()
        _pump_main_loop()


def test_mod_properties_window_switcher_title_no_double_escaping_and_toast() -> None:
    """Verify switcher_title avoids double-escaping and handles toasts safely."""
    valid_uid = str(uuid.uuid4())
    item = ModItem(
        mod_uid=valid_uid,
        title="Test & Sample <v2.0>\x00 Edition",
        author="Author & Co <dev>",
        version="2.0",
        game_id="test_game",
    )

    prop_win = ModPropertiesWindow(item=item)
    try:
        # Check window_title for absence of double escaping
        sw_title = str(prop_win.window_title.props.title or "")
        sw_sub = str(prop_win.window_title.props.subtitle or "")

        # Plain text title should contain literal & and <, never &amp; or &lt;
        assert "&amp;" not in sw_title
        assert "&lt;" not in sw_title
        assert "Test & Sample <v2.0>\ufffd Edition" in sw_title

        assert "&amp;" not in sw_sub
        assert "&lt;" not in sw_sub
        assert "Author & Co <dev>" in sw_sub

        # Test toast markup safety with hostile payload
        prop_win._show_toast("Hostile toast <script>alert(1)</script> & <b unclosed>")
        _pump_main_loop()
    finally:
        prop_win.close()
        prop_win.destroy()
        ModPropertiesWindow._instance = None
        _pump_main_loop()


def test_dependency_analyzer_pane_show_toast_markup_safety() -> None:
    """Verify DependencyAnalyzerPane._show_toast displays unescaped strings safely."""
    from gi.repository import Adw

    host_win = Adw.Window()
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    pane = DependencyAnalyzerPane(window=mock_win, manager=mock_mgr)
    host_win.set_content(pane)
    try:
        with patch.object(
            pane.toast_overlay, "add_toast", wraps=pane.toast_overlay.add_toast
        ) as mock_add:
            pane._show_toast("Analysis error: <b unclosed> & <script>")
            _pump_main_loop()
            mock_add.assert_called_once()
            toast = mock_add.call_args[0][0]
            assert toast.get_use_markup() is False
            assert toast.get_title() == "Analysis error: <b unclosed> & <script>"
    finally:
        host_win.destroy()
        _pump_main_loop()


def test_null_byte_preservation_across_widgets_while_moditem_raw() -> None:
    """Verify raw null bytes survive on ModItem while GTK widgets sanitize to \\ufffd."""
    from gi.repository import Gtk

    raw_title = "Evil\x00Mod"
    raw_author = "Author\x00Name"
    valid_uid = str(uuid.uuid4())

    item = ModItem(
        mod_uid=valid_uid,
        title=raw_title,
        author=raw_author,
        game_id="test_game",
    )

    # 1. ModItem retains raw null bytes
    assert item.title == raw_title
    assert item.author == raw_author

    # 2. text_cells
    factory = Gtk.SignalListItemFactory()
    list_item_title = Gtk.ListItem()
    list_item_title.get_item = lambda it=item: it  # type: ignore[method-assign]
    setup_text_cell(factory, list_item_title, "title")
    bind_text_cell(factory, list_item_title, "title")

    child = list_item_title.get_child()
    lbl = getattr(child, "_lbl", None)
    assert isinstance(lbl, Gtk.Label)
    # GTK Label should display sanitized text without truncation
    assert lbl.get_text() == "Evil\ufffdMod"

    unbind_text_cell(factory, list_item_title, "title")
    teardown_text_cell(factory, list_item_title, "title")

    # 3. ModDetailsPane
    mock_manager = MagicMock()
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_active_profile.return_value = None
    mock_manager.get_mod_metadata.return_value = {
        "name": raw_title,
        "author": raw_author,
        "description": "Desc with \x00 byte",
    }
    details_pane = ModDetailsPane(manager=mock_manager, is_popup=False)
    try:
        details_pane.bind_item(item, force_rebuild=True)
        assert details_pane.title_label.get_text() == "Evil\ufffdMod"
        assert "Author\ufffdName" in details_pane.subtitle_label.get_text()
    finally:
        details_pane.cleanup()

    # 4. RequirementCardRow
    card_row = RequirementCardRow(title="Req\x00Title", subtitle="Note\x00Note")
    assert card_row.get_title() == "Req\ufffdTitle"
    assert card_row.title_label.get_text() == "Req\ufffdTitle"
    assert card_row.get_subtitle() == "Note\ufffdNote"
    assert card_row.subtitle_label.get_text() == "Note\ufffdNote"

    # 5. RichTextView
    viewer = RichTextView()
    viewer.set_rich_text("First line\x00Second line")
    buf = viewer.get_buffer()
    rendered_text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
    assert "Second line" in rendered_text
    assert "\ufffd" in rendered_text
    assert "\x00" not in rendered_text
