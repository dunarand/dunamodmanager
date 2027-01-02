"""Tests for Dependency Graph view, legend indicators, and hidden tag filter toggle."""

from pathlib import Path
from unittest.mock import MagicMock

import gi
import pytest

from tests.integration.identity_helpers import local_mod_identity
from tests.test_doubles import mod_identity as _mod_identity

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")
gi.require_version("JavaScriptCore", "6.0")

from gi.repository import Adw, Gtk, JavaScriptCore, Pango, WebKit  # type: ignore # noqa: E402

from dunamodmanager.gui.dependency_graph import (  # noqa: E402
    DependencyGraphView,
    DependencyGraphWindow,
)

pytestmark = pytest.mark.gui


def test_dependency_graph_view_hide_hidden_tags():
    Adw.init()
    view = DependencyGraphView()
    view.webview = MagicMock()
    view._is_loaded = True

    view.set_hide_hidden_tags(True)
    view.webview.evaluate_javascript.assert_called_with(
        "window.setHideHiddenTags(true);", -1, None, None, None, None, None
    )

    view.set_hide_hidden_tags(False)
    view.webview.evaluate_javascript.assert_called_with(
        "window.setHideHiddenTags(false);", -1, None, None, None, None, None
    )


def test_dependency_graph_window_legend():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {
        "nodes": [],
        "edges": [],
    }

    parent = Gtk.Window()
    win = DependencyGraphWindow("Test Game", mock_mgr, parent_window=parent)
    assert win.parent_window is parent
    assert win.get_transient_for() is None

    # Verify header eye toggle button is removed (hidden filter is inside the in-canvas HUD only)
    assert not hasattr(win, "toggle_hidden_tags_btn")

    # Verify legend bar contains arrow indicators
    # Scan child labels within the main_box hierarchy
    found_symbols = []

    def _collect_labels(widget):
        if isinstance(widget, Gtk.Label):
            found_symbols.append(widget.get_text())
            found_symbols.append(widget.get_label())
        child = widget.get_first_child()
        while child is not None:
            _collect_labels(child)
            child = child.get_next_sibling()

    _collect_labels(win.get_content())

    assert any("──▶" in s for s in found_symbols)  # Solid required link indicator
    assert any("┄┄▶" in s for s in found_symbols)  # Dashed optional link indicator
    assert any("◀──" in s for s in found_symbols)  # Dependent link indicator

    assert win.legend_expander.get_expanded() is True
    win.legend_expander.set_expanded(False)
    assert not win.legend_expander.get_expanded()

    win.close()
    parent.destroy()


def test_graph_assets_physics_html_configuration():
    """Verify that graph.html includes calibrated physics constants and optimization features."""
    from pathlib import Path

    import dunamodmanager.gui.dependency_graph as dg

    assert dg.__file__ is not None
    html_path = Path(dg.__file__).parent / "graph_assets" / "graph.html"
    assert html_path.exists()
    content = html_path.read_text(encoding="utf-8")

    # Verify calibrated HUD slider defaults
    assert 'id="sliderRepulsion" min="60" max="800" value="280"' in content
    assert 'id="sliderLinkDist" min="40" max="280" value="120"' in content
    assert 'id="sliderGravity" min="0.00" max="0.50" step="0.01" value="0.15"' in content
    assert 'id="sliderLinkStrength" min="0.00"' in content
    assert 'id="sliderFriction" min="0.00"' in content
    assert 'id="sliderCollide"' in content
    assert 'id="toggleHideOptionalMissing" checked' in content
    assert (
        '<input type="checkbox" id="toggleConnectedOnly" onchange="onConnectedOnlyToggle()">'
        in content
    )

    # Verify galaxy physics simulation panel is collapsed by default
    assert 'class="hud-panel physics-panel collapsed" id="hudPanel"' in content
    assert '<span id="hudToggleIcon">▸</span>' in content

    # Verify mass and dampening model
    assert "function computeNodeMass(node)" in content
    assert ".velocityDecay(0.55)" in content
    assert ".distanceMax(650)" in content
    assert ".distanceMin(20)" in content
    assert "getLinkDistance(" in content
    assert "getLinkStrength()" in content

    # Verify rendering optimization and text metric caching
    assert "isHighMotion = simulation && simulation.alpha() > 0.08;" in content
    assert "node._cachedLabelText" in content
    assert "node._cachedTextW" in content
    assert "if (!topologyChanged)" in content

    # Verify isolated view function binding and variable declarations
    assert "window.setIsolatedView = setIsolatedView;" in content
    assert "let focusModUid = null;" in content


