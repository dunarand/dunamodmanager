#!/usr/bin/env python3
"""Render repository docs/wiki Markdown pages for a GitHub Wiki checkout.

Rewrites relative sibling ``.md`` links into GitHub Wiki page URLs and relative
image paths into ``raw.githubusercontent.com`` URLs while leaving source files,
fenced code blocks, inline code spans, and external URLs untouched.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
# Match inline code spans first so link/image syntax inside backticks is never rewritten.
# Link labels may contain inline code (for example `[`foo`](Bar.md)`).
_INLINE_TOKEN_RE = re.compile(
    r"(?P<code>(?<!\\)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`))"
    r"|(?P<link>(?P<bang>!?)\[(?P<label>(?:`[^`\n]*`|\\.|[^\[\]\n])*)\]\((?P<dest>[^)\n]+)\))"
)
_REF_DEF_RE = re.compile(r"^(?P<prefix>[ ]{0,3}\[[^\]]+\]:[ \t]+)(?P<dest>\S+)(?P<rest>[ \t]+.*)?$")


@dataclass(frozen=True)
class SyncResult:
    """Summary of files synchronized into a GitHub Wiki working tree."""

    written: tuple[str, ...]
    unchanged: tuple[str, ...]
    removed: tuple[str, ...]


def _split_destination_and_title(raw_dest: str) -> tuple[str, str, bool]:
    """Split a Markdown link destination from optional trailing title text."""
    stripped = raw_dest.strip()
    if stripped.startswith("<"):
        close_idx = stripped.find(">")
        if close_idx != -1:
            return stripped[1:close_idx], stripped[close_idx + 1 :], True
    parts = stripped.split(None, 1)
    if not parts:
        return "", "", False
    target = parts[0]
    trailing = f" {parts[1]}" if len(parts) > 1 else ""
    return target, trailing, False


def _rewrite_target(
    raw_dest: str,
    *,
    is_image: bool,
    source_root: Path,
    available_pages: set[str],
    repo: str,
    ref: str,
    source_prefix: str,
) -> str:
    """Rewrite a single local Markdown target for GitHub Wiki rendering."""
    target, trailing, had_angles = _split_destination_and_title(raw_dest)
    if not target or target.startswith(("#", "/")) or _SCHEME_RE.match(target):
        return raw_dest

    path_part, hash_sep, fragment = target.partition("#")
    if not path_part:
        return raw_dest

    normalized_rel = path_part[2:] if path_part.startswith("./") else path_part
    try:
        resolved = (source_root / normalized_rel).resolve()
    except OSError:
        return raw_dest

    if not resolved.is_relative_to(source_root):
        return raw_dest

    rel_posix = resolved.relative_to(source_root).as_posix()
    suffix = f"{hash_sep}{fragment}" if hash_sep else ""

    if is_image:
        if not resolved.is_file():
            return raw_dest
        quoted_ref = quote(ref, safe="/-_.~")
        prefix_clean = source_prefix.strip("/")
        quoted_path = quote(rel_posix, safe="/-_.~")
        rewritten = f"https://raw.githubusercontent.com/{repo}/{quoted_ref}/{prefix_clean}/{quoted_path}{suffix}"
    else:
        if rel_posix not in available_pages:
            return raw_dest
        page_stem = Path(rel_posix).stem
        quoted_stem = quote(page_stem, safe="-_.~")
        rewritten = f"https://github.com/{repo}/wiki/{quoted_stem}{suffix}"

    formatted = f"<{rewritten}>" if had_angles else rewritten
    return f"{formatted}{trailing}"


def rewrite_markdown_for_wiki(
    content: str,
    *,
    source_dir: Path,
    available_pages: set[str],
    repo: str,
    ref: str,
    source_prefix: str = "docs/wiki",
) -> str:
    """Rewrite local page and image links in Markdown content for GitHub Wiki."""
    source_root = source_dir.resolve()
    lines = content.splitlines(keepends=True)
    output: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    for line in lines:
        line_body = line.rstrip("\r\n")
        newline = line[len(line_body) :]

        if fence_char is not None:
            close_match = re.match(
                rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line_body
            )
            if close_match:
                fence_char = None
                fence_len = 0
            output.append(line)
            continue

        open_match = _FENCE_OPEN_RE.match(line_body)
        if open_match:
            marker = open_match.group(1)
            # Backtick info strings cannot contain backticks per CommonMark.
            if marker[0] != "`" or "`" not in line_body[open_match.end() :]:
                fence_char = marker[0]
                fence_len = len(marker)
                output.append(line)
                continue

        ref_match = _REF_DEF_RE.match(line_body)
        if ref_match:
            rewritten_dest = _rewrite_target(
                ref_match.group("dest"),
                is_image=False,
                source_root=source_root,
                available_pages=available_pages,
                repo=repo,
                ref=ref,
                source_prefix=source_prefix,
            )
            rest = ref_match.group("rest") or ""
            output.append(f"{ref_match.group('prefix')}{rewritten_dest}{rest}{newline}")
            continue

        def _replace_token(match: re.Match[str]) -> str:
            if match.group("code") is not None:
                return match.group(0)
            bang = match.group("bang")
            label = match.group("label")
            dest = match.group("dest")
            rewritten_dest = _rewrite_target(
                dest,
                is_image=bool(bang),
                source_root=source_root,
                available_pages=available_pages,
                repo=repo,
                ref=ref,
                source_prefix=source_prefix,
            )
            return f"{bang}[{label}]({rewritten_dest})"

        output.append(_INLINE_TOKEN_RE.sub(_replace_token, line_body) + newline)

    return "".join(output)


def sync_wiki_directory(
    *,
    source_dir: Path,
    target_dir: Path,
    repo: str,
    ref: str,
    source_prefix: str = "docs/wiki",
) -> SyncResult:
    """Render all top-level Markdown pages from ``source_dir`` into ``target_dir``."""
    if not _REPO_PATTERN.match(repo):
        raise ValueError(f"Invalid repository slug {repo!r}; expected 'owner/repo'.")
    if not ref.strip():
        raise ValueError("Reference branch/tag must not be empty.")

    source_root = source_dir.resolve()
    target_root = target_dir.resolve()
    if not source_root.is_dir():
        raise FileNotFoundError(f"Wiki source directory does not exist: {source_dir}")
    if not target_root.is_dir():
        raise FileNotFoundError(f"Wiki target directory does not exist: {target_dir}")
    if source_root == target_root:
        raise ValueError("Source and target directories must be distinct.")

    pages = sorted(
        entry for entry in source_root.iterdir() if entry.is_file() and entry.suffix == ".md"
    )
    if not pages:
        raise ValueError(f"No Markdown wiki pages found in {source_dir}")

    available_pages = {page.name for page in pages}
    written: list[str] = []
    unchanged: list[str] = []
    removed: list[str] = []

    for page in pages:
        raw_content = page.read_text(encoding="utf-8")
        rendered = rewrite_markdown_for_wiki(
            raw_content,
            source_dir=source_root,
            available_pages=available_pages,
            repo=repo,
            ref=ref,
            source_prefix=source_prefix,
        )
        dest_path = target_root / page.name
        if dest_path.is_symlink():
            dest_path.unlink()
        elif dest_path.is_dir():
            shutil.rmtree(dest_path)
        elif dest_path.is_file() and dest_path.read_text(encoding="utf-8") == rendered:
            unchanged.append(page.name)
            continue
        dest_path.write_text(rendered, encoding="utf-8")
        written.append(page.name)

    for existing in sorted(target_root.iterdir()):
        if existing.name == ".git" or existing.name in available_pages:
            continue
        if existing.is_dir() and not existing.is_symlink():
            shutil.rmtree(existing)
        else:
            existing.unlink()
        removed.append(existing.name)

    return SyncResult(
        written=tuple(written),
        unchanged=tuple(unchanged),
        removed=tuple(removed),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        type=Path,
        default=Path("docs/wiki"),
        help="Path to the repository wiki source directory (default: docs/wiki).",
    )
    parser.add_argument(
        "--target",
        type=Path,
        required=True,
        help="Path to the cloned GitHub Wiki working directory.",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="GitHub repository slug in 'owner/repo' form (default: $GITHUB_REPOSITORY).",
    )
    parser.add_argument(
        "--ref",
        default=os.environ.get("GITHUB_REF_NAME", "main") or "main",
        help="Branch or tag name used for raw image URLs (default: $GITHUB_REF_NAME or 'main').",
    )
    parser.add_argument(
        "--source-prefix",
        default="docs/wiki",
        help="Repository-relative path prefix for raw image URLs (default: docs/wiki).",
    )
    args = parser.parse_args(argv)

    try:
        result = sync_wiki_directory(
            source_dir=args.source,
            target_dir=args.target,
            repo=args.repo,
            ref=args.ref,
            source_prefix=args.source_prefix,
        )
    except (FileNotFoundError, ValueError) as error:
        print(f"Wiki sync failed: {error}", file=sys.stderr)
        return 1

    total = len(result.written) + len(result.unchanged)
    print(
        f"Synced {total} wiki pages into {args.target} "
        f"({len(result.written)} updated, {len(result.unchanged)} unchanged, "
        f"{len(result.removed)} removed)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
