"""Markdown (pinned issue + continuation comments) and standalone HTML renderers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from html import escape

from .models import (
    COMPAT_MAINTAINER_LABEL,
    COMPAT_VERIFIED_LABEL,
    CONTINUATION_MARKER_PREFIX,
    CONTINUATION_MARKER_SUFFIX,
    GAME_PLUGIN_LABEL,
    MATRIX_MARKER,
    CompatibilityMatrix,
    DiscussionReport,
    DockerGameResult,
    GameMatrixRow,
)

# GitHub enforces a 65,536-character hard limit on issue and comment bodies.
GITHUB_MAX_ISSUE_CHARS = 65_536
DEFAULT_MAX_ISSUE_CHARS = 60_000

_TABLE_HEADER = (
    "| Game | Docker CI (G / T / TS) | Open Issues | Community Verified | Maintainer Verified |"
)
_TABLE_ALIGN = "| :--- | :--- | :--- | :--- | :--- |"

_MD_SPECIAL_RE = re.compile(r"([\\`*_\[\]()!~#|])")
_BACKTICK_RUN_RE = re.compile(r"`+")


def _md_escape(text: str) -> str:
    """Escape text for safe embedding inside Markdown prose, italics, and table cells."""
    collapsed = " ".join((text or "").split())
    escaped = _MD_SPECIAL_RE.sub(r"\\\1", collapsed)
    return escaped.replace("<", "&lt;").replace(">", "&gt;")


def _md_code_span(text: str) -> str:
    """Wrap text in a CommonMark-safe inline code span that cannot break out or split table cells."""
    collapsed = " ".join((text or "").split()).replace("|", "\\|")
    if not collapsed:
        return "`—`"
    longest = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(collapsed)), default=0)
    fence = "`" * (longest + 1)
    needs_pad = collapsed.startswith("`") or collapsed.endswith("`")
    inner = f" {collapsed} " if needs_pad else collapsed
    return f"{fence}{inner}{fence}"


def _safe_url(url: str | None) -> str | None:
    if not url:
        return None
    stripped = url.strip()
    if not stripped.startswith(("https://", "http://")):
        return None
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in stripped):
        return None
    return stripped.replace("(", "%28").replace(")", "%29").replace("<", "%3C").replace(">", "%3E")


def _md_link(label: str, url: str | None) -> str:
    safe = _safe_url(url)
    if not safe:
        return label
    return f"[{label}]({safe})"


def _format_docker_token(
    prefix: str, status: str, failed_count: int = 0, xfail_count: int = 0
) -> str:
    if status == "pass":
        return f"`{prefix}: Pass`"
    if status == "fail":
        detail = f" ({failed_count})" if failed_count > 0 else ""
        return f"`{prefix}: Fail{detail}`"
    if status == "xfail":
        detail = f" ({xfail_count})" if xfail_count > 0 else ""
        return f"`{prefix}: XFail{detail}`"
    if status == "n/a":
        return f"`{prefix}: N/A`"
    return f"`{prefix}: —`"


def _format_docker_cell_md(docker: DockerGameResult | None) -> str:
    if docker is None:
        return "—"
    return " · ".join(
        (
            _format_docker_token(
                "G", docker.game_status, docker.game_failed_count, docker.game_xfail_count
            ),
            _format_docker_token("T", docker.tools_status, docker.tools_failed_count),
            _format_docker_token(
                "TS", docker.troubleshooting_status, docker.troubleshooting_failed_count
            ),
        )
    )


def _short_verdict(verdict: str) -> str:
    mapping = {
        "Pass": "Pass",
        "Fail": "Fail",
        "Not applicable": "N/A",
        "Not tested": "—",
    }
    return mapping.get(verdict, "—")


def _short_runtime(runtime: str) -> str:
    return "Native" if runtime == "Native Linux" else runtime


def _format_reports_cell_md(reports: Sequence[DiscussionReport]) -> str:
    if not reports:
        return "—"
    lines: list[str] = []
    for report in reports:
        rt = _md_escape(_short_runtime(report.runtime))
        g = _short_verdict(report.game_result)
        t = _short_verdict(report.tools_result)
        ts = _short_verdict(report.troubleshooting_result)
        ref = _md_link(f"#{report.number}", report.url)
        ver = _md_code_span(report.dmm_version)
        lines.append(f"**{rt}**: `G: {g}` · `T: {t}` · `TS: {ts}` ({ref}, {ver})")
    return "<br>".join(lines)


def _format_row_md(row: GameMatrixRow) -> str:
    game_cell = f"**{_md_escape(row.plugin.display_name)}**<br>{_md_code_span(row.plugin.domain)}"
    docker_cell = _format_docker_cell_md(row.docker)
    if row.open_issues:
        issues_cell = ", ".join(_md_link(f"#{i.number}", i.url) for i in row.open_issues)
    else:
        issues_cell = "—"
    comm_cell = _format_reports_cell_md(row.community_latest_by_runtime)
    maint_cell = _format_reports_cell_md(row.maintainer_latest_by_runtime)
    return f"| {game_cell} | {docker_cell} | {issues_cell} | {comm_cell} | {maint_cell} |"


def _render_header_md(matrix: CompatibilityMatrix) -> str:
    short_rev = matrix.revision[:7] if len(matrix.revision) >= 7 else matrix.revision
    safe_repo_url = _safe_url(matrix.repo_url)
    rev_url = (
        f"{safe_repo_url.rstrip('/')}/commit/{matrix.revision}"
        if safe_repo_url and matrix.revision
        else None
    )
    rev_code = _md_code_span(short_rev)
    rev_display = _md_link(rev_code, rev_url) if rev_url else rev_code

    links: list[str] = []
    if _safe_url(matrix.workflow_run_url):
        links.append(_md_link("Workflow run", matrix.workflow_run_url))
    if safe_repo_url:
        base = safe_repo_url.rstrip("/")
        links.append(_md_link("Supported Games Guide", f"{base}/wiki/Supported-Games"))
        links.append(
            _md_link(
                "Submit a Compatibility Report",
                f"{base}/discussions/new?category=compatibility-testing",
            )
        )

    s = matrix.summary
    docker_detail_parts: list[str] = []
    if s.docker_failed:
        docker_detail_parts.append(f"{s.docker_failed} failing")
    if s.docker_xfail_games:
        docker_detail_parts.append(f"{s.docker_xfail_games} xfail")
    docker_suffix = f" ({', '.join(docker_detail_parts)})" if docker_detail_parts else ""
    docker_cell = f"{s.docker_passed} / {s.docker_tested}{docker_suffix}"

    issue_detail_parts: list[str] = []
    if s.games_with_open_issues:
        issue_detail_parts.append(
            f"{s.games_with_open_issues} game" + ("s" if s.games_with_open_issues != 1 else "")
        )
    if s.unattributed_issue_count:
        issue_detail_parts.append(f"{s.unattributed_issue_count} multi-config/unattributed")
    issue_suffix = f" ({', '.join(issue_detail_parts)})" if issue_detail_parts else ""

    lines = [
        MATRIX_MARKER,
        "# Game Compatibility Matrix",
        "",
        f"- **Target release**: {_md_code_span(matrix.release_label)}",
        f"- **Analyzed revision**: {rev_display}",
        f"- **Refreshed at**: {_md_code_span(matrix.refreshed_at)}",
    ]
    if links:
        lines.append(f"- **Links**: {' · '.join(links)}")
    if matrix.partial_run:
        lines.append(
            "- **Notice**: Partial diagnostic run (`--games` filter active); "
            "not eligible for live issue publication."
        )

    lines.extend(
        [
            "",
            "## Summary",
            "",
            "| Supported Games | Docker CI Passing | Open Plugin Issues "
            "| Community Verified | Maintainer Verified |",
            "| ---: | ---: | ---: | ---: | ---: |",
            f"| {s.supported_games} | {docker_cell} | {s.open_issue_count}{issue_suffix} "
            f"| {s.community_verified_games} | {s.maintainer_verified_games} |",
            "",
            "> **Verification Legend**",
            "> - **Docker CI (`G` / `T` / `TS`)**: Automated offline container checks for "
            "**G**ame deployment/paths/transforms/undeploy, **T**ools discovery (`N/A` when a "
            "profile has no tool checks), and **T**rouble**S**hooting graph integrity. "
            "Does *not* launch real games.",
            f"> - **Community Verified**: Reviewed `Compatibility Testing` Discussions labeled "
            f"`{COMPAT_VERIFIED_LABEL}`.",
            f"> - **Maintainer Verified**: Reviewed `{COMPAT_VERIFIED_LABEL}` Discussions "
            f"authored by a maintainer or labeled `{COMPAT_MAINTAINER_LABEL}`.",
            "> - **Runtimes**: Native Linux and Proton results stay distinct whenever both "
            "exist or differ.",
            "> - **Status tokens**: `Pass`, `Fail`, `XFail`, `N/A`, `—` (not tested / none).",
            "",
            "## Bundled Game Profiles",
            "",
        ]
    )
    return "\n".join(lines) + "\n"


def _render_footer_lines(matrix: CompatibilityMatrix, *, use_details: bool = True) -> list[str]:
    lines: list[str] = []

    if matrix.unattributed_open_issues:
        lines.extend(
            [
                "",
                "## Multi-Config & Unattributed Open Issues",
                "",
                f"Open issues labeled `{GAME_PLUGIN_LABEL}` that affect multiple configurations "
                "or do not specify a bundled game domain:",
                "",
            ]
        )
        for issue in matrix.unattributed_open_issues:
            tag = " *(Multiple configs)*" if issue.multiple_configs else ""
            lines.append(
                f"- {_md_link(f'#{issue.number}', issue.url)} — *{_md_escape(issue.title)}*{tag}"
            )

    diag_items: list[str] = []
    for item in matrix.unmatched_discussions:
        domain_note = _md_code_span(item.raw_domain) if item.raw_domain else "*(empty)*"
        diag_items.append(
            f"- {_md_link(f'#{item.number}', item.url)} — {_md_escape(item.reason)} "
            f"(Game Domain: {domain_note})"
        )
    if matrix.summary.unreviewed_discussion_count > 0:
        count = matrix.summary.unreviewed_discussion_count
        noun = "discussion" if count == 1 else "discussions"
        diag_items.append(
            f"- {count} `Compatibility Testing` {noun} without `{COMPAT_VERIFIED_LABEL}` "
            "(pending maintainer review or distro-only)."
        )

    if diag_items:
        summary_bits: list[str] = []
        if matrix.unmatched_discussions:
            n = len(matrix.unmatched_discussions)
            summary_bits.append(f"{n} unmatched reviewed discussion" + ("s" if n != 1 else ""))
        if matrix.summary.unreviewed_discussion_count:
            summary_bits.append(f"{matrix.summary.unreviewed_discussion_count} unreviewed")
        if use_details:
            lines.extend(
                [
                    "",
                    "<details>",
                    f"<summary>Diagnostics ({', '.join(summary_bits)})</summary>",
                    "",
                    *diag_items,
                    "",
                    "</details>",
                ]
            )
        else:
            lines.extend(
                [
                    "",
                    f"## Diagnostics ({', '.join(summary_bits)})",
                    "",
                    *diag_items,
                ]
            )

    if _safe_url(matrix.artifact_url):
        lines.extend(
            [
                "",
                "---",
                "",
                _md_link(
                    "Download filterable HTML & JSON compatibility reports", matrix.artifact_url
                ),
            ]
        )

    return lines


def _render_footer_md(matrix: CompatibilityMatrix) -> str:
    lines = _render_footer_lines(matrix, use_details=True)
    return "\n".join(lines).rstrip() + "\n" if lines else ""


def _truncate_line_to_budget(line: str, limit: int) -> str:
    if len(line) <= limit:
        return line
    if limit <= 1:
        return line[: max(limit, 0)]
    return line[: limit - 1] + "…"


def render_matrix_markdown_chunks(
    matrix: CompatibilityMatrix,
    *,
    max_chars: int = DEFAULT_MAX_ISSUE_CHARS,
) -> tuple[str, list[str]]:
    """Render the pinned issue body plus optional overflow continuation comments.

    Strictly enforces ``len(chunk) <= max_chars`` for the main body and every
    continuation comment (default 60,000, safely under GitHub's 65,536 hard limit).
    """
    if max_chars <= 0 or max_chars > GITHUB_MAX_ISSUE_CHARS:
        raise ValueError(
            f"max_chars must be between 1 and {GITHUB_MAX_ISSUE_CHARS}, got {max_chars}."
        )

    header = _render_header_md(matrix)
    footer = _render_footer_md(matrix)
    table_intro = f"{_TABLE_HEADER}\n{_TABLE_ALIGN}\n"
    row_lines = [_format_row_md(row) + "\n" for row in matrix.rows]

    full_body = (header + table_intro + "".join(row_lines) + footer).rstrip() + "\n"
    if len(full_body) <= max_chars:
        return full_body, []

    table_continuation_notice = (
        "\n> *Table continues in the bot-maintained comment(s) below to stay within "
        "GitHub's issue body length limit.*\n"
    )
    footer_continuation_notice = (
        "\n> *Additional sections continue in the bot-maintained comment(s) below to stay "
        "within GitHub's issue body length limit.*\n"
    )
    notice_reserve = max(len(table_continuation_notice), len(footer_continuation_notice))
    main_budget = max_chars - notice_reserve
    current = header + table_intro
    if len(current) > main_budget:
        raise ValueError(
            f"Matrix header ({len(current)} chars) exceeds available budget ({main_budget} chars)."
        )

    idx = 0
    while idx < len(row_lines) and len(current) + len(row_lines[idx]) <= main_budget:
        current += row_lines[idx]
        idx += 1

    rows_spilled = idx < len(row_lines)
    notice = table_continuation_notice if rows_spilled else footer_continuation_notice
    main_body = (current + notice).rstrip() + "\n"

    comments: list[str] = []
    part_num = 2

    while idx < len(row_lines):
        part_header = (
            f"{CONTINUATION_MARKER_PREFIX}{part_num}{CONTINUATION_MARKER_SUFFIX}\n"
            f"## Bundled Game Profiles (Continued — Part {part_num})\n\n"
            f"{table_intro}"
        )
        if len(part_header) + len(row_lines[idx]) > max_chars:
            raise ValueError(
                f"Single matrix row ({len(row_lines[idx])} chars) exceeds chunk budget "
                f"({max_chars - len(part_header)} chars)."
            )
        chunk = part_header
        while idx < len(row_lines) and len(chunk) + len(row_lines[idx]) <= max_chars:
            chunk += row_lines[idx]
            idx += 1
        comments.append(chunk.rstrip() + "\n")
        part_num += 1

    if footer.strip():
        if comments and len(comments[-1]) + len(footer) <= max_chars:
            comments[-1] = (comments[-1].rstrip() + "\n" + footer).rstrip() + "\n"
        else:
            footer_marker = f"{CONTINUATION_MARKER_PREFIX}{part_num}{CONTINUATION_MARKER_SUFFIX}\n"
            single_footer = (footer_marker + footer.lstrip()).rstrip() + "\n"
            if len(single_footer) <= max_chars:
                comments.append(single_footer)
            else:
                # Split large footers line-by-line across continuation comments without
                # leaving unclosed <details> tags across comment boundaries.
                plain_footer_lines = _render_footer_lines(matrix, use_details=False)
                chunk = footer_marker
                for raw_line in plain_footer_lines:
                    candidate_line = raw_line + "\n"
                    if len(chunk) + len(candidate_line) > max_chars:
                        if chunk != footer_marker:
                            comments.append(chunk.rstrip() + "\n")
                            part_num += 1
                            footer_marker = (
                                f"{CONTINUATION_MARKER_PREFIX}{part_num}"
                                f"{CONTINUATION_MARKER_SUFFIX}\n"
                            )
                            chunk = footer_marker
                        line_budget = max_chars - len(chunk) - 1
                        if len(raw_line) > line_budget:
                            candidate_line = _truncate_line_to_budget(raw_line, line_budget) + "\n"
                    chunk += candidate_line
                if chunk.strip() and chunk != footer_marker:
                    comments.append(chunk.rstrip() + "\n")

    return main_body, comments


def render_matrix_markdown(matrix: CompatibilityMatrix) -> str:
    """Render the complete single-document Markdown matrix (for local/artifact export)."""
    header = _render_header_md(matrix)
    footer = _render_footer_md(matrix)
    table_intro = f"{_TABLE_HEADER}\n{_TABLE_ALIGN}\n"
    row_lines = [_format_row_md(row) + "\n" for row in matrix.rows]
    return (header + table_intro + "".join(row_lines) + footer).rstrip() + "\n"


def render_step_summary(
    matrix: CompatibilityMatrix,
    *,
    published_url: str | None = None,
    publish_failed: bool = False,
) -> str:
    """Render a compact Markdown summary for ``$GITHUB_STEP_SUMMARY``."""
    s = matrix.summary
    lines = [
        "## Game Compatibility Matrix Summary",
        "",
        f"- **Target release**: {_md_code_span(matrix.release_label)}",
        f"- **Revision**: {_md_code_span(matrix.revision[:7])}",
        f"- **Supported games**: {s.supported_games}",
        f"- **Docker CI**: {s.docker_passed}/{s.docker_tested} passing"
        + (f", {s.docker_failed} failing" if s.docker_failed else "")
        + (f", {s.docker_xfail_games} with xfails" if s.docker_xfail_games else ""),
        f"- **Open plugin issues**: {s.open_issue_count} "
        f"({s.games_with_open_issues} games, {s.unattributed_issue_count} multi-config/unattributed)",
        f"- **Community verified**: {s.community_verified_games}",
        f"- **Maintainer verified**: {s.maintainer_verified_games}",
    ]
    if published_url:
        lines.append(f"- **Pinned issue**: {_md_link(published_url, published_url)}")
    elif publish_failed:
        lines.append("- **Publication**: failed (see the publish step logs)")
    elif matrix.partial_run:
        lines.append("- **Publication**: skipped (partial `--games` diagnostic run)")
    else:
        lines.append("- **Publication**: dry run (`publish_issue=false`)")

    failing_rows = [r for r in matrix.rows if r.docker is not None and not r.docker.passed]
    if failing_rows:
        lines.extend(["", "### Docker Verification Failures", ""])
        for row in failing_rows:
            assert row.docker is not None
            failed_names = [c.name for c in row.docker.checks if not c.passed and not c.is_xfail]
            lines.append(
                f"- **{_md_escape(row.plugin.display_name)}** "
                f"({_md_code_span(row.plugin.domain)}): "
                + ", ".join(_md_code_span(name) for name in failed_names)
            )
    return "\n".join(lines).rstrip() + "\n"


def _html_link(label: str, url: str | None) -> str:
    safe = _safe_url(url)
    escaped_label = escape(label)
    if not safe:
        return escaped_label
    return (
        f'<a href="{escape(safe, quote=True)}" target="_blank" rel="noopener">{escaped_label}</a>'
    )


def _html_badge(label: str, status: str) -> str:
    cls = {
        "pass": "badge pass",
        "Pass": "badge pass",
        "fail": "badge fail",
        "Fail": "badge fail",
        "xfail": "badge warn",
        "n/a": "badge muted",
        "Not applicable": "badge muted",
    }.get(status, "badge muted")
    return f'<span class="{cls}">{escape(label)}</span>'


def _format_html_docker_label(
    prefix: str, status: str, failed_count: int = 0, xfail_count: int = 0
) -> str:
    if status == "n/a":
        return f"{prefix}: N/A"
    if status == "fail":
        detail = f" ({failed_count})" if failed_count else ""
        return f"{prefix}: FAIL{detail}"
    if status == "xfail":
        detail = f" ({xfail_count})" if xfail_count else ""
        return f"{prefix}: XFAIL{detail}"
    return f"{prefix}: {status.upper()}"


def _render_docker_cell_html(docker: DockerGameResult | None) -> str:
    if docker is None:
        return '<span class="muted">—</span>'

    g_label = _format_html_docker_label(
        "G", docker.game_status, docker.game_failed_count, docker.game_xfail_count
    )
    t_label = _format_html_docker_label("T", docker.tools_status, docker.tools_failed_count)
    ts_label = _format_html_docker_label(
        "TS", docker.troubleshooting_status, docker.troubleshooting_failed_count
    )
    badges = " ".join(
        (
            _html_badge(g_label, docker.game_status),
            _html_badge(t_label, docker.tools_status),
            _html_badge(ts_label, docker.troubleshooting_status),
        )
    )
    if not docker.checks:
        return badges

    items: list[str] = []
    for check in docker.checks:
        state = "XFAIL" if check.is_xfail else ("PASS" if check.passed else "FAIL")
        extra = ""
        if check.xfail_reason:
            extra = f" — {escape(check.xfail_reason)}"
        elif check.errors:
            extra = " — " + escape("; ".join(check.errors))
        items.append(
            f"<li><code>[{escape(state)}]</code> <strong>{escape(check.category)}</strong>: "
            f"{escape(check.name)}{extra}</li>"
        )
    summary_label = f"{docker.total_checks} checks"
    if docker.failed_count:
        summary_label += f", {docker.failed_count} failed"
    if docker.xfail_count:
        summary_label += f", {docker.xfail_count} xfail"
    return (
        f"<div>{badges}</div>"
        f'<details class="checks"><summary>{escape(summary_label)}</summary>'
        f"<ul>{''.join(items)}</ul></details>"
    )


def _render_reports_cell_html(reports: Sequence[DiscussionReport]) -> str:
    if not reports:
        return '<span class="muted">—</span>'
    blocks: list[str] = []
    for report in reports:
        badges = " ".join(
            (
                _html_badge(f"G: {_short_verdict(report.game_result)}", report.game_result),
                _html_badge(f"T: {_short_verdict(report.tools_result)}", report.tools_result),
                _html_badge(
                    f"TS: {_short_verdict(report.troubleshooting_result)}",
                    report.troubleshooting_result,
                ),
            )
        )
        link = _html_link(f"#{report.number}", report.url)
        blocks.append(
            f'<div class="report-line"><strong>{escape(_short_runtime(report.runtime))}</strong>: '
            f"{badges} ({link}, <code>{escape(report.dmm_version)}</code>)</div>"
        )
    return "".join(blocks)


def render_matrix_html(matrix: CompatibilityMatrix) -> str:
    """Render a standalone, zero-dependency, filterable HTML compatibility report."""
    s = matrix.summary
    row_html: list[str] = []
    for row in matrix.rows:
        docker_failed = row.docker is not None and not row.docker.passed
        has_issues = bool(row.open_issues)
        has_comm = bool(row.community_latest_by_runtime)
        has_maint = bool(row.maintainer_latest_by_runtime)
        runtimes = {
            r.runtime for r in (*row.community_latest_by_runtime, *row.maintainer_latest_by_runtime)
        }
        multi_runtime = len(runtimes) > 1
        flags = " ".join(
            flag
            for flag, enabled in (
                ("docker-fail", docker_failed),
                ("open-issues", has_issues),
                ("community", has_comm),
                ("maintainer", has_maint),
                ("unverified", not has_comm and not has_maint),
                ("multi-runtime", multi_runtime),
            )
            if enabled
        )
        issues_html = (
            ", ".join(_html_link(f"#{i.number}", i.url) for i in row.open_issues)
            if row.open_issues
            else '<span class="muted">—</span>'
        )
        row_html.append(
            f'<tr data-flags="{escape(flags, quote=True)}">'
            f"<td><strong>{escape(row.plugin.display_name)}</strong><br>"
            f"<code>{escape(row.plugin.domain)}</code></td>"
            f"<td>{_render_docker_cell_html(row.docker)}</td>"
            f"<td>{issues_html}</td>"
            f"<td>{_render_reports_cell_html(row.community_latest_by_runtime)}</td>"
            f"<td>{_render_reports_cell_html(row.maintainer_latest_by_runtime)}</td>"
            "</tr>"
        )

    unattributed_html = ""
    if matrix.unattributed_open_issues:
        items = "".join(
            f"<li>{_html_link(f'#{i.number}', i.url)} — {escape(i.title)}"
            + (" <em>(Multiple configs)</em>" if i.multiple_configs else "")
            + "</li>"
            for i in matrix.unattributed_open_issues
        )
        unattributed_html = f"<h2>Multi-Config &amp; Unattributed Open Issues</h2><ul>{items}</ul>"

    unmatched_html = ""
    if matrix.unmatched_discussions:
        items = "".join(
            f"<li>{_html_link(f'#{d.number}', d.url)} — {escape(d.reason)} "
            f"(Game Domain: <code>{escape(d.raw_domain or '(empty)')}</code>)</li>"
            for d in matrix.unmatched_discussions
        )
        unmatched_html = f"<h2>Unmatched Reviewed Discussions</h2><ul>{items}</ul>"

    title = f"DMM Game Compatibility Matrix — {matrix.release_label}"
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title>
<style>
:root{{color-scheme:light dark}}
body{{font:0.95rem/1.45 system-ui,sans-serif;margin:1.5rem 2rem;max-width:1440px}}
h1{{margin:0 0 .4rem}}
.meta{{color:GrayText;margin-bottom:1rem}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.75rem;margin:1rem 0}}
.card{{border:1px solid color-mix(in srgb,CanvasText 18%,transparent);border-radius:8px;padding:.75rem 1rem}}
.card .num{{font-size:1.5rem;font-weight:700}}
.card .lbl{{font-size:.82rem;color:GrayText}}
.controls{{display:flex;flex-wrap:wrap;gap:.5rem;align-items:center;margin:1rem 0}}
.controls input{{padding:.45rem .7rem;min-width:260px;font:inherit}}
.controls button{{padding:.4rem .75rem;border:1px solid color-mix(in srgb,CanvasText 25%,transparent);border-radius:6px;background:transparent;color:inherit;cursor:pointer;font:inherit}}
.controls button.active{{background:Highlight;color:HighlightText;border-color:Highlight}}
table{{width:100%;border-collapse:collapse;margin-top:.5rem}}
th,td{{text-align:left;vertical-align:top;padding:.55rem .65rem;border-bottom:1px solid color-mix(in srgb,CanvasText 15%,transparent);overflow-wrap:anywhere}}
thead{{position:sticky;top:0;background:Canvas;z-index:1}}
.badge{{display:inline-block;padding:.1rem .4rem;border-radius:4px;font-size:.8rem;font-family:ui-monospace,monospace;margin:.1rem .15rem .1rem 0}}
.badge.pass{{background:color-mix(in srgb,#2ea043 22%,transparent)}}
.badge.fail{{background:color-mix(in srgb,#f85149 28%,transparent);font-weight:600}}
.badge.warn{{background:color-mix(in srgb,#d29922 25%,transparent)}}
.badge.muted{{background:color-mix(in srgb,CanvasText 10%,transparent);color:GrayText}}
.muted{{color:GrayText}}
.report-line{{margin-bottom:.25rem}}
details.checks{{margin-top:.25rem;font-size:.84rem}}
details.checks ul{{margin:.35rem 0 0 1.1rem;padding:0}}
#shown-count{{margin-left:auto;color:GrayText;font-size:.88rem}}
</style>
<h1>{escape(title)}</h1>
<div class="meta">
  Revision <code>{escape(matrix.revision[:7])}</code> · Refreshed <code>{escape(matrix.refreshed_at)}</code>
</div>
<div class="cards">
  <div class="card"><div class="num">{s.supported_games}</div><div class="lbl">Supported Games</div></div>
  <div class="card"><div class="num">{s.docker_passed}/{s.docker_tested}</div><div class="lbl">Docker CI Passing ({s.docker_failed} failed)</div></div>
  <div class="card"><div class="num">{s.open_issue_count}</div><div class="lbl">Open Plugin Issues ({s.games_with_open_issues} games)</div></div>
  <div class="card"><div class="num">{s.community_verified_games}</div><div class="lbl">Community Verified</div></div>
  <div class="card"><div class="num">{s.maintainer_verified_games}</div><div class="lbl">Maintainer Verified</div></div>
</div>
<div class="controls">
  <input id="search" type="search" placeholder="Filter by game, domain, issue, runtime, or check...">
  <button type="button" class="active" data-filter="all">All</button>
  <button type="button" data-filter="docker-fail">Docker Failed</button>
  <button type="button" data-filter="open-issues">Has Open Issues</button>
  <button type="button" data-filter="community">Community Verified</button>
  <button type="button" data-filter="maintainer">Maintainer Verified</button>
  <button type="button" data-filter="unverified">Not Human-Verified</button>
  <button type="button" data-filter="multi-runtime">Multi-Runtime</button>
  <span id="shown-count"></span>
</div>
<table>
  <thead>
    <tr>
      <th>Game</th>
      <th>Docker CI (G / T / TS)</th>
      <th>Open Issues</th>
      <th>Community Verified</th>
      <th>Maintainer Verified</th>
    </tr>
  </thead>
  <tbody>{"".join(row_html)}</tbody>
</table>
{unattributed_html}
{unmatched_html}
<script>
(() => {{
  const input = document.getElementById('search');
  const buttons = Array.from(document.querySelectorAll('.controls button'));
  const rows = Array.from(document.querySelectorAll('tbody tr'));
  const counter = document.getElementById('shown-count');
  let activeFilter = 'all';

  function apply() {{
    const q = input.value.trim().toLowerCase();
    let shown = 0;
    for (const row of rows) {{
      const flags = (row.dataset.flags || '').split(' ');
      const filterOk = activeFilter === 'all' || flags.includes(activeFilter);
      const textOk = !q || row.textContent.toLowerCase().includes(q);
      const visible = filterOk && textOk;
      row.hidden = !visible;
      if (visible) shown += 1;
    }}
    counter.textContent = `Showing ${{shown}} of ${{rows.length}} games`;
  }}

  input.addEventListener('input', apply);
  for (const btn of buttons) {{
    btn.addEventListener('click', () => {{
      activeFilter = btn.dataset.filter;
      for (const other of buttons) other.classList.toggle('active', other === btn);
      apply();
    }});
  }}
  apply();
}})();
</script>
</html>
"""