def test_dependency_graph_view_controls():
    """Verify view controls evaluate appropriate javascript commands."""
    Adw.init()
    view = DependencyGraphView()
    view.webview = MagicMock()
    view._is_loaded = True

    view.zoom_in()
    view.webview.evaluate_javascript.assert_called_with(
        "window.zoomIn();", -1, None, None, None, None, None
    )

    view.zoom_out()
    view.webview.evaluate_javascript.assert_called_with(
        "window.zoomOut();", -1, None, None, None, None, None
    )

    view.reset_view()
    view.webview.evaluate_javascript.assert_called_with(
        "window.resetView();", -1, None, None, None, None, None
    )


def test_dependency_graph_loading_overlay():
    """Verify DependencyGraphWindow has a loading spinner overlay during data fetch."""
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {
        "nodes": [{"id": "1", "name": "Mod 1"}],
        "edges": [],
    }

    win = DependencyGraphWindow("Test Game", mock_mgr)
    assert hasattr(win, "graph_overlay")
    assert hasattr(win, "loading_box")
    assert hasattr(win, "loading_spinner")

    # While refresh is requested, spinner is started
    win.graph_view.set_graph_data = MagicMock()
    win._refresh_graph()
    # Spinner should have been activated
    assert win.loading_box.get_visible() is True

    # Simulate completion
    win.loading_spinner.stop()
    win.loading_box.set_visible(False)
    assert win.loading_box.get_visible() is False
    win.close()


def test_dependency_graph_view_set_isolated_view():
    Adw.init()
    view = DependencyGraphView()
    view.webview = MagicMock()
    view._is_loaded = True

    view.set_isolated_view(True, "123")
    assert view.is_isolated_view is True
    view.webview.evaluate_javascript.assert_called_with(
        'window.setIsolatedView(true, "123");', -1, None, None, None, None, None
    )

    view.set_isolated_view(False)
    assert view.is_isolated_view is False
    view.webview.evaluate_javascript.assert_called_with(
        "window.setIsolatedView(false, null);", -1, None, None, None, None, None
    )


def test_dependency_graph_view_isolated_view_script_message():
    Adw.init()
    view = DependencyGraphView()
    callback_mock = MagicMock()
    view.on_isolated_view_changed = callback_mock

    js_val = MagicMock()
    js_val.to_string.return_value = (
        '{"action": "isolatedViewChanged", "enabled": true, "modUid": "42", "modName": "CyberMod"}'
    )

    view._on_script_message(None, js_val)
    assert view.is_isolated_view is True
    callback_mock.assert_called_once_with(True, "42", "CyberMod")


def test_dependency_graph_window_isolated_view_controls():
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {
        "nodes": [{"id": "1", "name": "Mod 1"}],
        "edges": [],
    }

    win = DependencyGraphWindow("test_game", mock_mgr, focus_mod_uid="1")
    assert not hasattr(win, "isolate_btn")

    # Metrics update with isIsolated shows prefix
    win._on_metrics_updated({"nodes": 2, "edges": 1, "isIsolated": True})
    assert "[Isolated View]" in win.metrics_label.get_text()

    # JS notification triggers toast
    win.show_toast = MagicMock()
    win._on_graph_isolated_view_changed(True, "1", "Mod 1")
    assert win.show_toast.called

    win.close()


def test_dependency_graph_actions_toggle_isolated_view():
    Adw.init()
    mock_win = MagicMock()
    mock_win._closed = False
    mock_win.graph_view.is_isolated_view = False
    from dunamodmanager.gui.dependency_graph.actions import GraphActionsHandler

    handler = GraphActionsHandler(mock_win)
    handler.toggle_isolated_view("99", "SomeMod")
    mock_win.graph_view.set_isolated_view.assert_called_once_with(True, "99")


