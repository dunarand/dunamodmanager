"""Application-wide CSS provider for dunamodmanager."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, GObject, Gtk

if TYPE_CHECKING:
    from dunamodmanager.core.appearance import InterfacePalette

_HAS_COLOR_VARIABLES = Gtk.check_version(4, 16, 0) is None and Adw.get_minor_version() >= 6
_NAMED_COLOR = re.compile(r"@([a-z][a-z0-9_]*_color)\b")

_CSS = """
/* The enclosing preference row owns the card background. */
list.adaptive-row-text {
    background: transparent;
}

/* The enclosing row already supplies the generic row padding. */
list.adaptive-row-text > row {
    padding: 0;
}

/* ── Status button color codes ─────────────────────────────────────────── */

.status-cell-box,
.status-cell-box button,
.status-cell-box splitbutton,
.data-table row,
.data-table listitem,
.data-table cell,
.mod-status-enabled button,
.mod-status-disabled button,
.mod-status-staged button,
.mod-status-warning button,
.mod-status-active-tool button,
.mod-status-downloaded button {
    transition: none;
}

.data-table row,
.data-table listitem,
.data-table cell {
    min-height: 38px;
    padding-top: 0px;
    padding-bottom: 0px;
}

.data-table cell {
    /* Cell widgets supply their own insets so compact values can use the available width. */
    padding-left: 0;
    padding-right: 0;
}

image.picker-status {
    padding: 3px;
    border-radius: 5px;
}

.mod-status-enabled button,
image.picker-status.mod-status-enabled {
    background-color: #1e8254;
    color: #ffffff;
}

.mod-status-enabled button:hover {
    background-color: #22945f;
    color: #ffffff;
}

.mod-status-active-tool button,
image.picker-status.mod-status-active-tool {
    background-color: #b84d00;
    color: #ffffff;
}

.mod-status-active-tool button:hover {
    background-color: #cc5600;
    color: #ffffff;
}

.mod-status-disabled button,
image.picker-status.mod-status-disabled {
    background-color: #5e5c64;
    color: #ffffff;
}

.mod-status-disabled button:hover {
    background-color: #6a6970;
    color: #ffffff;
}

.mod-status-downloaded button,
image.picker-status.mod-status-downloaded {
    background-color: #302d36;
    color: #deddda;
}

.mod-status-downloaded button:hover {
    background-color: #3d3846;
    color: #ffffff;
}

.mod-status-warning button {
    background-color: #e5a50a;
    color: #000000;
}

.mod-status-warning button:hover {
    background-color: #f5c211;
    color: #000000;
}

/* ── Status cell: enforce constant width ────────────────────────────────── */
.status-cell-box {
    min-width: 130px;
    padding-left: 6px;
    padding-right: 6px;
}

"""

_BASE_CSS = (
    _CSS
    + """
/* ── Compact Action Rows for Popovers ───────────────────────────────────── */

popover.compact-action-menu > contents {
    min-width: 16em;
}

popover.menu button.wrapping-menu-row {
    min-height: 24px;
    padding: 4px 10px;
}

/* ── Game Cover Banner ─────────────────────────────────────────────────── */
.game-cover-banner {
    border-radius: 6px;
}

/* ── Card Studio High-Density Controls & Compact Rows ─────────────────── */
.compact-studio-row {
    min-height: 38px;
    padding-top: 2px;
    padding-bottom: 2px;
}

.compact-studio-row label.title {
    font-size: 0.88em;
}

.compact-studio-row popover > contents {
    padding: 6px;
}

.compact-studio-row popover listview > row {
    min-height: 32px;
    padding: 4px 10px;
    border-radius: 6px;
}

.card-studio-separator {
    margin-top: 2px;
    margin-bottom: 2px;
    opacity: 0.25;
}

/* ── Standardized Header Icon Buttons ──────────────────────────────────── */
button.header-icon-btn, button.image-button {
    min-width: 34px;
    min-height: 34px;
    padding: 0px;
}

