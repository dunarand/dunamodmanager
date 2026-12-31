"""Behavioral coverage for dependency graph hover tooltip layout and positioning."""

import re
from pathlib import Path

import gi
import pytest

gi.require_version("JavaScriptCore", "6.0")
from gi.repository import JavaScriptCore  # noqa: E402

from dunamodmanager.gui.dependency_graph import view as graph_view  # noqa: E402


def _load_graph_html() -> str:
    assets = Path(graph_view.__file__).parent / "graph_assets"
    return (assets / "graph.html").read_text(encoding="utf-8")


def _new_graph_context(width: int = 800, height: int = 600, tip_w: int = 240, tip_h: int = 64):
    context = JavaScriptCore.Context.new()

    def evaluate(script: str):
        result = context.evaluate(script, -1)
        exc = context.get_exception()
        assert exc is None, f"JS exception: {exc.to_string()}"
        return result

    evaluate(f"""
        const measureCalls = [];
        const window = {{}};
        const d3 = {{zoomIdentity: {{}}}};
        const elements = new Map();
        const document = {{
          getElementById: id => {{
            if (!elements.has(id)) {{
              elements.set(id, {{
                style: {{display: 'none', left: '', top: ''}},
                className: '',
                textContent: '',
                classList: {{
                  _set: new Set(),
                  add(cls) {{ this._set.add(cls); }},
                  contains(cls) {{ return this._set.has(cls); }}
                }},
                getBoundingClientRect() {{
                  measureCalls.push(this.style.display);
                  if (this.style.display === 'none') {{
                    return {{width: 0, height: 0}};
                  }}
                  return {{width: {tip_w}, height: {tip_h}}};
                }}
              }});
            }}
            return elements.get(id);
          }},
          addEventListener: () => {{}}
        }};
        const requestAnimationFrame = () => {{}};
    """)
    script = _load_graph_html().split("<script>", 1)[1].split("</script>", 1)[0]
    evaluate(script)
    evaluate(f"width = {width}; height = {height};")
    return evaluate


@pytest.mark.parametrize(
    ("mx", "my", "width", "height", "tip_w", "tip_h", "expected_x", "expected_y"),
    [
        # Center: placed bottom-right of cursor with single 14px offset.
        (300, 200, 800, 600, 240, 64, 314, 214),
        # Near right edge: flips left of cursor.
        (760, 200, 800, 600, 240, 64, 506, 214),
        # Near bottom edge: flips above cursor.
        (300, 560, 800, 600, 240, 64, 314, 482),
        # Near bottom-right corner: flips left and up.
        (790, 590, 800, 600, 240, 64, 536, 512),
        # Near top-left edge: stays within viewport margin.
        (2, 2, 800, 600, 240, 64, 16, 16),
        # Narrow viewport smaller than tooltip: clamped to left/top edge margin.
        (100, 50, 200, 100, 240, 64, 8, 8),
    ],
)
def test_tooltip_positions_and_clamps_using_measured_dimensions(
    mx, my, width, height, tip_w, tip_h, expected_x, expected_y
):
    evaluate = _new_graph_context(width=width, height=height, tip_w=tip_w, tip_h=tip_h)
    evaluate(
        f"""
        showTooltip({{
          id: 'test_ns-LongExampleModName',
          name: 'Example Utility Mod',
          tier: 'utility',
          status: 'enabled'
        }}, {mx}, {my});
        """
    )

    # Display must be switched to 'block' before measuring so dimensions are non-zero.
    assert evaluate("measureCalls[0]").to_string() == "block"
    assert evaluate("parseFloat(tooltipEl.style.left)").to_double() == pytest.approx(expected_x)
    assert evaluate("parseFloat(tooltipEl.style.top)").to_double() == pytest.approx(expected_y)


def test_every_tooltip_badge_state_has_a_css_rule():
    html = _load_graph_html()
    style = html.split("<style>", 1)[1].split("</style>", 1)[0]
    evaluate = _new_graph_context()
    cases = [
        ("{id: 'm', name: 'M', status: 'ignored'}", "ignored"),
        ("{id: 'm', name: 'M', status: 'missing_optional'}", "optional"),
        ("{id: 'm', name: 'M', status: 'missing'}", "missing"),
        ("{id: 'm', name: 'M', tier: 'engine', status: 'enabled'}", "engine"),
        ("{id: 'm', name: 'M', tier: 'utility', status: 'enabled'}", "utility"),
        ("{id: 'm', name: 'M', status: 'enabled'}", "enabled"),
        ("{id: 'm', name: 'M', status: 'disabled'}", "disabled"),
        ("{id: 'm', name: 'M', status: 'downloaded'}", "downloaded"),
    ]
    for node_js, expected_class in cases:
        evaluate("ttBadge.classList._set.clear();")
        evaluate(f"showTooltip({node_js}, 100, 100);")
        assert evaluate(f"ttBadge.classList.contains('{expected_class}')").to_boolean()
        assert re.search(rf"\.tt-badge\.{re.escape(expected_class)}\b", style), (
            f"Missing CSS rule for .tt-badge.{expected_class}"
        )


def test_tooltip_css_prevents_badge_wrapping_and_double_offset():
    html = _load_graph_html()
    style = html.split("<style>", 1)[1].split("</style>", 1)[0]

    tooltip_rule = re.search(r"#graph-tooltip\s*\{([^}]+)\}", style)
    assert tooltip_rule is not None
    assert "transform:" not in tooltip_rule.group(1)

    badge_rule = re.search(r"#graph-tooltip\s+\.tt-badge\s*\{([^}]+)\}", style)
    assert badge_rule is not None
    assert "white-space: nowrap" in badge_rule.group(1)


def test_tooltip_omits_mod_identifier_id():
    html = _load_graph_html()
    assert 'id="ttId"' not in html
    assert ".tt-id" not in html
    evaluate = _new_graph_context()
    evaluate(
        """
        showTooltip({
          id: 'test_mod_uid',
          provider_mod_id: 'test_ns-LongExampleModName',
          name: 'Example Utility Mod',
          tier: 'utility',
          status: 'enabled'
        }, 100, 100);
        """
    )
    assert not evaluate("elements.has('ttId')").to_boolean()