def test_graph_builder_source_type_and_upstream_url(tmp_path: Path, request):
    """Verify nodes include source_type and upstream_url fields."""
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.models import ModSourceType, ModStatus, ProviderModReference
    from dunamodmanager.core.services.dependency.graph_builder import GraphBuilder

    db = DatabaseManager(tmp_path / "test_graph.sqlite")
    request.addfinalizer(db.close)
    nexus_uid = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "12345")
    ).mod_uid
    github_uid = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.GITHUB, "author/proj")
    ).mod_uid
    local_uid = local_mod_identity(db, "test_game").mod_uid

    gb = GraphBuilder(
        db=db,
        get_local_mods_fn=lambda _g: [
            {
                "id": nexus_uid,
                "title": "Nexus Mod",
                "active_status": ModStatus.ENABLED,
            },
            {
                "id": github_uid,
                "title": "GitHub Mod",
                "active_status": ModStatus.DISABLED,
                "custom_url": "https://github.com/author/proj",
            },
            {
                "id": local_uid,
                "title": "Local Mod",
                "active_status": ModStatus.DOWNLOADED,
            },
        ],
    )

    nodes = gb._build_graph_nodes(
        relevant_mod_uids={nexus_uid, github_uid, local_uid},
        local_map={
            nexus_uid: {"id": nexus_uid, "title": "Nexus Mod"},
            github_uid: {
                "id": github_uid,
                "title": "GitHub Mod",
                "custom_url": "https://github.com/author/proj",
            },
            local_uid: {"id": local_uid, "title": "Local Mod"},
        },
        local_mods_by_id={
            nexus_uid: [{"active_status": ModStatus.ENABLED}],
            github_uid: [{"active_status": ModStatus.DISABLED}],
            local_uid: [{"active_status": ModStatus.DOWNLOADED}],
        },
        effective_reqs=[],
        edges=[],
        incoming_opt_flags={},
        incoming_ign_flags={},
        focus_mod_uid=None,
        game_domain="test_game",
        installed_tiers={},
        framework_overrides={},
        all_mod_tags={},
    )

    node_map = {str(n["id"]): n for n in nodes}
    assert node_map[nexus_uid]["source_type"] == "nexus"
    assert "https://www.nexusmods.com/test_game/mods/12345" in node_map[nexus_uid]["upstream_url"]
    assert node_map[nexus_uid]["is_enabled"] is True

    assert node_map[github_uid]["source_type"] == "github"
    assert node_map[github_uid]["upstream_url"] == "https://github.com/author/proj"
    assert node_map[github_uid]["is_disabled"] is True

    assert node_map[local_uid]["source_type"] == "offsite"
    assert node_map[local_uid]["upstream_url"] == ""
    assert node_map[local_uid]["is_enabled"] is False
    assert node_map[local_uid]["is_disabled"] is False


def test_graph_assets_physics_presets_and_html():
    """Verify graph.html includes mode presets, kinetic orbit forces, and reactive menu."""
    from pathlib import Path

    import dunamodmanager.gui.dependency_graph as dg

    assert dg.__file__ is not None
    html_path = Path(dg.__file__).parent / "graph_assets" / "graph.html"
    content = html_path.read_text(encoding="utf-8")

    assert 'id="physicsPreset"' in content
    assert 'value="galaxy"' in content
    assert 'value="orbit"' in content
    assert 'value="radial"' in content
    assert 'value="zerog"' in content
    assert 'value="hive"' in content
    assert "function forceOrbit()" in content
    assert "function forceDrift()" in content
    assert 'id="menuUpstreamItem"' in content
    assert "Open on GitHub" in content
    assert "setLineDash" in content


def test_dependency_graph_view_open_upstream_script_message():
    """Verify openUpstream script message uses upstream_url."""
    from unittest.mock import patch

    Adw.init()
    view = DependencyGraphView()
    view.game_domain = "test_game"

    js_val = MagicMock()
    js_val.to_string.return_value = (
        '{"action": "openUpstream", "modId": "gh1", "upstream_url": "https://github.com/test/mod"}'
    )

    with patch("dunamodmanager.gui.dependency_graph.view.open_url") as mock_open:
        view._on_script_message(None, js_val)
        mock_open.assert_called_once_with("https://github.com/test/mod")


