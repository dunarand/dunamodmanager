"""Behavioral coverage for clearing dependency graph selections with Escape."""

from pathlib import Path
from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("JavaScriptCore", "6.0")
gi.require_version("WebKit", "6.0")
from gi.repository import JavaScriptCore, WebKit  # noqa: E402

from dunamodmanager.gui.dependency_graph import view as graph_view  # noqa: E402


@pytest.mark.parametrize("selection", ["single", "multiple", "empty"])
def test_escape_clears_graph_selection_and_context_menu(selection):
    """Run the shipped graph script with a minimal DOM and inspect its outgoing state."""
    context = JavaScriptCore.Context.new()

    def evaluate(script):
        result = context.evaluate(script, -1)
        assert context.get_exception() is None
        return result

    evaluate("""
        const messages = [];
        const window = {
          webkit: {messageHandlers: {dmm: {postMessage: msg => messages.push(JSON.parse(msg))}}}
        };
        const d3 = {zoomIdentity: {}};
        const elements = new Map();
        const document = {
          getElementById: id => {
            if (!elements.has(id)) elements.set(id, {style: {display: 'none'}});
            return elements.get(id);
          },
          addEventListener: () => {}
        };
        const requestAnimationFrame = () => {};
    """)
    assets = Path(graph_view.__file__).parent / "graph_assets"
    script = (assets / "graph.html").read_text(encoding="utf-8").split("<script>", 1)[1]
    evaluate(script.split("</script>", 1)[0])
    if selection == "single":
        evaluate("selectNode({id: 'test_mod', name: 'Test Mod'});")
        assert evaluate("selectedNode.id").to_string() == "test_mod"
    elif selection == "multiple":
        evaluate("""
            multiSelectedNodes.set('test_mod_a', {id: 'test_mod_a'});
            multiSelectedNodes.set('test_mod_b', {id: 'test_mod_b'});
        """)
        assert evaluate("multiSelectedNodes.size").to_int32() == 2
    evaluate("ctxMenuEl.style.display = 'block'; contextNode = {id: 'test_mod'};")

    evaluate("window.handleEscape();")

    assert evaluate("selectedNode === null && multiSelectedNodes.size === 0").to_boolean()
    assert evaluate("contextNode === null && ctxMenuEl.style.display === 'none'").to_boolean()
    assert evaluate("JSON.stringify(messages.at(-1))").to_string() == (
        '{"action":"nodeSelected","node":null}'
    )
    evaluate("window.handleEscape();")
    assert evaluate("selectedNode === null && multiSelectedNodes.size === 0").to_boolean()


@pytest.mark.parametrize("loaded", [False, True])
def test_escape_dispatch_waits_for_graph_load_and_stops_after_cleanup(monkeypatch, loaded):
    monkeypatch.setattr(WebKit.WebView, "load_uri", lambda *args: None)
    evaluate = MagicMock()
    monkeypatch.setattr(WebKit.WebView, "evaluate_javascript", evaluate)
    view = graph_view.DependencyGraphView()
    try:
        view._is_loaded = loaded
        view.handle_escape()
        if loaded:
            evaluate.assert_called_once_with(
                "window.handleEscape();", -1, None, None, None, None, None
            )
        else:
            evaluate.assert_not_called()
        evaluate.reset_mock()
        view.cleanup()
        view.handle_escape()
        evaluate.assert_not_called()
    finally:
        view.cleanup()
