"""Theme contrast, CSS parsing, and appearance-adaptation tests."""

from __future__ import annotations

import re

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

from dunamodmanager.gui.logs_pane import LogsPane  # noqa: E402
from dunamodmanager.gui.styles import (  # noqa: E402
    _BASE_CSS,
    _DARK_CSS,
    _HIGH_CONTRAST_CSS,
    apply_app_css,
)


def _srgb_to_linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def _hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
    cleaned = hex_color.lstrip("#")
    return (
        int(cleaned[0:2], 16) / 255.0,
        int(cleaned[2:4], 16) / 255.0,
        int(cleaned[4:6], 16) / 255.0,
    )


def _relative_luminance(rgb: tuple[float, float, float]) -> float:
    r, g, b = (_srgb_to_linear(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _wcag_contrast(fg_rgb: tuple[float, float, float], bg_rgb: tuple[float, float, float]) -> float:
    l1 = _relative_luminance(fg_rgb)
    l2 = _relative_luminance(bg_rgb)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _composite_alpha(fg_hex: str, alpha: float, base_hex: str) -> tuple[float, float, float]:
    fr, fg, fb = _hex_to_rgb(fg_hex)
    br, bg, bb = _hex_to_rgb(base_hex)
    return (
        fr * alpha + br * (1.0 - alpha),
        fg * alpha + bg * (1.0 - alpha),
        fb * alpha + bb * (1.0 - alpha),
    )


def _parse_rules(section_css: str) -> dict[str, dict[str, str]]:
    clean = re.sub(r"/\*.*?\*/", "", section_css, flags=re.DOTALL)
    rules: dict[str, dict[str, str]] = {}
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]+)\}", clean):
        props: dict[str, str] = {}
        for stmt in body.split(";"):
            if ":" in stmt:
                k, _, v = stmt.partition(":")
                props[k.strip()] = v.strip()
        for sel in selectors.split(","):
            key = " ".join(sel.strip().split())
            if key:
                rules.setdefault(key, {}).update(props)
    return rules


def test_app_css_parses_cleanly() -> None:
    """Application CSS must parse without errors on the active GTK runtime."""
    Adw.init()
    provider = Gtk.CssProvider()
    errors: list[str] = []
    provider.connect("parsing-error", lambda _p, _sec, err: errors.append(err.message))
    for css in (_BASE_CSS, _DARK_CSS, _HIGH_CONTRAST_CSS):
        if hasattr(provider, "load_from_string"):
            provider.load_from_string(css)
        else:
            provider.load_from_data(css.encode("utf-8"))
    assert errors == []