/* ── Compact Task Row Cancel Button ────────────────────────────────────── */
button.compact-cancel-btn {
    min-height: 20px;
    min-width: 20px;
    padding: 0px;
    margin: 0px;
}

/* ── Compact Sidebar Filter Accordion ───────────────────────────────────── */
.compact-filter-expander {
    margin-bottom: 4px;
}
.compact-filter-expander title {
    font-weight: 600;
    font-size: 0.9em;
    min-height: 24px;
    padding: 2px 4px;
}
.compact-filter-box {
    padding-left: 8px;
    padding-right: 4px;
}
.compact-filter-row {
    padding: 1px 0px;
    min-height: 22px;
}
.compact-filter-row checkbutton label {
    font-size: 0.88em;
}

/* ── Download Row Title Link ────────────────────────────────────────────── */
.download-title-link:hover {
    text-decoration: underline;
}

/* ── Nexus Fetch Queue Banner ───────────────────────────────────────────── */
.fetch-timer-pill {
    border-radius: 6px;
    padding: 0 10px;
    min-height: 34px;
    background-color: alpha(@window_fg_color, 0.08);
    border: 1px solid alpha(@window_fg_color, 0.14);
}
.fetch-timer-pill .symbolic-icon {
    -gtk-icon-size: 16px;
}
.fetch-timer-label {
    font-size: 1.05em;
    font-weight: 700;
    letter-spacing: 0.03em;
}
.fetch-timer-pill.paused {
    background-color: alpha(#e5a50a, 0.16);
    border-color: alpha(#e5a50a, 0.35);
    color: #785300;
}

/* ── Status Pills & Badges ─────────────────────────────────────────────── */
.status-pill {
    border-radius: 9999px;
    padding: 1px 7px;
    min-height: 18px;
    font-size: 0.82em;
    font-weight: 600;
}
.status-pill label {
    font-size: 0.82em;
    font-weight: 600;
}
.status-pill-enabled,
.status-pill-resolved,
.status-pill.resolved,
label.status-pill.mod-status-enabled {
    background-color: alpha(#26a269, 0.14);
    color: #196f46;
    border: 1px solid alpha(#196f46, 0.35);
}
.status-pill-disabled {
    background-color: alpha(#77767b, 0.16);
    color: #4a494d;
    border: 1px solid alpha(#4a494d, 0.35);
}
.status-pill-downloaded {
    background-color: alpha(#5e5c64, 0.16);
    color: #424048;
    border: 1px solid alpha(#424048, 0.3);
}
.status-pill-missing {
    background-color: alpha(#e01b24, 0.14);
    color: #b01520;
    border: 1px solid alpha(#b01520, 0.35);
}
.status-pill-outdated,
.status-pill-warning,
.status-pill.warning,
label.status-pill.mod-status-warning {
    background-color: alpha(#e5a50a, 0.18);
    color: #785300;
    border: 1px solid alpha(#785300, 0.35);
}
.status-pill-orphaned {
    background-color: alpha(#9141ac, 0.14);
    color: #702c88;
    border: 1px solid alpha(#702c88, 0.35);
}
.status-pill-optional {
    background-color: alpha(#1c71d8, 0.14);
    color: #1557a8;
    border: 1px solid alpha(#1557a8, 0.35);
}
.status-pill-ignored {
    background-color: alpha(#582870, 0.14);
    color: #67287d;
    border: 1px solid alpha(#67287d, 0.35);
}

/* ── Tag Chips ─────────────────────────────────────────────────────────── */
.tag-chip {
    border-radius: 8px;
    padding: 2px 6px;
    background-color: alpha(@window_fg_color, 0.08);
    border: 1px solid alpha(@window_fg_color, 0.12);
}
.tag-chip label {
    font-size: 0.85em;
    font-weight: 500;
}

/* ── Metric Cards ──────────────────────────────────────────────────────── */
.metric-card {
    border-radius: 10px;
    padding: 10px 14px;
    background-color: alpha(@window_fg_color, 0.05);
    border: 1px solid alpha(@window_fg_color, 0.08);
}
.metric-card-value {
    font-size: 1.4em;
    font-weight: 700;
}
.metric-card-title {
    font-size: 0.82em;
}

/* ── Activity Feed ────────────────────────────────────────────────────── */
.activity-card {
    padding: 8px 10px;
}
.activity-cover-box {
    border-radius: 6px;
    background-color: alpha(@window_fg_color, 0.05);
}
.activity-cover-box picture,
.activity-cover-box stack {
    border-radius: 6px;
}

button.activity-filter {
    min-height: 28px;
    padding: 2px 10px;
    border: 1px solid transparent;
    background-color: alpha(@window_fg_color, 0.05);
    color: @window_fg_color;
    font-size: 0.9em;
    font-weight: 600;
}
button.activity-filter:hover {
    background-color: alpha(@window_fg_color, 0.10);
}
button.activity-filter:checked {
    background-color: alpha(@window_fg_color, 0.18);
    border-color: alpha(@window_fg_color, 0.18);
}
.activity-filter-count {
    color: alpha(@window_fg_color, 0.75);
    font-variant-numeric: tabular-nums;
}

.activity-category-icon {
    -gtk-icon-size: 16px;
}
.activity-category-update {
    color: #1557a8;
}
.activity-category-branch {
    color: #196f46;
}
.activity-category-optional {
    color: #702c88;
}
.activity-category-demoted {
    color: #785300;
}
.activity-category-archived {
    color: alpha(@window_fg_color, 0.72);
}
.activity-category-unavailable {
    color: #b01520;
}

button.activity-download {
    color: @accent_color;
    background-color: alpha(@accent_bg_color, 0.14);
}
button.activity-download:hover,
button.activity-read-more:hover {
    background-color: alpha(@accent_bg_color, 0.22);
}
button.activity-download:active,
button.activity-read-more:active {
    background-color: alpha(@accent_bg_color, 0.30);
}
button.activity-read-more {
    color: @accent_color;
    min-height: 24px;
    padding: 1px 8px;
    font-size: 0.9em;
}

/* ── Column Drag & Drop Reordering ────────────────────────────────────── */
.column-drag-row {
    background-color: @card_bg_color;
    border-radius: 8px;
    opacity: 1.0;
}
.column-drag-row:hover {
    background-color: @card_bg_color;
}
.column-drop-highlight {
    background-color: alpha(@accent_bg_color, 0.25);
    border-radius: 8px;
    opacity: 1.0;
}
drag-icon,
drag-icon *,
window.drag-icon,
dnd,
window.dnd,
widget.dnd {
    background-color: @card_bg_color;
    opacity: 1.0;
}

/* ── Game Cover Banners ─────────────────────────────────────────────────── */
.game-cover-banner {
    border-radius: 8px;
}
.card aspectframe,
.card aspectframe > picture,
.card .game-cover-banner {
    border-top-left-radius: 11px;
    border-top-right-radius: 11px;
    border-bottom-left-radius: 0px;
    border-bottom-right-radius: 0px;
}

/* ── Mod Details Cover Banner ──────────────────────────────────────────── */
aspectframe.mod-cover-frame,
.mod-cover-frame {
    border-radius: 12px;
}
aspectframe.mod-cover-frame picture,
picture.mod-cover-picture {
    border-radius: 12px;
}

/* ── Symbolic Icons ────────────────────────────────────────────────────── */
.header-icon-btn .symbolic-icon,
.metric-card .symbolic-icon,
.column-drag-row .symbolic-icon {
    -gtk-icon-size: 18px;
}

.tag-chip .symbolic-icon,
.requirement-badge .symbolic-icon {
    -gtk-icon-size: 14px;
}

.requirement-badge.badge-accent {
    color: @accent_color;
}

.requirement-badge.badge-success {
    color: @success_color;
}

.requirement-badge.badge-muted {
    opacity: 0.75;
}

.requirement-badge.badge-warning,
.requirement-badge.badge-required {
    color: @error_color;
}

.requirement-badge.badge-required {
    font-weight: bold;
}

/* ── Tri-State Filter Exclusion ──────────────────────────────────────────── */
.filter-excluded check {
    background-color: #c01c28;
    color: #ffffff;
    border-color: #a51d2d;
}

.filter-excluded check:hover {
    background-color: #e01b24;
}

.filter-excluded label {
    color: #b01520;
}

/* ── Log Severity Badges & Filter Pills ──────────────────────────────────── */
.pill-critical {
    background-color: #9141ac;
    color: #ffffff;
    font-weight: bold;
    border-radius: 6px;
    padding: 2px 8px;
}

.pill-error {
    background-color: #e01b24;
    color: #ffffff;
    font-weight: bold;
    border-radius: 6px;
    padding: 2px 8px;
}

.pill-warning {
    background-color: #f6d32d;
    color: #3d3846;
    font-weight: bold;
    border-radius: 6px;
    padding: 2px 8px;
}

.log-alert-card {
    background-color: alpha(#e01b24, 0.14);
    border: 1px solid alpha(#e01b24, 0.45);
    border-radius: 8px;
    padding: 8px 12px;
}

.log-alert-card label {
    color: #241f31;
}

.accent-error {
    color: #b01520;
}

.accent-warning {
    color: #785300;
}

.pill-info {
    background-color: #1c71d8;
    color: #ffffff;
    font-weight: bold;
    border-radius: 6px;
    padding: 2px 8px;
}

.pill-debug {
    background-color: #5e5c64;
    color: #ffffff;
    border-radius: 6px;
    padding: 2px 8px;
}

.filter-pill-inactive {
    opacity: 0.45;
}

.filter-pill-active {
    opacity: 1.0;
    font-weight: bold;
}

/* ── Compact Pagination Entry ────────────────────────────────────────────── */
entry.pagination-entry {
    min-height: 22px;
    min-width: 36px;
    padding: 1px 4px;
    font-size: 0.9em;
    border-radius: 6px;
}

/* ── Bisection Scoping Banner & Badges ───────────────────────────────────── */
.scoping-banner {
    background-color: alpha(@accent_bg_color, 0.12);
    border-bottom: 1px solid alpha(@accent_color, 0.3);
    padding: 4px 10px;
}

.scoping-banner button {
    padding-left: 8px;
    padding-right: 8px;
}

.scoping-badge {
    border-radius: 9999px;
    padding: 1px 6px;
    font-size: 0.78em;
    font-weight: 600;
}

.badge-always-include {
    background-color: alpha(#26a269, 0.14);
    color: #196f46;
    border: 1px solid alpha(#196f46, 0.35);
}

.badge-never-include {
    background-color: alpha(#e01b24, 0.14);
    color: #b01520;
    border: 1px solid alpha(#b01520, 0.35);
}

.badge-save-prereq {
    background-color: alpha(#9141ac, 0.14);
    color: #702c88;
    border: 1px solid alpha(#702c88, 0.35);
}

/* ── Mod File / Folder Drag & Drop Highlight ────────────────────────────── */
.mod-drop-highlight {
    background-color: alpha(@accent_bg_color, 0.15);
    outline: 2px dashed @accent_bg_color;
    outline-offset: -2px;
    border-radius: 6px;
    transition: all 150ms ease-in-out;
}

/* ── Rich Text Monospace Code Blocks ────────────────────────────────────── */
.code-block-frame {
    background-color: #181a20;
    border: 1px solid alpha(@borders, 0.6);
    border-radius: 6px;
}

.code-block-view, .code-block-view text {
    background-color: #181a20;
    color: #e0e0e0;
    font-size: 1.0em;
}

/* ── Rich Text Documentation View ─────────────────────────────────────────── */
textview.rich-text-view,
textview.rich-text-view text,
.rich-text-view,
.rich-text-view text {
    background-color: transparent;
    background: transparent;
}

.rich-text-url-preview {
    background-color: @popover_bg_color;
    color: @popover_fg_color;
    border: 1px solid @borders;
    border-radius: 6px;
    padding: 6px 10px;
    box-shadow: 0 2px 6px rgba(0, 0, 0, 0.25);
}

/* ── Rich Text Markdown Tables ───────────────────────────────────────────── */
.markdown-table-frame {
    background-color: alpha(@card_bg_color, 0.5);
    border: 1px solid alpha(@borders, 0.7);
    border-radius: 6px;
    padding: 0;
}

.markdown-table-header {
    background-color: alpha(@borders, 0.45);
    font-weight: bold;
    border-bottom: 1px solid alpha(@borders, 0.8);
}

.markdown-table-header label {
    font-weight: bold;
}

.markdown-table-cell {
    padding: 6px 14px;
}

.markdown-table-cell label {
    min-height: 20px;
}

.markdown-table-row-alt {
    background-color: alpha(@borders, 0.15);
}

/* ── Rich Text Alert Callout Blocks ───────────────────────────────────────── */
.alert-block-frame {
    border-radius: 6px;
    border-left: 4px solid @accent_color;
    border-top: 1px solid alpha(@borders, 0.4);
    border-right: 1px solid alpha(@borders, 0.4);
    border-bottom: 1px solid alpha(@borders, 0.4);
    padding: 8px 12px;
}

.alert-block-note {
    border-left-color: #1c71d8;
    background-color: alpha(#1c71d8, 0.08);
}

.alert-block-note .alert-title {
    color: #1557a8;
    font-weight: bold;
}

.alert-block-tip {
    border-left-color: #26a269;
    background-color: alpha(#26a269, 0.08);
}

.alert-block-tip .alert-title {
    color: #196f46;
    font-weight: bold;
}

.alert-block-important {
    border-left-color: #9141ac;
    background-color: alpha(#9141ac, 0.08);
}

.alert-block-important .alert-title {
    color: #702c88;
    font-weight: bold;
}

.alert-block-warning {
    border-left-color: #e5a50a;
    background-color: alpha(#e5a50a, 0.10);
}

.alert-block-warning .alert-title {
    color: #785300;
    font-weight: bold;
}

.alert-block-caution {
    border-left-color: #e01b24;
    background-color: alpha(#e01b24, 0.08);
}

.alert-block-caution .alert-title {
    color: #b01520;
    font-weight: bold;
}

/* ── Activity Card Rich Text Description ─────────────────────────────────── */
.activity-desc-preview {
    min-height: 2.2em;
    min-width: 11em;
}
textview.activity-card-desc,
textview.activity-card-desc text,
.activity-card-desc,
.activity-card-desc text {
    font-size: 0.84em;
    opacity: 0.75;
}

/* ── Dependency Analyzer Metric Cards ────────────────────────────────────── */
.card-metric-required .symbolic-icon,
.card-metric-required .metric-card-title,
.card-metric-required .metric-card-value,
.analyzer-icon-required {
    color: #b01520;
}

.card-metric-downloaded .symbolic-icon,
.card-metric-downloaded .metric-card-title,
.card-metric-downloaded .metric-card-value,
.analyzer-icon-downloaded {
    color: #785300;
}

.card-metric-optional .symbolic-icon,
.card-metric-optional .metric-card-title,
.card-metric-optional .metric-card-value,
.analyzer-icon-optional {
    color: #1557a8;
}

.card-metric-affected .symbolic-icon,
.card-metric-affected .metric-card-title,
.card-metric-affected .metric-card-value {
    color: #9a3f00;
}

.card-metric-conflicts .symbolic-icon,
.card-metric-conflicts .metric-card-title,
.card-metric-conflicts .metric-card-value,
.analyzer-icon-conflicts {
    color: #4a494d;
}

.card-metric-overrides .symbolic-icon,
.card-metric-overrides .metric-card-title,
.card-metric-overrides .metric-card-value,
.analyzer-icon-overrides {
    color: #702c88;
}

button.metric-card-button,
button.flat.metric-card-button,
button.flat.metric-card-button:hover,
button.flat.metric-card-button:active,
button.flat.metric-card-button:checked,
button.flat.metric-card-button:checked:hover,
button.flat.metric-card-button:checked:active {
    padding: 0;
    margin: 0;
    min-width: 0;
    min-height: 0;
    background: none;
    background-color: transparent;
    border: none;
    box-shadow: none;
    border-radius: 10px;
}

.metric-card-clickable {
    transition: all 120ms ease-in-out;
}

.metric-card-clickable:hover {
    background-color: alpha(@card_bg_color, 0.95);
    border-color: alpha(@accent_color, 0.4);
}

.metric-card-clickable.active-filter,
.metric-card-clickable.active-filter:hover {
    border: 2px solid @accent_color;
    background-color: alpha(@accent_bg_color, 0.12);
}

/* ── Sidebar Game Actions ─────────────────────────────────────────────────── */
.sidebar-launch-btn,
.sidebar-profile-btn {
    min-height: 32px;
}

/* ── Resizable Content Box ────────────────────────────────────────────────── */
.resizable-box-handle {
    min-height: 20px;
    border-top: 1px solid alpha(@borders, 0.5);
    background-color: alpha(@card_bg_color, 0.35);
    border-bottom-left-radius: 6px;
    border-bottom-right-radius: 6px;
    transition: background-color 120ms ease-in-out;
}

.resizable-box-handle:hover,
.resizable-box-handle:focus-visible,
.resizable-box-handle.resizing {
    background-color: alpha(@accent_bg_color, 0.14);
}

.resizable-box-grip {
    min-width: 32px;
    min-height: 3px;
    border-radius: 99px;
    background-color: alpha(@window_fg_color, 0.28);
    transition: background-color 120ms ease-in-out;
}

.resizable-box-handle:hover .resizable-box-grip,
.resizable-box-handle:focus-visible .resizable-box-grip,
.resizable-box-handle.resizing .resizable-box-grip {
    background-color: @accent_color;
}

/* Suppress stuck ScrolledWindow overshoot glow on the mod table while keeping
 * kinetic scrolling and undershoot indicators intact. */
scrolledwindow.mod-table-scroll > overshoot {
    background-image: none;
    box-shadow: none;
}

"""
)

_DARK_CSS = """
.status-pill-enabled,
.status-pill-resolved,
.status-pill.resolved,
label.status-pill.mod-status-enabled {
    background-color: alpha(#26a269, 0.2);
    color: #4cd495;
    border-color: alpha(#4cd495, 0.4);
}
.status-pill-disabled {
    background-color: alpha(#77767b, 0.25);
    color: #c0bfbc;
    border-color: alpha(#c0bfbc, 0.35);
}
.status-pill-downloaded {
    background-color: alpha(#302d36, 0.45);
    color: #b5b4b0;
    border-color: alpha(#b5b4b0, 0.3);
}
.status-pill-missing {
    background-color: alpha(#e01b24, 0.22);
    color: #ff858c;
    border-color: alpha(#ff858c, 0.45);
}
.status-pill-outdated,
.status-pill-warning,
.status-pill.warning,
label.status-pill.mod-status-warning {
    background-color: alpha(#e5a50a, 0.22);
    color: #f8e45c;
    border-color: alpha(#f8e45c, 0.45);
}
.status-pill-orphaned {
    background-color: alpha(#9141ac, 0.22);
    color: #e09ae1;
    border-color: alpha(#e09ae1, 0.45);
}
.status-pill-optional {
    background-color: alpha(#1c71d8, 0.22);
    color: #8abcf5;
    border-color: alpha(#8abcf5, 0.45);
}
.status-pill-ignored {
    background-color: alpha(#582870, 0.3);
    color: #d68de0;
    border-color: alpha(#d68de0, 0.4);
}

.activity-category-update {
    color: #8abcf5;
}
.activity-category-branch {
    color: #4cd495;
}
.activity-category-optional {
    color: #e09ae1;
}
.activity-category-demoted {
    color: #ffbe6f;
}
.activity-category-unavailable {
    color: #ff858c;
}

.filter-excluded label {
    color: #ff858c;
}

.log-alert-card {
    background-color: alpha(#e01b24, 0.18);
}

.log-alert-card label {
    color: #f6f5f4;
}

.accent-error {
    color: #ff858c;
}
.accent-warning {
    color: #f8e45c;
}
.fetch-timer-pill.paused {
    color: #f8e45c;
}

.badge-always-include {
    background-color: alpha(#26a269, 0.2);
    color: #4cd495;
    border-color: alpha(#4cd495, 0.4);
}
.badge-never-include {
    background-color: alpha(#e01b24, 0.2);
    color: #ff858c;
    border-color: alpha(#ff858c, 0.4);
}
.badge-save-prereq {
    background-color: alpha(#9141ac, 0.22);
    color: #e09ae1;
    border-color: alpha(#e09ae1, 0.4);
}

.alert-block-note .alert-title {
    color: #8abcf5;
}
.alert-block-tip .alert-title {
    color: #4cd495;
}
.alert-block-important .alert-title {
    color: #e09ae1;
}
.alert-block-warning .alert-title {
    color: #f8e45c;
}
.alert-block-caution .alert-title {
    color: #ff858c;
}

.card-metric-required .symbolic-icon,
.card-metric-required .metric-card-title,
.card-metric-required .metric-card-value,
.analyzer-icon-required {
    color: #ff858c;
}
.card-metric-downloaded .symbolic-icon,
.card-metric-downloaded .metric-card-title,
.card-metric-downloaded .metric-card-value,
.analyzer-icon-downloaded {
    color: #f8e45c;
}
.card-metric-optional .symbolic-icon,
.card-metric-optional .metric-card-title,
.card-metric-optional .metric-card-value,
.analyzer-icon-optional {
    color: #8abcf5;
}
.card-metric-affected .symbolic-icon,
.card-metric-affected .metric-card-title,
.card-metric-affected .metric-card-value {
    color: #ffbe6f;
}
.card-metric-conflicts .symbolic-icon,
.card-metric-conflicts .metric-card-title,
.card-metric-conflicts .metric-card-value,
.analyzer-icon-conflicts {
    color: #c0bfbc;
}
.card-metric-overrides .symbolic-icon,
.card-metric-overrides .metric-card-title,
.card-metric-overrides .metric-card-value,
.analyzer-icon-overrides {
    color: #e09ae1;
}
"""

_HIGH_CONTRAST_CSS = """
.status-pill,
.scoping-badge,
.tag-chip,
.fetch-timer-pill,
.metric-card,
button.activity-filter,
button.activity-download,
button.activity-read-more,
.log-alert-card,
.alert-block-frame,
.code-block-frame,
.markdown-table-frame {
    border-width: 1px;
    border-style: solid;
    border-color: alpha(@window_fg_color, 0.65);
}

textview.activity-card-desc,
textview.activity-card-desc text,
.activity-card-desc,
.activity-card-desc text {
    opacity: 1.0;
}

button.activity-filter:checked {
    background-color: alpha(@window_fg_color, 0.28);
    border-color: @window_fg_color;
}
.activity-filter-count,
.activity-category-archived {
    color: @window_fg_color;
}

.filter-pill-inactive {
    opacity: 0.75;
}

.card-studio-separator {
    opacity: 0.6;
}
"""


_css_display: Gdk.Display | None = None
_css_providers: dict[str, Gtk.CssProvider] = {}
_style_handler_ids: tuple[int, ...] = ()


def _add_css_provider(display: Gdk.Display, css: str, priority: int) -> Gtk.CssProvider:
    if _HAS_COLOR_VARIABLES:
        # New Adwaita themes resolve their roles through variables, including per-widget overrides.
        css = _NAMED_COLOR.sub(lambda match: f"var(--{match[1].replace('_', '-')})", css)
    provider = Gtk.CssProvider()
    if hasattr(provider, "load_from_string"):
        provider.load_from_string(css)
    else:
        provider.load_from_data(css.encode("utf-8"))
    Gtk.StyleContext.add_provider_for_display(display, provider, priority)
    return provider


def add_palette_provider(display: Gdk.Display, palette: InterfacePalette) -> Gtk.CssProvider:
    """Apply app colors to both modern Adwaita widgets and DMM's named-color styles."""
    colors = {
        "accent_bg_color": palette.accent_background,
        "accent_fg_color": palette.accent_text,
        "accent_color": palette.accent_foreground,
    }
    for role, light, dark in (
        ("destructive", "#b01520", "#ff858c"),
        ("error", "#b01520", "#ff858c"),
        ("warning", "#785300", "#f8e45c"),
        ("success", "#196f46", "#4cd495"),
    ):
        colors[f"{role}_color"] = palette.readable_foreground(dark if palette.dark else light)
    for role, background in (
        ("window", palette.window),
        ("view", palette.surface),
        ("card", palette.surface),
        ("headerbar", palette.sidebar),
        ("sidebar", palette.sidebar),
        ("secondary_sidebar", palette.sidebar),
        ("dialog", palette.window),
        ("popover", palette.surface),
    ):
        colors[f"{role}_bg_color"] = background
        colors[f"{role}_fg_color"] = palette.text
    for role in ("headerbar", "sidebar", "secondary_sidebar"):
        colors[f"{role}_backdrop_color"] = palette.window
    css = "\n".join(f"@define-color {name} {color};" for name, color in colors.items())
    if _HAS_COLOR_VARIABLES:
        variables = "\n".join(
            f"  --{name.replace('_', '-')}: {color};" for name, color in colors.items()
        )
        css += f"\n:root {{\n{variables}\n}}"
    css += """
    /* Keep selection distinguishable even where Adwaita uses a muted fill. */
    list > row:selected:not(:drop(active)),
    listview > row:selected:not(:drop(active)),
    columnview row:selected:not(:drop(active)),
    gridview > child:selected:not(:drop(active)) {
        box-shadow: inset 0 0 0 2px @accent_bg_color;
    }

    text selection, textview selection {
        background-color: @accent_bg_color;
        color: @accent_fg_color;
    }
    """
    return _add_css_provider(display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)


def _sync_theme_css(
    style_manager: Adw.StyleManager, _pspec: GObject.ParamSpec | None = None
) -> None:
    display = _css_display
    if display is None or display.is_closed():
        return

    # High contrast must win over the palette regardless of which setting changed last.
    priority = Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    for name, css, enabled, layer in (
        ("dark", _DARK_CSS, style_manager.get_dark(), priority + 1),
        ("high-contrast", _HIGH_CONTRAST_CSS, style_manager.get_high_contrast(), priority + 2),
    ):
        if enabled and name not in _css_providers:
            _css_providers[name] = _add_css_provider(display, css, layer)
        elif not enabled and name in _css_providers:
            Gtk.StyleContext.remove_provider_for_display(display, _css_providers.pop(name))


def apply_app_css() -> None:
    """Install application CSS and keep it in sync with the current appearance."""
    global _css_display, _style_handler_ids
    display = Gdk.Display.get_default()
    if display is None or display == _css_display:
        return

    style_manager = Adw.StyleManager.get_default()
    for handler_id in _style_handler_ids:
        style_manager.disconnect(handler_id)
    if _css_display is not None and not _css_display.is_closed():
        for provider in _css_providers.values():
            Gtk.StyleContext.remove_provider_for_display(_css_display, provider)
    _css_providers.clear()

    _css_providers["base"] = _add_css_provider(
        display, _BASE_CSS, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    _css_display = display
    _style_handler_ids = (
        style_manager.connect("notify::dark", _sync_theme_css),
        style_manager.connect("notify::high-contrast", _sync_theme_css),
    )
    _sync_theme_css(style_manager)