def test_dependency_graph_provider_mod_id_display():
    """Verify provider mod IDs are displayed in graph HTML and node inspector."""
    import dunamodmanager.gui.dependency_graph as dg

    assert dg.__file__ is not None
    html_path = Path(dg.__file__).parent / "graph_assets" / "graph.html"
    content = html_path.read_text(encoding="utf-8")

    # Verify graph.html uses provider_mod_id with fallback to node.id
    assert "displayId = node.provider_mod_id || node.id;" in content
    assert "provider_mod_id: node.provider_mod_id || null" in content

    # Verify inspector label formatting in DependencyGraphWindow
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    win = DependencyGraphWindow("test_game", mock_mgr)

    # 1. Node with explicit provider_mod_id
    node_with_prov = {
        "id": "11111111-1111-1111-1111-111111111111",
        "provider_mod_id": "4242",
        "name": "Core Extender",
        "status": "enabled",
        "out_degree": 2,
        "in_degree": 5,
    }
    win._on_node_selected(node_with_prov)
    label_markup = win.inspector_label.get_text()
    assert "4242" in label_markup
    assert "11111111-1111-1111-1111-111111111111" not in label_markup

    # 2. A node without an upstream association uses its library identity.
    node_without_prov = {
        "id": "22222222-2222-2222-2222-222222222222",
        "name": "Script Framework",
        "status": "enabled",
        "out_degree": 0,
        "in_degree": 1,
    }
    win._on_node_selected(node_without_prov)
    label_markup2 = win.inspector_label.get_text()
    assert "22222222-2222-2222-2222-222222222222" in label_markup2
    mock_mgr.db.identities.get.assert_not_called()

    win.close()


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def test_dependency_graph_window_ellipsization_and_webkit_teardown(monkeypatch):
    """DependencyGraphWindow ellipsizes header/inspector labels and terminates WebKit on close."""
    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    load = MagicMock()
    evaluate = MagicMock()
    stop = MagicMock()
    terminate = MagicMock()

    monkeypatch.setattr(WebKit.WebView, "load_uri", lambda _webview, uri: load(uri))
    monkeypatch.setattr(WebKit.WebView, "evaluate_javascript", evaluate)
    monkeypatch.setattr(WebKit.WebView, "stop_loading", stop)
    monkeypatch.setattr(WebKit.WebView, "terminate_web_process", terminate)

    parent = Gtk.Window()
    win = DependencyGraphWindow(
        "Test Game With An Exceptionally Long Title",
        mock_mgr,
        parent_window=parent,
    )
    try:
        assert win.parent_window is parent
        assert win.get_transient_for() is None
        assert win.sub_lbl.get_ellipsize() == Pango.EllipsizeMode.END
        assert win.inspector_label.get_ellipsize() == Pango.EllipsizeMode.END

        view = win.graph_view
        on_node_selected = MagicMock()
        view.on_node_selected = on_node_selected
        view.set_graph_data([{"id": "pending"}], [])
        webview = view.webview
        assert webview is not None
        ucm = webview.get_user_content_manager()
        unregister = MagicMock(wraps=ucm.unregister_script_message_handler)
        monkeypatch.setattr(ucm, "unregister_script_message_handler", unregister)
        load.reset_mock()

        win.close()
        # Repeated cleanup must remain idempotent after teardown.
        view.cleanup()

        # Late WebKit signals after teardown must not trigger graph callbacks.
        webview.emit("load-changed", WebKit.LoadEvent.FINISHED)
        message = JavaScriptCore.Value.new_string(
            JavaScriptCore.Context.new(), '{"action":"nodeSelected","node":{"id":"late"}}'
        )
        ucm.emit("script-message-received::dmm", message)

        unregister.assert_called_once_with("dmm", None)
        stop.assert_called_once()
        terminate.assert_called_once()
        load.assert_not_called()
        evaluate.assert_not_called()
        on_node_selected.assert_not_called()
        assert view.webview is None
        assert view.on_node_selected is None
        assert view._pending_payload is None
        assert win.graph_view is None
        assert DependencyGraphWindow._instance is None
    finally:
        win.destroy()
        parent.destroy()