def test_styles_meet_wcag_aa_contrast_in_light_and_dark_modes() -> None:
    """Status, filter, alert, and metric foregrounds meet AA contrast in both schemes."""
    light_rules = _parse_rules(_BASE_CSS)
    dark_rules = _parse_rules(_DARK_CSS)

    for rules, surfaces in (
        (light_rules, ("#fafafa", "#ffffff")),
        (dark_rules, ("#242424", "#363636")),
    ):
        alert_fg = _hex_to_rgb(rules[".log-alert-card label"]["color"])
        alert_bg = rules[".log-alert-card"]["background-color"]
        tint = re.fullmatch(r"alpha\((#[0-9a-fA-F]{6}),\s*([0-9.]+)\)", alert_bg)
        assert tint is not None
        for base in surfaces:
            assert _wcag_contrast(alert_fg, _composite_alpha(tint[1], float(tint[2]), base)) >= 4.5

    # Light mode: verify foreground against plain surfaces (#fafafa / #ffffff) and pill tints
    pill_selectors = [
        ".status-pill-enabled",
        ".status-pill-disabled",
        ".status-pill-downloaded",
        ".status-pill-missing",
        ".status-pill-warning",
        ".status-pill-orphaned",
        ".status-pill-optional",
        ".status-pill-ignored",
        ".badge-always-include",
        ".badge-never-include",
        ".badge-save-prereq",
    ]
    for sel in pill_selectors:
        fg_hex = light_rules[sel]["color"]
        bg_expr = light_rules[sel]["background-color"]
        m = re.fullmatch(r"alpha\((#[0-9a-fA-F]{6}),\s*([0-9.]+)\)", bg_expr)
        assert m is not None, f"Unexpected background expression for {sel}: {bg_expr}"
        tint_hex, alpha = m.group(1), float(m.group(2))
        for base in ("#ffffff", "#fafafa"):
            ratio = _wcag_contrast(_hex_to_rgb(fg_hex), _composite_alpha(tint_hex, alpha, base))
            assert ratio >= 4.5, f"Light contrast {ratio:.2f} < 4.5 for {sel} on {base}"

        dark_fg = dark_rules[sel]["color"]
        dark_bg = dark_rules[sel]["background-color"]
        dm = re.fullmatch(r"alpha\((#[0-9a-fA-F]{6}),\s*([0-9.]+)\)", dark_bg)
        assert dm is not None
        dtint, dalpha = dm.group(1), float(dm.group(2))
        for base in ("#242424", "#363636"):
            ratio = _wcag_contrast(_hex_to_rgb(dark_fg), _composite_alpha(dtint, dalpha, base))
            assert ratio >= 4.5, f"Dark contrast {ratio:.2f} < 4.5 for {sel} on {base}"

    activity_icons = [
        ".activity-category-update",
        ".activity-category-branch",
        ".activity-category-optional",
        ".activity-category-demoted",
        ".activity-category-unavailable",
    ]
    plain_selectors = [
        *activity_icons,
        ".filter-excluded label",
        ".accent-error",
        ".accent-warning",
        ".alert-block-note .alert-title",
        ".alert-block-tip .alert-title",
        ".alert-block-important .alert-title",
        ".alert-block-warning .alert-title",
        ".alert-block-caution .alert-title",
        ".card-metric-required .metric-card-value",
        ".card-metric-downloaded .metric-card-value",
        ".card-metric-optional .metric-card-value",
        ".card-metric-affected .metric-card-value",
        ".card-metric-conflicts .metric-card-value",
        ".card-metric-overrides .metric-card-value",
    ]
    for sel in plain_selectors:
        fg_hex = light_rules[sel]["color"]
        assert _wcag_contrast(_hex_to_rgb(fg_hex), _hex_to_rgb("#fafafa")) >= 4.5, sel
        assert _wcag_contrast(_hex_to_rgb(fg_hex), _hex_to_rgb("#ffffff")) >= 4.5, sel
        dark_fg = dark_rules[sel]["color"]
        assert _wcag_contrast(_hex_to_rgb(dark_fg), _hex_to_rgb("#242424")) >= 4.5, sel
        assert _wcag_contrast(_hex_to_rgb(dark_fg), _hex_to_rgb("#363636")) >= 4.5, sel

    window_tint = r"alpha\(@window_fg_color,\s*([0-9.]+)\)"
    count_tint = re.fullmatch(window_tint, light_rules[".activity-filter-count"]["color"])
    archived_tint = re.fullmatch(window_tint, light_rules[".activity-category-archived"]["color"])
    assert count_tint is not None and archived_tint is not None
    for rules, surface, foreground in (
        (light_rules, "#fafafa", "#000000"),
        (dark_rules, "#242424", "#ffffff"),
    ):
        fg = _hex_to_rgb(foreground)
        for state in ("", ":hover", ":checked"):
            selector = f"button.activity-filter{state}"
            tint = re.fullmatch(window_tint, light_rules[selector]["background-color"])
            assert tint is not None
            bg = _composite_alpha(foreground, float(tint[1]), surface)
            assert _wcag_contrast(fg, bg) >= 4.5, selector
            for color_tint, minimum in ((count_tint, 4.5), (archived_tint, 3)):
                alpha = float(color_tint[1])
                color = tuple(f * alpha + b * (1 - alpha) for f, b in zip(fg, bg, strict=True))
                assert _wcag_contrast(color, bg) >= minimum, selector
            for icon in activity_icons:
                assert _wcag_contrast(_hex_to_rgb(rules[icon]["color"]), bg) >= 3, (icon, selector)

    solid_buttons = [
        ".mod-status-enabled button",
        ".mod-status-active-tool button",
        ".mod-status-disabled button",
        ".mod-status-downloaded button",
        ".mod-status-warning button",
        ".pill-critical",
        ".pill-error",
        ".pill-warning",
        ".pill-info",
        ".pill-debug",
    ]
    for sel in solid_buttons:
        ratio = _wcag_contrast(
            _hex_to_rgb(light_rules[sel]["color"]),
            _hex_to_rgb(light_rules[sel]["background-color"]),
        )
        assert ratio >= 4.5, f"Solid contrast {ratio:.2f} < 4.5 for {sel}"


