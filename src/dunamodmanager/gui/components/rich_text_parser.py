"""BBCode, HTML, and Markdown parser for rich text spans and plain-text summaries."""

import html
import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk


@dataclass
class TableData:
    """Parsed tabular data representing headers, rows, and alignments."""

    headers: list[str]
    rows: list[list[str]]
    alignments: list[Gtk.Align] = field(default_factory=list)


@dataclass
class AlertData:
    """Parsed alert/callout block metadata."""

    alert_type: str  # NOTE, TIP, IMPORTANT, WARNING, CAUTION
    title: str
    content: str
    markdown: bool = False


@dataclass
class FormattedSpan:
    """A text span with associated style tags and optional hyperlink URL."""

    text: str
    tags: set[str] = field(default_factory=set)
    url: str | None = None
    title: str | None = None
    table_data: TableData | None = None
    alert_data: AlertData | None = None
    image_path: Path | None = None


class RichTextParser:
    """Parses text containing BBCode, basic HTML, and Markdown into FormattedSpans."""

    _RE_TRAILING_BR = re.compile(r"<br\s*/?>\s*$", re.IGNORECASE)
    _RE_HR = re.compile(r"(<hr\s*/?>|\[hr\]|\[line\])", re.IGNORECASE)
    _RE_P_OPEN = re.compile(r"<p>", re.IGNORECASE)
    _RE_P_CLOSE = re.compile(r"</p>", re.IGNORECASE)
    _RE_LIST_TAGS = re.compile(r"\[/?list(?:=[^\]]*)?\]|</?ul>|</?ol>", re.IGNORECASE)
    _RE_LIST_ITEM = re.compile(r"(\[\*\]|<li>)", re.IGNORECASE)
    _RE_LIST_ITEM_END = re.compile(r"</li>", re.IGNORECASE)
    _RE_BLOCK_BOUNDARY = re.compile(
        r"^\s*\[/?(?:quote|code|pre|spoiler|list|table)[^\]]*\]\s*$", re.IGNORECASE
    )
    _RE_STACKED_OPEN_INLINE_TAGS = re.compile(
        r"((?:\[(?:b|i|u|s|strike|sub|sup)(?:[= \t][^\[\]\n]*)?\])+)((?:[ \t]*\n)+)?",
        re.IGNORECASE,
    )
    _RE_STACKED_CLOSE_INLINE_TAGS = re.compile(
        r"((?:\n[ \t]*)+)((?:\[/(?:b|i|u|s|strike|sub|sup)\])+)?",
        re.IGNORECASE,
    )
    _RE_LIST_LINE = re.compile(r"^(\s*)([-*+]|\d+\.)\s+(.+)$")
    _RE_MARKDOWN_BLOCK_START = re.compile(
        r"^(?:[#>]|```|(?:-{3,}|\*{3,}|_{3,}|={3,})$|"
        r"\[(?:!|/?(?:quote|qoute|code|pre|spoiler|heading|h[1-6])\b)|"
        r"<!--|</?(?:blockquote|pre|h[1-6])\b|!\[)",
        re.IGNORECASE,
    )

    _RE_CODE_BLOCK = re.compile(
        r"```([a-zA-Z0-9_-]*)\n(.*?)```|"
        r"\[code\](.*?)\[/code\]|"
        r"<pre><code>(.*?)</code></pre>|"
        r"<pre>(.*?)</pre>",
        re.DOTALL | re.IGNORECASE,
    )

    _RE_QUOTE_BLOCK = re.compile(
        r"\[(?:quote|qoute)(?:=([^\]]+))?\](.*?)\[/(?:quote|qoute)\]|"
        r"<blockquote>(.*?)</blockquote>",
        re.DOTALL | re.IGNORECASE,
    )

    _RE_HEADING_TAG = re.compile(
        r"\[(heading|h[1-6])\](.*?)\[/\1\]|<h([1-6])[^>]*>(.*?)</h\3>",
        re.DOTALL | re.IGNORECASE,
    )

    _KNOWN_INLINE_TAGS: dict[str, str] = {
        "b": "bold",
        "strong": "bold",
        "i": "italic",
        "em": "italic",
        "u": "underline",
        "s": "strike",
        "strike": "strike",
        "del": "strike",
        "center": "center",
        "left": "left",
        "right": "right",
        "justify": "justify",
        "code": "code_inline",
        "sub": "sub",
        "sup": "sup",
        "mark": "highlight",
        "highlight": "highlight",
    }

    _DISCARD_TAGS: set[str] = {
        "color",
        "size",
        "font",
        "p",
        "div",
        "span",
        "spoiler",
    }

    _INLINE_PATTERN = re.compile(
        # Linked markdown image: [![alt](image_url)](target_url)
        r"(\[!\[(?P<md_linked_img_alt>[^\]]*)\]\((?P<md_linked_img_url>[^\s\)]+)\)\]\((?P<md_linked_target_url>[^\s\)]+)\))|"
        # Markdown image: ![alt](url)
        r"(!\[(?P<md_img_alt>[^\]]*)\]\((?P<md_img_url>[^\s\)]+)\))|"
        # Image tags: [img]url[/img] or <img src="url">
        r"(\[img[^\]]*\](?P<bb_img_url>[^\[]+)\[/img\])|"
        r"(<img\s+[^>]*src=[\"'](?P<html_img_url>[^\"']+)[\"'][^>]*>)|"
        # YouTube embeds: [youtube]id[/youtube]
        r"(\[youtube\](?P<bb_yt_id>[^\[]+)\[/youtube\])|"
        # Markdown link: [text](url)
        r"(\[(?P<md_link_text>[^\]]+)\]\((?P<md_link_url>[^\s\)]+)\))|"
        # BBCode link with target: [url=https://...]
        r"(\[url=(?P<bb_url_open>[^\]]+)\])|"
        # BBCode raw link open: [url]
        r"(\[url\])|"
        # BBCode link close: [/url]
        r"(\[/url\])|"
        # HTML link open: <a href="...">
        r"(<a\s+[^>]*href=[\"'](?P<html_url_open>[^\"']+)[\"'][^>]*>)|"
        # HTML link close: </a>
        r"(</a>)|"
        # Markdown bold: **text** or __text__
        r"(\*\*(?P<md_bold>(?!\s|\*|\])[^*\n]*?(?<!\s|\*|\[))\*\*)|"
        r"(__+(?P<md_bold2>(?!\s|_|\])[^_\n]*?(?<!\s|_|\[))__+)|"
        # Markdown italic: *text* or _text_
        r"(\*(?P<md_italic>(?!\s|\*|\])[^*\n]*?(?<!\s|\*|\[))\*)|"
        r"(\b_(?P<md_italic2>(?!\s|_|\])[^_\n]*?(?<!\s|_|\[))_\b)|"
        # Markdown strike: ~~text~~
        r"(~~(?P<md_strike>(?!\s|~|\])[^~\n]*?(?<!\s|~|\[))~~)|"
        # Markdown highlight: ==text==
        r"(==(?P<md_highlight>(?!\s|=|\])[^=\n]*?(?<!\s|=|\[))==)|"
        # Subscript: ~text~ (excluding ~~strike~~)
        r"(~(?P<md_sub>(?!\s|~|\])[^~\n]*?(?<!\s|~|\[))~)|"
        # Superscript: ^text^
        r"(\^(?P<md_sup>(?!\s|\^|\])[^\^\n]*?(?<!\s|\^|\[))\^)|"
        # Inline code
        r"(`(?P<md_code>[^`\n]+)`)|"
        r"(<code>(?P<html_code>[^<\n]+)</code>)|"
        r"(\[code\](?P<bb_code_inline>[^\]\n]+)\[/code\])|"
        # BBCode inline spoiler: [spoiler]...[/spoiler] or [spoiler=Title]...[/spoiler]
        r"(\[spoiler(?:=(?P<bb_spoiler_title>[^\]]*))?\](?P<bb_spoiler_text>.*?)\[/spoiler\])|"
        # Raw HTTP/HTTPS URL
        r"(?P<raw_url>https?://[^\s<>'\"\)\]]+)|"
        # BBCode formatting open tag: [tag] or [tag=attr]
        r"(\[(?P<bb_open>[a-zA-Z0-9*_-]+)(?:=[^\]]*)?\])|"
        # BBCode close tag: [/tag]
        r"(\[/(?P<bb_close>[a-zA-Z0-9*_-]+)\])|"
        # HTML open tag: <tag>
        r"(<(?P<html_open>[a-zA-Z0-9]+)[^>]*>)|"
        # HTML close tag: </tag>
        r"(</(?P<html_close>[a-zA-Z0-9]+)>)",
        re.DOTALL | re.IGNORECASE,
    )

    def __init__(
        self,
        render_local_images: bool = False,
        base_dir: Path | None = None,
    ) -> None:
        self.render_local_images = render_local_images
        self.base_dir = base_dir
        self._cached_base_dir: Path | None = None
        self._allowed_roots: list[Path] = []

    def _get_allowed_roots(self) -> list[Path]:
        if self.base_dir is None:
            return []
        if self.base_dir != self._cached_base_dir:
            self._cached_base_dir = self.base_dir
            self._allowed_roots = [self.base_dir.resolve(), self.base_dir.parent.resolve()]
        return self._allowed_roots

    def normalize(self, text: str, *, markdown: bool = False) -> str:
        """Pre-normalize line breaks, paragraphs, lists, tables, and rules."""
        if not text:
            return ""
        s = html.unescape(text.replace("\x00", "\ufffd"))
        s = (
            s.replace("\x00", "\ufffd")
            .replace("\xa0", " ")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )

        # Normalize BBCode tables to markdown pipe tables
        def _normalize_bb_table(m: re.Match[str]) -> str:
            body = m.group(1)
            rows: list[list[str]] = []
            for tr in re.finditer(r"\[tr\](.*?)\[/tr\]", body, re.DOTALL | re.IGNORECASE):
                cells = [
                    c.group(1).strip()
                    for c in re.finditer(
                        r"\[t[hd]\](.*?)\[/t[hd]\]", tr.group(1), re.DOTALL | re.IGNORECASE
                    )
                ]
                if cells:
                    rows.append(cells)
            if not rows:
                return ""
            max_cols = max(len(r) for r in rows)
            res_lines = []
            header = rows[0] + [""] * (max_cols - len(rows[0]))
            res_lines.append("| " + " | ".join(header) + " |")
            res_lines.append("| " + " | ".join(["---"] * max_cols) + " |")
            for r in rows[1:]:
                padded = r + [""] * (max_cols - len(r))
                res_lines.append("| " + " | ".join(padded) + " |")
            return "\n\n" + "\n".join(res_lines) + "\n\n"

        s = re.sub(
            r"\[table\](.*?)\[/table\]", _normalize_bb_table, s, flags=re.DOTALL | re.IGNORECASE
        )

        # Normalize HTML tables to markdown pipe tables
        def _normalize_html_table(m: re.Match[str]) -> str:
            body = m.group(1)
            rows: list[list[str]] = []
            for tr in re.finditer(r"<tr\b[^>]*>(.*?)</tr>", body, re.DOTALL | re.IGNORECASE):
                cells = [
                    re.sub(r"<[^>]+>", "", c.group(1)).strip()
                    for c in re.finditer(
                        r"<t[hd]\b[^>]*>(.*?)</t[hd]>", tr.group(1), re.DOTALL | re.IGNORECASE
                    )
                ]
                if cells:
                    rows.append(cells)
            if not rows:
                return ""
            max_cols = max(len(r) for r in rows)
            res_lines = []
            header = rows[0] + [""] * (max_cols - len(rows[0]))
            res_lines.append("| " + " | ".join(header) + " |")
            res_lines.append("| " + " | ".join(["---"] * max_cols) + " |")
            for r in rows[1:]:
                padded = r + [""] * (max_cols - len(r))
                res_lines.append("| " + " | ".join(padded) + " |")
            return "\n\n" + "\n".join(res_lines) + "\n\n"

        s = re.sub(
            r"<table\b[^>]*>(.*?)</table>",
            _normalize_html_table,
            s,
            flags=re.DOTALL | re.IGNORECASE,
        )

        # Let inline parsing handle HTML breaks in Markdown, including within blockquotes.
        if not markdown:
            s = re.sub(r"\n?<br\s*/?>\n?", "\n", s, flags=re.IGNORECASE)
        s = re.sub(r"\[/\*\]", "", s)
        s = re.sub(r"\[/?(?:color|size|font)[^\]]*\]", "", s, flags=re.IGNORECASE)

        # Normalize common typo [qoute] to [quote]
        s = re.sub(r"\[qoute(=[^\]]*)?\]", r"[quote\1]", s, flags=re.IGNORECASE)
        s = re.sub(r"\[/qoute\]", r"[/quote]", s, flags=re.IGNORECASE)

        # Unwrap code blocks nested directly in quote blocks
        s = re.sub(
            r"\[quote(?:=[^\[\]\n]*)?\]\s*(\[code\].*?\[/code\])\s*\[/quote\]",
            r"\1",
            s,
            flags=re.DOTALL | re.IGNORECASE,
        )

        # Pull newlines outside stacked opening and closing inline formatting tags
        s = self._RE_STACKED_OPEN_INLINE_TAGS.sub(
            lambda m: f"\n{m.group(1)}" if m.group(2) else m.group(0),
            s,
        )
        s = self._RE_STACKED_CLOSE_INLINE_TAGS.sub(
            lambda m: f"{m.group(2)}\n" if m.group(2) else m.group(0),
            s,
        )

        # Ensure block-level BBCode tags reside on clean line boundaries
        s = re.sub(
            r"(\[/?(?:quote|code|pre|spoiler|list)[^\]]*\])",
            r"\n\1\n",
            s,
            flags=re.IGNORECASE,
        )

        # Split multi-line inline formatting tags across newlines so lines parse cleanly
        for tag in ("b", "i", "u", "s", "strike", "em", "strong"):
            pattern_bb = rf"\[({tag})\](.*?)\[/\1\]"

            def _split_bb(m: re.Match[str]) -> str:
                t = m.group(1)
                content = m.group(2)
                if "\n" in content:
                    lines = content.split("\n")
                    return "\n".join(
                        f"[{t}]{line}[/{t}]" if line.strip() else line for line in lines
                    )
                return m.group(0)

            s = re.sub(pattern_bb, _split_bb, s, flags=re.DOTALL | re.IGNORECASE)

            pattern_html = rf"<({tag})>(.*?)</\1>"

            def _split_html(m: re.Match[str]) -> str:
                t = m.group(1)
                content = m.group(2)
                if "\n" in content:
                    lines = content.split("\n")
                    return "\n".join(
                        f"<{t}>{line}</{t}>" if line.strip() else line for line in lines
                    )
                return m.group(0)

            s = re.sub(pattern_html, _split_html, s, flags=re.DOTALL | re.IGNORECASE)

        # Split multi-line [url=...]...[/url] and [url]...[/url] across newlines
        pattern_url = r"\[(url(?:=[^\]]+)?)\](.*?)\[/url\]"

        def _split_url(m: re.Match[str]) -> str:
            open_tag = m.group(1)
            content = m.group(2)
            if "\n" in content:
                lines = content.split("\n")
                return "\n".join(
                    f"[{open_tag}]{line}[/url]" if line.strip() else line for line in lines
                )
            return m.group(0)

        s = re.sub(pattern_url, _split_url, s, flags=re.DOTALL | re.IGNORECASE)

        pattern_html_a = r"(<a\s+[^>]*href=[\"'][^\"']+[\"'][^>]*>)(.*?)(</a>)"

        def _split_html_a(m: re.Match[str]) -> str:
            open_tag = m.group(1)
            content = m.group(2)
            close_tag = m.group(3)
            if "\n" in content:
                lines = content.split("\n")
                return "\n".join(
                    f"{open_tag}{line}{close_tag}" if line.strip() else line for line in lines
                )
            return m.group(0)

        s = re.sub(pattern_html_a, _split_html_a, s, flags=re.DOTALL | re.IGNORECASE)

        # Alignment tags (center, right, left, justify): split across lines,
        # but NEVER wrap block-level boundary tags like [quote], [/quote], [code]
        for tag in ("center", "right", "left", "justify"):
            pattern_align_bb = rf"\[({tag})\](.*?)\[/\1\]"

            def _split_align_bb(m: re.Match[str]) -> str:
                t = m.group(1)
                content = m.group(2)
                if "\n" in content:
                    lines = content.split("\n")
                    res: list[str] = []
                    for line in lines:
                        if not line.strip() or self._RE_BLOCK_BOUNDARY.match(line):
                            res.append(line)
                        else:
                            res.append(f"[{t}]{line}[/{t}]")
                    return "\n".join(res)
                return m.group(0)

            s = re.sub(pattern_align_bb, _split_align_bb, s, flags=re.DOTALL | re.IGNORECASE)

            pattern_align_html = rf"<({tag})>(.*?)</\1>"

            def _split_align_html(m: re.Match[str]) -> str:
                t = m.group(1)
                content = m.group(2)
                if "\n" in content:
                    lines = content.split("\n")
                    res: list[str] = []
                    for line in lines:
                        if not line.strip() or self._RE_BLOCK_BOUNDARY.match(line):
                            res.append(line)
                        else:
                            res.append(f"<{t}>{line}</{t}>")
                    return "\n".join(res)
                return m.group(0)

            s = re.sub(pattern_align_html, _split_align_html, s, flags=re.DOTALL | re.IGNORECASE)

        for _ in range(3):
            # Unwrap block boundary tags enclosed in inline formatting tags
            s = re.sub(
                r"\[(b|i|u|s|strike|em|strong|center|left|right|justify)\]\s*(\[/?(?:quote|qoute|code|spoiler|list)[^\]]*\])\s*\[/\1\]",
                r"\2",
                s,
                flags=re.IGNORECASE,
            )
            s = re.sub(
                r"\[(center|left|right|justify|b|i|u|s|strike|sub|sup|quote|code|heading|h[1-6]|spoiler|list|\*)(?:=[^\[\]\n]*)?\]\s*\[/\1\]",
                "",
                s,
                flags=re.IGNORECASE,
            )

        # Normalize basic inline LaTeX math macros
        def _normalize_latex(m: re.Match[str]) -> str:
            expr = m.group(1).strip()
            expr = re.sub(r"\\rightarrow\b", "→", expr)
            expr = re.sub(r"\\leftarrow\b", "←", expr)
            expr = re.sub(r"\\Rightarrow\b", "⇒", expr)
            expr = re.sub(r"\\Leftarrow\b", "⇐", expr)
            expr = re.sub(r"\\le(?:q)?\b", "≤", expr)
            expr = re.sub(r"\\ge(?:q)?\b", "≥", expr)
            expr = re.sub(r"\\ne(?:q)?\b", "≠", expr)
            expr = re.sub(r"\\approx\b", "≈", expr)
            expr = re.sub(r"\\times\b", "×", expr)
            expr = re.sub(r"\\cup\b", "∪", expr)
            expr = re.sub(r"\\cap\b", "∩", expr)
            expr = re.sub(r"\\in\b", "∈", expr)
            expr = re.sub(r"\\subset\b", "⊂", expr)
            expr = re.sub(r"\\subseteq\b", "⊆", expr)
            expr = re.sub(r"\\log\b", "log", expr)
            expr = re.sub(r"\\ln\b", "ln", expr)
            expr = re.sub(r"\\text\{([^}]+)\}", r"\1", expr)
            expr = re.sub(r"\\mathbf\{([^}]+)\}", r"\1", expr)
            expr = re.sub(r"\\mathit\{([^}]+)\}", r"\1", expr)
            expr = re.sub(r"\\([a-zA-Z]+)", r"\1", expr)
            return expr

        s = re.sub(r"\$([^$\n]*\\[^$\n]*)\$", _normalize_latex, s)

        s = self._RE_HR.sub("\n---\n", s)
        s = re.sub(r"</p\b[^>]*>\s*<p\b[^>]*>", "\n\n", s, flags=re.IGNORECASE)
        s = re.sub(r"<p\b[^>]*>", "\n\n", s, flags=re.IGNORECASE)
        s = re.sub(r"</p\b[^>]*>", "\n\n" if markdown else "\n", s, flags=re.IGNORECASE)
        s = self._RE_LIST_ITEM.sub("\n- ", s)
        s = self._RE_LIST_ITEM_END.sub("", s)
        s = self._RE_LIST_TAGS.sub("\n", s)
        s = re.sub(r"</?(?:div|span|font)\b[^>]*>", "", s, flags=re.IGNORECASE)
        s = re.sub(r"^[ \t]+$", "", s, flags=re.MULTILINE)
        s = re.sub(r"\n{3,}", "\n\n", s)
        return s.strip("\n")

    def parse_inline(
        self,
        text: str,
        base_tags: set[str] | None = None,
        base_url: str | None = None,
    ) -> list[FormattedSpan]:
        """Browser-style token stream parser with active formatting stack."""
        tag_stack: list[str] = list(base_tags or [])
        url_stack: list[str] = [base_url] if base_url else []
        raw_url_capture: bool = False
        raw_url_buffer: list[str] = []

        spans: list[FormattedSpan] = []
        last_idx = 0

        def cur_tags() -> set[str]:
            t = set(tag_stack)
            if url_stack:
                t.add("link")
            return t

        def cur_url() -> str | None:
            return url_stack[-1] if url_stack else None

        def emit_text(t: str) -> None:
            if not t:
                return
            if raw_url_capture:
                raw_url_buffer.append(t)
                return
            spans.append(FormattedSpan(t, cur_tags(), cur_url()))

        def emit_badge(label: str, tags: set[str], url: str | None, next_pos: int) -> None:
            if spans and spans[-1].text and not spans[-1].text[-1].isspace():
                spans.append(FormattedSpan(" ", cur_tags(), cur_url()))
            spans.append(FormattedSpan(label, tags, url))
            if next_pos < len(text) and text[next_pos].isalnum():
                spans.append(FormattedSpan(" ", cur_tags(), cur_url()))

        for m in self._INLINE_PATTERN.finditer(text):
            start, end = m.span()
            if start > last_idx:
                emit_text(text[last_idx:start])

            d = m.groupdict()

            if d.get("md_linked_target_url") is not None:
                cleaned_target = d["md_linked_target_url"].strip()
                cleaned_img = (d.get("md_linked_img_url") or "").strip()
                alt_txt = (d.get("md_linked_img_alt") or "").strip()
                if self.render_local_images and self.base_dir is not None:
                    is_remote = bool(
                        re.match(r"^(?:https?://|//|data:)", cleaned_img, re.IGNORECASE)
                    )
                    if not is_remote:
                        img_path = (self.base_dir / cleaned_img).resolve()
                        allowed_roots = self._get_allowed_roots()
                        if (
                            any(img_path.is_relative_to(root) for root in allowed_roots)
                            and img_path.is_file()
                        ):
                            spans.append(
                                FormattedSpan(
                                    text=alt_txt,
                                    tags=cur_tags() | {"image_block", "link"},
                                    url=cleaned_target,
                                    title=alt_txt,
                                    image_path=img_path,
                                )
                            )
                        else:
                            label = f"[{alt_txt or 'Image not found'}]"
                            emit_badge(label, cur_tags() | {"muted"}, None, end)
                    else:
                        label = f"[{alt_txt} ↗]" if alt_txt else "[Link ↗]"
                        emit_badge(label, cur_tags() | {"link"}, cleaned_target, end)
                else:
                    label = f"[{alt_txt} ↗]" if alt_txt else "[Link ↗]"
                    emit_badge(label, cur_tags() | {"link"}, cleaned_target, end)
            elif d.get("bb_img_url") is not None or d.get("html_img_url") is not None:
                raw_img = d.get("bb_img_url") or d.get("html_img_url") or ""
                cleaned_url = raw_img.strip()
                target = cur_url() or cleaned_url
                emit_badge("[View Image ↗]", cur_tags() | {"link"}, target, end)
            elif d.get("md_img_url") is not None:
                cleaned_url = d["md_img_url"].strip()
                alt_txt = (d.get("md_img_alt") or "").strip()
                target = cur_url() or cleaned_url
                if self.render_local_images and self.base_dir is not None:
                    is_remote = bool(
                        re.match(r"^(?:https?://|//|data:)", cleaned_url, re.IGNORECASE)
                    )
                    if not is_remote:
                        img_path = (self.base_dir / cleaned_url).resolve()
                        allowed_roots = self._get_allowed_roots()
                        if (
                            any(img_path.is_relative_to(root) for root in allowed_roots)
                            and img_path.is_file()
                        ):
                            spans.append(
                                FormattedSpan(
                                    text=alt_txt,
                                    tags=cur_tags() | {"image_block"},
                                    url=cur_url(),
                                    title=alt_txt,
                                    image_path=img_path,
                                )
                            )
                        else:
                            label = f"[{alt_txt or 'Image not found'}]"
                            emit_badge(label, cur_tags() | {"muted"}, None, end)
                    else:
                        label = f"[{alt_txt} ↗]" if alt_txt else "[View Image ↗]"
                        emit_badge(label, cur_tags() | {"link"}, target, end)
                else:
                    label = f"[{alt_txt} ↗]" if alt_txt else "[View Image ↗]"
                    emit_badge(label, cur_tags() | {"link"}, target, end)
            elif d.get("bb_yt_id") is not None:
                yt_id = d["bb_yt_id"].strip()
                yt_url = f"https://www.youtube.com/watch?v={yt_id}"
                emit_badge("[Watch on YouTube ↗]", cur_tags() | {"link"}, yt_url, end)
            elif d.get("md_link_text") is not None:
                spans.append(
                    FormattedSpan(
                        d["md_link_text"],
                        cur_tags() | {"link"},
                        d["md_link_url"].strip(),
                    )
                )
            elif d.get("md_bold") is not None or d.get("md_bold2") is not None:
                b_txt = d.get("md_bold") or d.get("md_bold2") or ""
                spans.extend(self.parse_inline(b_txt, cur_tags() | {"bold"}, cur_url()))
            elif d.get("md_italic") is not None or d.get("md_italic2") is not None:
                i_txt = d.get("md_italic") or d.get("md_italic2") or ""
                spans.extend(self.parse_inline(i_txt, cur_tags() | {"italic"}, cur_url()))
            elif d.get("md_strike") is not None:
                spans.extend(self.parse_inline(d["md_strike"], cur_tags() | {"strike"}, cur_url()))
            elif d.get("md_highlight") is not None:
                spans.extend(
                    self.parse_inline(d["md_highlight"], cur_tags() | {"highlight"}, cur_url())
                )
            elif d.get("md_sub") is not None:
                spans.extend(self.parse_inline(d["md_sub"], cur_tags() | {"sub"}, cur_url()))
            elif d.get("md_sup") is not None:
                spans.extend(self.parse_inline(d["md_sup"], cur_tags() | {"sup"}, cur_url()))
            elif d.get("md_code") is not None:
                spans.append(FormattedSpan(d["md_code"], cur_tags() | {"code_inline"}, cur_url()))
            elif d.get("html_code") is not None:
                spans.append(FormattedSpan(d["html_code"], cur_tags() | {"code_inline"}, cur_url()))
            elif d.get("bb_code_inline") is not None:
                spans.append(
                    FormattedSpan(d["bb_code_inline"], cur_tags() | {"code_inline"}, cur_url())
                )
            elif d.get("bb_spoiler_text") is not None:
                st_title = (d.get("bb_spoiler_title") or "").strip() or "Spoiler"
                spans.append(
                    FormattedSpan(
                        text=d["bb_spoiler_text"].strip(),
                        tags=cur_tags() | {"spoiler_block"},
                        title=st_title,
                    )
                )
            elif d.get("bb_url_open") is not None:
                url_target = d["bb_url_open"].strip()
                url_stack.append(url_target)
            elif m.group(0).lower() == "[url]":
                raw_url_capture = True
                raw_url_buffer = []
            elif m.group(0).lower() == "[/url]":
                if raw_url_capture:
                    raw_u = "".join(raw_url_buffer).strip()
                    raw_url_capture = False
                    raw_url_buffer = []
                    if raw_u:
                        spans.append(FormattedSpan(raw_u, cur_tags() | {"link"}, raw_u))
                elif url_stack:
                    url_stack.pop()
            elif d.get("html_url_open") is not None:
                url_stack.append(d["html_url_open"].strip())
            elif m.group(0).lower() == "</a>":
                if url_stack:
                    url_stack.pop()
            elif d.get("raw_url") is not None:
                u = d["raw_url"].strip()
                if not url_stack and not raw_url_capture:
                    spans.append(FormattedSpan(u, cur_tags() | {"link"}, u))
                else:
                    emit_text(u)
            elif d.get("bb_open") is not None:
                tag = d["bb_open"].lower()
                if tag in self._KNOWN_INLINE_TAGS:
                    tag_name = self._KNOWN_INLINE_TAGS[tag]
                    if tag_name not in tag_stack:
                        tag_stack.append(tag_name)
                elif tag in self._DISCARD_TAGS:
                    pass
                else:
                    emit_text(m.group(0))
            elif d.get("bb_close") is not None:
                tag = d["bb_close"].lower()
                if tag in self._KNOWN_INLINE_TAGS:
                    tag_name = self._KNOWN_INLINE_TAGS[tag]
                    if tag_name in tag_stack:
                        tag_stack.remove(tag_name)
                elif tag in self._DISCARD_TAGS:
                    pass
                else:
                    emit_text(m.group(0))
            elif d.get("html_open") is not None:
                tag = d["html_open"].lower()
                if tag == "br":
                    emit_text("\n")
                elif tag in self._KNOWN_INLINE_TAGS:
                    tag_name = self._KNOWN_INLINE_TAGS[tag]
                    if tag_name not in tag_stack:
                        tag_stack.append(tag_name)
                elif tag in self._DISCARD_TAGS:
                    pass
            elif d.get("html_close") is not None:
                tag = d["html_close"].lower()
                if tag in self._KNOWN_INLINE_TAGS:
                    tag_name = self._KNOWN_INLINE_TAGS[tag]
                    if tag_name in tag_stack:
                        tag_stack.remove(tag_name)
                elif tag in self._DISCARD_TAGS:
                    pass

            last_idx = end

        if last_idx < len(text):
            emit_text(text[last_idx:])

        if raw_url_capture and raw_url_buffer:
            raw_u = "".join(raw_url_buffer).strip()
            spans.append(FormattedSpan(raw_u, cur_tags() | {"link"}, raw_u))

        return spans

    @staticmethod
    def _split_table_row(line: str) -> list[str]:
        """Splits a table line by unescaped pipe characters, stripping outer pipes."""
        s = line.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|") and not s.endswith(r"\|"):
            s = s[:-1]
        parts = re.split(r"(?<!\\)\|", s)
        return [p.replace(r"\|", "|").strip() for p in parts]

    @classmethod
    def _is_table_delimiter_row(cls, line: str) -> bool:
        """Returns True if the line is a markdown table delimiter row (e.g. |:---|:---:|---:|)."""
        cells = cls._split_table_row(line)
        if not cells:
            return False
        for c in cells:
            if not re.match(r"^:?-+:?$", c):
                return False
        return True

    @classmethod
    def _parse_alignments(cls, delimiter_line: str) -> list[Gtk.Align]:
        """Extracts GTK alignment flags from a markdown table delimiter row."""
        cells = cls._split_table_row(delimiter_line)
        alignments: list[Gtk.Align] = []
        for c in cells:
            left = c.startswith(":")
            right = c.endswith(":")
            if left and right:
                alignments.append(Gtk.Align.CENTER)
            elif right:
                alignments.append(Gtk.Align.END)
            else:
                alignments.append(Gtk.Align.START)
        return alignments

    def _read_inline(
        self, lines: list[str], idx: int, first: str, *, markdown: bool
    ) -> tuple[str, int]:
        """Collect the source lines of a paragraph or list item for inline parsing."""
        idx += 1
        if not markdown or not first.strip():
            return first, idx

        parts: list[str] = []
        line = first
        while idx < len(lines):
            continuation = lines[idx].strip()
            if (
                not continuation
                or self._RE_LIST_LINE.match(lines[idx])
                or self._RE_MARKDOWN_BLOCK_START.match(continuation)
                or (
                    idx + 1 < len(lines)
                    and (
                        re.fullmatch(r"(?:={3,}|-{3,})", lines[idx + 1].strip())
                        or ("|" in continuation and self._is_table_delimiter_row(lines[idx + 1]))
                    )
                )
            ):
                break
            if line.endswith("  "):
                parts.extend((line.rstrip(), "\n"))
            elif line.endswith("\\") and not line.endswith("\\\\"):
                parts.extend((line[:-1], "\n"))
            elif self._RE_TRAILING_BR.search(line):
                parts.append(line.rstrip())
            else:
                parts.extend((line.rstrip(), " "))
            line = lines[idx].lstrip()
            idx += 1

        parts.append(line.rstrip())
        return "".join(parts), idx

    def parse(self, text: str, *, markdown: bool = False) -> list[FormattedSpan]:
        """Parses a full multi-syntax document into formatted spans."""
        norm = self.normalize(text, markdown=markdown)
        lines = norm.split("\n")
        spans: list[FormattedSpan] = []
        anchors: dict[int, list[str]] = {}
        if markdown:
            from dunamodmanager.core.services.wiki_docs_service import WikiDocsService

            for name, index in WikiDocsService.anchor_lines(norm).items():
                anchors.setdefault(index, []).append(name)

        in_code_block = False
        code_lines: list[str] = []

        in_quote_block = False
        quote_author: str | None = None
        quote_lines: list[str] = []

        in_spoiler_block = False
        spoiler_title: str | None = None
        spoiler_lines: list[str] = []

        idx = 0
        while idx < len(lines):
            line = lines[idx]

            if idx in anchors:
                for name in anchors[idx]:
                    spans.append(FormattedSpan("", {"anchor"}, title=name))
                line = re.sub(r"\{#[A-Za-z0-9_-]+\}\s*$", "", line)
                line = re.sub(
                    r"""<a\b[^>]*\b(?:name|id)\s*=\s*["'][^"']+["'][^>]*>\s*</a>""", "", line
                )

            # 1. Code block handling
            if in_code_block:
                if (
                    line.strip().startswith("```")
                    or "[/code]" in line.lower()
                    or "</pre>" in line.lower()
                ):
                    in_code_block = False
                    closing_m = re.match(r"^\s*(.*?)(?:```|\[/code\]|</pre>)", line, re.IGNORECASE)
                    if closing_m and closing_m.group(1).strip():
                        code_lines.append(closing_m.group(1))
                    while code_lines and not code_lines[0].strip():
                        code_lines.pop(0)
                    while code_lines and not code_lines[-1].strip():
                        code_lines.pop()
                    block_content = textwrap.dedent("\n".join(code_lines))
                    spans.append(FormattedSpan(block_content, {"code_block"}))
                    code_lines = []
                else:
                    code_lines.append(line)
                idx += 1
                continue

            if markdown and line.lstrip().startswith("<!--"):
                while idx < len(lines) and "-->" not in lines[idx]:
                    idx += 1
                idx += 1
                continue

            single_code = re.match(r"^\s*\[code\](.*?)\[/code\]\s*$", line, re.IGNORECASE)
            if not single_code:
                single_code = re.match(r"^\s*```[a-zA-Z0-9_-]*(.*?)```\s*$", line)
            if not single_code:
                single_code = re.match(r"^\s*<pre>(.*?)</pre>\s*$", line, re.IGNORECASE)
            if single_code:
                spans.append(FormattedSpan(single_code.group(1).strip(), {"code_block"}))
                idx += 1
                continue

            if (
                line.strip().startswith("```")
                or "[code]" in line.lower()
                or "<pre>" in line.lower()
            ):
                in_code_block = True
                code_lines = []
                cleaned = re.sub(
                    r"^\s*(?:```[a-zA-Z0-9_-]*|\[code\]|<pre><code>|<pre>)",
                    "",
                    line,
                    flags=re.IGNORECASE,
                ).strip()
                if cleaned:
                    code_lines.append(cleaned)
                idx += 1
                continue

            # 2. Quote block handling ([quote] / <blockquote>)
            if in_quote_block:
                if (
                    "[/quote]" in line.lower()
                    or "</blockquote>" in line.lower()
                    or "[/qoute]" in line.lower()
                ):
                    in_quote_block = False
                    if quote_author:
                        spans.append(
                            FormattedSpan(
                                f"{quote_author} wrote:\n",
                                {"bold", "muted", "quote"},
                            )
                        )
                    for ql in quote_lines:
                        spans.append(FormattedSpan("▎ ", {"muted", "quote"}))
                        spans.extend(self.parse_inline(ql, {"quote"}))
                        spans.append(FormattedSpan("\n", {"quote"}))
                    spans.append(FormattedSpan("\n", set()))
                    quote_lines = []
                    quote_author = None
                else:
                    quote_lines.append(line)
                idx += 1
                continue

            # 3. Spoiler block handling ([spoiler] / [spoiler=Title])
            if in_spoiler_block:
                if "[/spoiler]" in line.lower():
                    in_spoiler_block = False
                    closing_m = re.match(r"^(.*?)\[/spoiler\]", line, re.IGNORECASE)
                    if closing_m and closing_m.group(1).strip():
                        spoiler_lines.append(closing_m.group(1))
                    while spoiler_lines and not spoiler_lines[0].strip():
                        spoiler_lines.pop(0)
                    while spoiler_lines and not spoiler_lines[-1].strip():
                        spoiler_lines.pop()
                    st_title = spoiler_title or "Spoiler"
                    spans.append(
                        FormattedSpan(
                            text="\n".join(spoiler_lines),
                            tags={"spoiler_block"},
                            title=st_title,
                        )
                    )
                    spoiler_lines = []
                    spoiler_title = None
                else:
                    spoiler_lines.append(line)
                idx += 1
                continue

            # Skip orphan block closing tags on their own line outside blocks
            if re.match(r"^\s*\[/(?:quote|qoute|code|spoiler)\]\s*$", line, re.IGNORECASE):
                idx += 1
                continue

            quote_m = re.match(
                r"^\s*(?:\[(?:quote|qoute)(?:=([^\]]+))?\]|<blockquote>)(.*)$",
                line,
                re.IGNORECASE,
            )
            if quote_m:
                in_quote_block = True
                quote_author = quote_m.group(1)
                quote_lines = []
                after = quote_m.group(2).strip()
                if after and not (
                    "[/quote]" in after.lower()
                    or "</blockquote>" in after.lower()
                    or "[/qoute]" in after.lower()
                ):
                    quote_lines.append(after)
                idx += 1
                continue

            spoiler_single = re.match(
                r"^\s*\[spoiler(?:=([^\]]*))?\](.*?)\[/spoiler\]\s*$",
                line,
                re.IGNORECASE,
            )
            if spoiler_single:
                st_title = (spoiler_single.group(1) or "").strip() or "Spoiler"
                spans.append(
                    FormattedSpan(
                        text=spoiler_single.group(2).strip(),
                        tags={"spoiler_block"},
                        title=st_title,
                    )
                )
                idx += 1
                continue

            spoiler_m = re.match(
                r"^\s*\[spoiler(?:=([^\]]*))?\](.*)$",
                line,
                re.IGNORECASE,
            )
            if spoiler_m and "[/spoiler]" not in line.lower():
                in_spoiler_block = True
                spoiler_title = (spoiler_m.group(1) or "").strip()
                spoiler_lines = []
                after = spoiler_m.group(2).strip()
                if after:
                    spoiler_lines.append(after)
                idx += 1
                continue

            # 4. Markdown Tables (GFM pipe table with header + delimiter row)
            if (
                "|" in line
                and (idx + 1 < len(lines))
                and self._is_table_delimiter_row(lines[idx + 1])
            ):
                headers = self._split_table_row(line)
                alignments = self._parse_alignments(lines[idx + 1])
                idx += 2
                table_rows: list[list[str]] = []
                while idx < len(lines):
                    r_line = lines[idx]
                    if not r_line.strip() or "|" not in r_line:
                        break
                    cells = self._split_table_row(r_line)
                    if len(cells) < len(headers):
                        cells.extend([""] * (len(headers) - len(cells)))
                    table_rows.append(cells[: len(headers)])
                    idx += 1

                t_data = TableData(headers=headers, rows=table_rows, alignments=alignments)
                spans.append(FormattedSpan(text="", tags={"table_block"}, table_data=t_data))
                continue

            # 5. Markdown Blockquotes (> ...) and Alert Callouts (> [!NOTE] ...)
            if line.strip().startswith(">"):
                quote_accum: list[str] = []
                while idx < len(lines) and lines[idx].strip().startswith(">"):
                    # Remove the quote marker and its optional space, preserving code indentation.
                    content = lines[idx].lstrip()[1:].removeprefix(" ")
                    quote_accum.append(content)
                    idx += 1

                if quote_accum:
                    first_line = quote_accum[0].strip()
                    alert_m = re.match(
                        r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION|INFO|BUG|DANGER|QUESTION|SUCCESS|HINT)\](?:\s+(.*))?$",
                        first_line,
                        re.IGNORECASE,
                    )
                    if alert_m:
                        raw_tag = alert_m.group(1).upper()
                        custom_title = (alert_m.group(2) or "").strip()
                        tag_map = {
                            "INFO": "NOTE",
                            "HINT": "TIP",
                            "SUCCESS": "TIP",
                            "QUESTION": "NOTE",
                            "BUG": "CAUTION",
                            "DANGER": "CAUTION",
                        }
                        alert_type = tag_map.get(raw_tag, raw_tag)
                        title = custom_title or alert_type.capitalize()
                        body_content = "\n".join(quote_accum[1:])
                        a_data = AlertData(alert_type, title, body_content, markdown=markdown)
                        spans.append(
                            FormattedSpan(
                                text=body_content,
                                tags={"alert_block"},
                                title=title,
                                alert_data=a_data,
                            )
                        )
                        continue

                quote_idx = 0
                while quote_idx < len(quote_accum):
                    ql, quote_idx = self._read_inline(
                        quote_accum, quote_idx, quote_accum[quote_idx], markdown=markdown
                    )
                    spans.append(FormattedSpan("▎ ", {"muted", "quote"}))
                    spans.extend(self.parse_inline(ql.strip(), {"quote"}))
                    spans.append(FormattedSpan("\n", {"quote"}))
                spans.append(FormattedSpan("\n", set()))
                continue

            # 6. Standalone Alert Callouts without leading > (e.g. [!NOTE] message)
            standalone_alert = re.match(
                r"^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION|INFO|BUG|DANGER|QUESTION|SUCCESS|HINT)\](?:\s+(.*))?$",
                line,
                re.IGNORECASE,
            )
            if standalone_alert:
                raw_tag = standalone_alert.group(1).upper()
                rest_of_line = (standalone_alert.group(2) or "").strip()
                tag_map = {
                    "INFO": "NOTE",
                    "HINT": "TIP",
                    "SUCCESS": "TIP",
                    "QUESTION": "NOTE",
                    "BUG": "CAUTION",
                    "DANGER": "CAUTION",
                }
                alert_type = tag_map.get(raw_tag, raw_tag)
                title = alert_type.capitalize()
                a_data = AlertData(alert_type=alert_type, title=title, content=rest_of_line)
                spans.append(
                    FormattedSpan(
                        text=rest_of_line,
                        tags={"alert_block"},
                        title=title,
                        alert_data=a_data,
                    )
                )
                idx += 1
                continue

            # 7. Horizontal Rules (---, ***, ___, and longer sequences)
            if re.match(r"^([-*_])\1{2,}\s*$", line.strip()):
                spans.append(FormattedSpan("", {"horizontal_rule"}))
                idx += 1
                continue

            # 8. Setext Headings (Heading\n=== for H1, Heading\n--- for H2)
            if (
                line.strip()
                and not line.strip().startswith(("#", "-", "*", ">", "|", "["))
                and idx + 1 < len(lines)
            ):
                next_line = lines[idx + 1].strip()
                if re.match(r"^={3,}\s*$", next_line):
                    spans.extend(self.parse_inline(line.strip(), {"h1"}))
                    spans.append(FormattedSpan("\n", set()))
                    idx += 2
                    continue
                if re.match(r"^-{3,}\s*$", next_line):
                    spans.extend(self.parse_inline(line.strip(), {"h2"}))
                    spans.append(FormattedSpan("\n", set()))
                    idx += 2
                    continue

            # 9. Atx Headings (# to ######, [heading], [h1]-[h6], <h1>-<h6>)
            h_match = re.match(r"^(#{1,6})\s*(.+?)(?:\s+#+)?$", line)
            if h_match:
                level = min(len(h_match.group(1)), 6)
                tag_name = f"h{level}"
                spans.extend(self.parse_inline(h_match.group(2), {tag_name}))
                spans.append(FormattedSpan("\n", set()))
                idx += 1
                continue

            h_bb = re.match(
                r"^\s*\[(heading|h[1-6])\](.*?)\[/\1\]\s*$",
                line,
                re.IGNORECASE,
            )
            if h_bb:
                tag_str = h_bb.group(1).lower()
                tag_name = "h1" if tag_str in ("heading", "h1") else tag_str
                spans.extend(self.parse_inline(h_bb.group(2), {tag_name}))
                spans.append(FormattedSpan("\n", set()))
                idx += 1
                continue

            h_html = re.match(r"^\s*<h([1-6])[^>]*>(.*?)</h\1>\s*$", line, re.IGNORECASE)
            if h_html:
                tag_name = f"h{h_html.group(1)}"
                spans.extend(self.parse_inline(h_html.group(2), {tag_name}))
                spans.append(FormattedSpan("\n", set()))
                idx += 1
                continue

            # 10. List items and task checklists
            list_m = self._RE_LIST_LINE.match(line)
            if list_m:
                indent = len(list_m.group(1))
                level = min(indent // 2, 4)
                marker = list_m.group(2)
                body = list_m.group(3)
                task_m = re.match(r"^\[([ xX])\]\s+(.+)$", body)
                checked = task_m is not None and task_m.group(1).lower() == "x"
                if task_m:
                    bullet = "☑ " if checked else "☐ "
                    prefix = "bullet_task"
                    body = task_m.group(2)
                else:
                    is_ordered = marker not in ("-", "*", "+")
                    bullet = f"{marker} " if is_ordered else "• "
                    prefix = "bullet_num" if is_ordered else "bullet"

                tag_name = f"{prefix}_{level}" if level > 0 else prefix
                tags = {"bullet", tag_name}
                marker_tags = tags
                if task_m:
                    marker_tags = tags | {"task_checked" if checked else "task_unchecked"}
                    if checked:
                        tags = tags | {"strike", "muted"}
                spans.append(FormattedSpan(bullet, marker_tags))
                body, idx = self._read_inline(lines, idx, body, markdown=markdown)
                spans.extend(self.parse_inline(body, tags))
                spans.append(FormattedSpan("\n", set()))
                continue

            # 11. Standard Paragraph / Line
            if line.strip():
                line, idx = self._read_inline(lines, idx, line, markdown=markdown)
                spans.extend(self.parse_inline(line))
            else:
                idx += 1
            spans.append(FormattedSpan("\n", set()))

        # Flush any trailing unclosed blocks
        if code_lines:
            while code_lines and not code_lines[0].strip():
                code_lines.pop(0)
            while code_lines and not code_lines[-1].strip():
                code_lines.pop()
            block_content = textwrap.dedent("\n".join(code_lines))
            spans.append(FormattedSpan(block_content, {"code_block"}))
        if quote_lines:
            for ql in quote_lines:
                spans.append(FormattedSpan("▎ ", {"muted", "quote"}))
                spans.extend(self.parse_inline(ql, {"quote"}))
                spans.append(FormattedSpan("\n", {"quote"}))
        if spoiler_lines:
            while spoiler_lines and not spoiler_lines[0].strip():
                spoiler_lines.pop(0)
            while spoiler_lines and not spoiler_lines[-1].strip():
                spoiler_lines.pop()
            st_title = spoiler_title or "Spoiler"
            spans.append(
                FormattedSpan(
                    text="\n".join(spoiler_lines),
                    tags={"spoiler_block"},
                    title=st_title,
                )
            )

        return spans


def extract_description_summary(raw_text: str, max_chars: int | None = None) -> str:
    """Extract a clean plain-text summary consisting of the first pure paragraph."""
    if not raw_text or not raw_text.strip():
        return ""
    # 1. Unescape HTML entities
    s = html.unescape(raw_text)
    # 2. Normalize line endings and non-breaking spaces
    s = s.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"<br\s*/?>\s*\n?", "\n", s, flags=re.IGNORECASE)
    # 3. Strip heavy content blocks (images, spoilers, code, quotes)
    s = re.sub(r"\[!\[[^\]]*\]\([^\)]+\)\]\([^\)]+\)", "", s)
    s = re.sub(r"!\[[^\]]*\]\([^\)]+\)", "", s)
    s = re.sub(r"\[img[^\]]*\].*?\[/img\]", "", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<img[^>]*>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\[spoiler[^\]]*\].*?\[/spoiler\]", "", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(
        r"```.*?```|\[code\].*?\[/code\]|<pre>.*?</pre>", "", s, flags=re.DOTALL | re.IGNORECASE
    )
    s = re.sub(
        r"\[(?:quote|qoute)[^\]]*\].*?\[/(?:quote|qoute)\]|<blockquote>.*?</blockquote>",
        "",
        s,
        flags=re.DOTALL | re.IGNORECASE,
    )
    # 4. Strip headings completely (both tag and text)
    s = re.sub(
        r"\[/?(?:heading|h[1-6])[^\]]*\].*?\[/(?:heading|h[1-6])\]",
        "",
        s,
        flags=re.DOTALL | re.IGNORECASE,
    )
    s = re.sub(r"<h[1-6][^>]*>.*?</h[1-6]>", "", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"^#+\s*.*$", "", s, flags=re.MULTILINE)
    # 5. Strip markdown tables and delimiter rows
    s = re.sub(r"^\s*\|.*?\|\s*$", "", s, flags=re.MULTILINE)
    s = re.sub(r"^\s*:?-+:?(\s*\|\s*:?-+:?)+\s*$", "", s, flags=re.MULTILINE)
    # 6. Strip alert markers
    s = re.sub(
        r"\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION|INFO|BUG|DANGER|QUESTION|SUCCESS|HINT)\]", "", s
    )
    # 7. Strip checkboxes
    s = re.sub(r"\[[ xX]\]", "", s)
    # 8. Strip all other HTML tags
    s = re.sub(r"<[^>]+>", " ", s)
    # 9. Strip empty BBCode tags
    for _ in range(3):
        s = re.sub(
            r"\[([a-zA-Z0-9*_-]+)[^\[\]\n]*\]\s*\[/\1\]",
            "",
            s,
            flags=re.IGNORECASE,
        )
    # 10. Strip remaining BBCode tags
    s = re.sub(r"\[/?[a-zA-Z0-9*_-]+(?:=[^\[\]\n]*)?\]", "", s)
    # 11. Strip markdown formatting
    s = re.sub(r"^[-*_]{3,}\s*$", "", s, flags=re.MULTILINE)
    s = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", s)
    s = re.sub(r"[*_~`=^]", "", s)

    def _is_header_or_label(p: str) -> bool:
        cleaned = p.strip()
        words = cleaned.split()
        if len(words) < 8 or len(cleaned) < 60:
            if cleaned.startswith(("-", "•", "*", "~", "#", ">", "–", "—")):
                return True
            if cleaned.endswith(("-", ":", "—", "~", "–")):
                return True
            if len(words) <= 3 and not any(
                cleaned.endswith(end) for end in (".", "!", "?", '"', "'", ")")
            ):
                return True
            lower_no_sym = re.sub(r"^[•\s\-_~–—]+|[•\s\-_~–—]+$", "", cleaned).lower()
            if lower_no_sym in (
                "introduction",
                "overview",
                "description",
                "about",
                "features",
                "summary",
                "changelog",
                "credits",
                "installation",
                "requirements",
                "notes",
                "disclaimer",
                "warning",
                "preview",
            ):
                return True
        return False

    # 12. Split by blank lines to find the first genuine paragraph
    paragraphs = re.split(r"\n\s*\n", s)
    first_pure_para = ""
    for para in paragraphs:
        cleaned_para = re.sub(r"\s+", " ", para).strip()
        if not re.search(r"\w{2,}", cleaned_para):
            continue
        if _is_header_or_label(cleaned_para):
            continue
        first_pure_para = cleaned_para
        break

    if not first_pure_para:
        for para in paragraphs:
            cleaned_para = re.sub(r"\s+", " ", para).strip()
            if re.search(r"\w{2,}", cleaned_para):
                first_pure_para = cleaned_para
                break

    if not first_pure_para:
        cleaned_all = re.sub(r"\s+", " ", s).strip()
        first_pure_para = cleaned_all

    if max_chars is not None and len(first_pure_para) > max_chars:
        truncated = first_pure_para[:max_chars]
        last_space = truncated.rfind(" ")
        if last_space > int(max_chars * 0.7):
            truncated = truncated[:last_space]
        return truncated.rstrip(".,;:- ") + "…"

    return first_pure_para