def test_dependency_graph_window_and_webview_are_garbage_collected_on_close(monkeypatch):
    """Closing a presented DependencyGraphWindow breaks C/Python cycles and collects WebKit."""
    import weakref

    from tests.async_helpers import reclaim_weakrefs
    from tests.conftest import untrack_gtk_windows

    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}
    monkeypatch.setattr(
        "dunamodmanager.gui.dependency_graph.window.run_in_background",
        lambda *_args, **_kwargs: None,
    )

    def _open_and_close() -> tuple[weakref.ReferenceType[object], ...]:
        parent = Gtk.Window()
        win = DependencyGraphWindow("test_game", mock_mgr, parent_window=parent)
        view = win.graph_view
        assert view is not None
        webview = view.webview
        assert webview is not None
        ucm = webview.get_user_content_manager()
        web_context = view._web_context
        network_session = view._network_session
        assert web_context is not None
        assert network_session is not None
        actions = win.actions

        refs = (
            weakref.ref(webview),
            weakref.ref(ucm),
            weakref.ref(web_context),
            weakref.ref(network_session),
            weakref.ref(view),
            weakref.ref(win),
            weakref.ref(actions),
        )
        Gtk.Widget.set_visible(win, True)
        win.close()
        assert actions.window is None
        parent.destroy()
        untrack_gtk_windows(win, parent)
        return refs

    (
        webview_ref,
        ucm_ref,
        web_context_ref,
        network_session_ref,
        view_ref,
        win_ref,
        actions_ref,
    ) = _open_and_close()
    reclaim_weakrefs(
        webview_ref,
        ucm_ref,
        web_context_ref,
        network_session_ref,
        view_ref,
        win_ref,
        actions_ref,
    )

    assert webview_ref() is None
    assert ucm_ref() is None
    assert web_context_ref() is None
    assert network_session_ref() is None
    assert view_ref() is None
    assert win_ref() is None
    assert actions_ref() is None