def test_app_css_updates_widget_foregrounds_when_color_scheme_changes() -> None:
    style_manager = Adw.StyleManager.get_default()
    original_scheme = style_manager.get_color_scheme()
    window = Gtk.Window()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    window.set_child(box)

    from dunamodmanager.gui.components.status_pill import StatusPill

    pills = {}
    for status in ("warning", "downloaded", "optional", "orphaned"):
        pill = StatusPill(status)
        box.append(pill)
        pills[f"status-pill-{status}"] = pill.label

    alert_card = Gtk.Box(css_classes=["log-alert-card"])
    alert_label = Gtk.Label(label="Alert")
    alert_card.append(alert_label)
    box.append(alert_card)

    def read_foregrounds(css: str) -> dict[str, str]:
        rules = _parse_rules(css)
        colors = {}
        for css_class, lbl in pills.items():
            color = lbl.get_color()
            expected = _hex_to_rgb(rules[f".{css_class}"]["color"])
            assert (color.red, color.green, color.blue) == pytest.approx(expected), css_class
            colors[css_class] = color.to_string()
        alert_color = alert_label.get_color()
        expected = _hex_to_rgb(rules[".log-alert-card label"]["color"])
        assert (alert_color.red, alert_color.green, alert_color.blue) == pytest.approx(expected)
        colors["log-alert-card"] = alert_color.to_string()
        return colors

    try:
        style_manager.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        apply_app_css()
        apply_app_css()
        window.realize()
        light = read_foregrounds(_BASE_CSS)

        style_manager.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        dark = read_foregrounds(_DARK_CSS)
        assert all(dark[name] != color for name, color in light.items())

        style_manager.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        assert read_foregrounds(_BASE_CSS) == light
    finally:
        window.destroy()
        style_manager.set_color_scheme(original_scheme)


def test_logs_pane_updates_tag_colors_on_style_manager_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LogsPane adapts warning and severity tag foregrounds to Light and Dark styles."""
    Adw.init()
    sm = Adw.StyleManager.get_default()
    original_scheme = sm.get_color_scheme()
    fake_hc = {"value": False}
    monkeypatch.setattr(sm, "get_high_contrast", lambda: fake_hc["value"])

    pane = LogsPane()
    try:
        tag_table = pane.text_view.get_buffer().get_tag_table()
        warn_tag = tag_table.lookup("level_warning")
        assert warn_tag is not None

        sm.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        light_rgba: Gdk.RGBA = warn_tag.get_property("foreground-rgba")
        light_contrast = _wcag_contrast(
            (light_rgba.red, light_rgba.green, light_rgba.blue),
            _hex_to_rgb("#ffffff"),
        )
        assert light_contrast >= 4.5

        sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        dark_rgba: Gdk.RGBA = warn_tag.get_property("foreground-rgba")
        dark_contrast = _wcag_contrast(
            (dark_rgba.red, dark_rgba.green, dark_rgba.blue),
            _hex_to_rgb("#242424"),
        )
        assert dark_contrast >= 4.5
        assert (light_rgba.red, light_rgba.green, light_rgba.blue) != (
            dark_rgba.red,
            dark_rgba.green,
            dark_rgba.blue,
        )

        # High contrast notification updates palette as well
        fake_hc["value"] = True
        sm.notify("high-contrast")
        hc_dark_rgba: Gdk.RGBA = warn_tag.get_property("foreground-rgba")
        hc_contrast = _wcag_contrast(
            (hc_dark_rgba.red, hc_dark_rgba.green, hc_dark_rgba.blue),
            _hex_to_rgb("#242424"),
        )
        assert hc_contrast >= 7.0
        assert (hc_dark_rgba.red, hc_dark_rgba.green, hc_dark_rgba.blue) != (
            dark_rgba.red,
            dark_rgba.green,
            dark_rgba.blue,
        )
    finally:
        pane.cleanup()
        sm.set_color_scheme(original_scheme)