def test_dependency_graph_close_cancels_refresh_and_reclaims_idle_sqlite_handles(
    monkeypatch, tmp_path: Path
):
    """Closing DependencyGraphWindow cancels refresh, closes idle SQLite handles, and trims."""
    import weakref

    from dunamodmanager.core.db.connection import ConnectionManager
    from tests.async_helpers import reclaim_weakrefs, wait_until
    from tests.conftest import untrack_gtk_windows

    Adw.init()
    conn_mgr = ConnectionManager(tmp_path / "graph_reclaim.db")
    with conn_mgr.get_connection() as conn:
        conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
    state = conn_mgr._local.state
    assert state.connection is not None

    mock_mgr = MagicMock()
    mock_mgr.db.conn_mgr = conn_mgr
    mock_mgr.get_library_dependency_graph.return_value = {"nodes": [], "edges": []}

    cancelled: list[bool] = []

    class _PendingRefreshTask:
        def cancel(self) -> None:
            cancelled.append(True)

    reclaim_calls: list[str] = []

    class _ParentWithReclaim(Gtk.Window):
        _subscriptions_cleaned = False

        def _schedule_memory_reclaim(self) -> None:
            reclaim_calls.append("parent")

    from dunamodmanager.gui.dependency_graph import window as graph_window_mod

    orig_run_in_bg = graph_window_mod.run_in_background
    call_count = 0

    def _intercept_bg(task, on_success=None, on_error=None, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _PendingRefreshTask()
        return orig_run_in_bg(task, on_success=on_success, on_error=on_error, **kwargs)

    monkeypatch.setattr(graph_window_mod, "run_in_background", _intercept_bg)
    monkeypatch.setattr(WebKit.WebView, "load_uri", lambda *_args: None)

    def _run_cycle() -> weakref.ReferenceType[object]:
        parent = _ParentWithReclaim()
        win = DependencyGraphWindow("test_game", mock_mgr, parent_window=parent)
        win_ref = weakref.ref(win)
        win.close()
        wait_until(lambda: state.connection is None and reclaim_calls == ["parent"])
        parent.destroy()
        untrack_gtk_windows(win, parent)
        return win_ref

    try:
        win_ref = _run_cycle()
        assert cancelled == [True]
        reclaim_weakrefs(win_ref)
        assert win_ref() is None
    finally:
        conn_mgr.close_all()


def test_ignored_dependency_selector_dialog_markup_and_bulk_buttons(tmp_path: Path, request):
    """IgnoredDependencySelectorDialog escapes requirement names as valid Pango markup and
    attaches Select All / Deselect All buttons that update and persist parent selections."""
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.gui.dependency_graph.dialogs.ignored_dependency import (
        IgnoredDependencySelectorDialog,
    )

    Adw.init()
    db = DatabaseManager(tmp_path / "ignored_dep_dialog.sqlite")
    request.addfinalizer(db.close)
    req_uid = _mod_identity(db, "test_game", "100")
    parent_a = _mod_identity(db, "test_game", "201")
    parent_b = _mod_identity(db, "test_game", "202")
    db.save_mod_requirements(
        "test_game",
        parent_a,
        [{"req_mod_uid": req_uid, "req_mod_name": "Core & <Lib>", "is_optional": False}],
        [],
    )
    db.save_mod_requirements(
        "test_game",
        parent_b,
        [{"req_mod_uid": req_uid, "req_mod_name": "Core & <Lib>", "is_optional": False}],
        [],
    )

    mgr = ModManager(db=db)
    mgr.db = db
    parent = Gtk.Window()
    saved_calls: list[bool] = []

    def _sync_bg(task, on_success=None, on_error=None, **_kwargs):
        try:
            res = task()
        except Exception as err:
            if on_error is not None:
                on_error(err)
            else:
                raise
        else:
            if on_success is not None:
                on_success(res)

    from unittest.mock import patch

    with patch(
        "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
        side_effect=_sync_bg,
    ):
        dlg = IgnoredDependencySelectorDialog(
            parent=parent,
            game_name="test_game",
            req_mod_uid=req_uid,
            req_mod_name="Core & <Lib>",
            manager=mgr,
            on_saved=lambda: saved_calls.append(True),
        )
        try:
            # All PreferencesGroup titles and ActionRow titles parse cleanly as Pango markup
            def _walk(widget: Gtk.Widget) -> list[Gtk.Widget]:
                nodes = [widget]
                child = widget.get_first_child()
                while child is not None:
                    nodes.extend(_walk(child))
                    child = child.get_next_sibling()
                return nodes

            from tests.async_helpers import widget_markup_label

            all_widgets = _walk(dlg.get_content())
            groups = [w for w in all_widgets if isinstance(w, Adw.PreferencesGroup)]
            assert any(g.get_title() for g in groups)
            for grp in groups:
                if grp.get_title():
                    _, _, plain, _ = Pango.parse_markup(widget_markup_label(grp, "title"), -1, "\0")
                    assert "Core & <Lib>" in plain

            buttons = {w.get_label(): w for w in all_widgets if isinstance(w, Gtk.Button)}
            sel_all_lbl = translate("ui.dependency_graph.ignored_dialog.select_all")
            desel_all_lbl = translate("ui.dependency_graph.ignored_dialog.deselect_all")
            save_lbl = translate("ui.common.save")

            assert sel_all_lbl in buttons
            assert desel_all_lbl in buttons
            assert buttons[sel_all_lbl].get_parent() is not None
            assert buttons[desel_all_lbl].get_parent() is not None

            buttons[sel_all_lbl].emit("clicked")
            assert all(chk.get_active() for chk in dlg.parent_check_map.values())
            assert dlg._dirty is True

            buttons[desel_all_lbl].emit("clicked")
            assert all(not chk.get_active() for chk in dlg.parent_check_map.values())

            buttons[sel_all_lbl].emit("clicked")
            buttons[save_lbl].emit("clicked")
            assert saved_calls == [True]

            rows = db.get_all_requirements_for_game("test_game")
            ignored_parents = {
                r["mod_uid"] for r in rows if r["req_mod_uid"] == req_uid and r["is_ignored"]
            }
            assert ignored_parents == {parent_a, parent_b}
        finally:
            dlg.destroy()
            parent.destroy()
            mgr.close()


def test_confirm_toggle_tier_sets_safe_close_and_default_responses(monkeypatch):
    """confirm_toggle_tier configures cancel as both default and close response."""
    from dunamodmanager.core.models.enums import ModTier
    from dunamodmanager.gui.dependency_graph.dialogs.confirmations import confirm_toggle_tier

    Adw.init()
    parent = Gtk.Window()
    presented_dialogs: list[Adw.AlertDialog] = []
    try:
        monkeypatch.setattr(
            Adw.AlertDialog,
            "present",
            lambda dlg, _p: presented_dialogs.append(dlg),
        )
        confirm_toggle_tier(
            parent=parent,
            mod_name="Test Utility",
            tier=ModTier.UTILITY,
            enable=False,
        )
        assert len(presented_dialogs) == 1
        dlg = presented_dialogs[0]
        assert dlg.get_default_response() == "cancel"
        assert dlg.get_close_response() == "cancel"
    finally:
        parent.destroy()
