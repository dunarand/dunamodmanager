"""Plain-text line-by-line load order manifest serializer.

Used for plain-text mod order files listing one entry identifier per line.
"""

from __future__ import annotations

import logging
import string
from dataclasses import dataclass, field
from typing import Any

from dunamodmanager.core.services.manifest.base import (
    BaseManifestWriter,
    ManifestEntry,
    ManifestSerializationError,
)

logger = logging.getLogger(__name__)

_COMMENT_PREFIXES = ("#", "//", ";")


def _is_comment_or_blank(raw_line: str) -> bool:
    stripped = raw_line.strip()
    return not stripped or stripped.startswith(_COMMENT_PREFIXES)


@dataclass(slots=True)
class _AttachedUnmanaged:
    raw_line: str
    stripped: str
    comments: list[str] = field(default_factory=list)


class TxtLinesManifestWriter(BaseManifestWriter):
    """Writes and parses newline-delimited mod order files."""

    def generate_content(
        self,
        entries: list[ManifestEntry],
        plugin: Any,
        existing_content: str | None = None,
        *,
        preserve_external_order: bool = False,
    ) -> str:
        """Serializes active entries line by line, reconciling with existing content if present."""
        mapping: dict[str, Any] = getattr(plugin.deploy_order, "entry_mapping", {}) or {}
        line_template = mapping.get("line_template")
        id_field = mapping.get("id_field", "folder_name")
        header = mapping.get("header")
        hardcoded_masters = [
            h.strip()
            for h in (getattr(plugin.deploy_order, "hardcoded_masters", None) or [])
            if h.strip()
        ]
        required_entries = [
            str(r).strip() for r in (mapping.get("required_entries") or []) if str(r).strip()
        ]
        builtins: list[str] = []
        for b in hardcoded_masters + required_entries:
            if b not in builtins:
                builtins.append(b)
        builtins_lower = {b.lower() for b in builtins}

        active_entries = [e for e in entries if e.enabled]
        formatted_active: list[tuple[ManifestEntry, str]] = []
        active_by_uid: dict[str, list[tuple[ManifestEntry, str]]] = {}

        for entry in active_entries:
            err_msg = entry.metadata_error or entry.metadata.get("metadata_error")
            if err_msg:
                raise ManifestSerializationError(
                    f"Cannot serialize manifest for '{getattr(plugin, 'game_id', 'unknown')}': "
                    f"metadata discovery failed for mod '{entry.name}': {err_msg}"
                )

            context = entry.to_template_context()

            if line_template:
                game_id = getattr(plugin, "game_id", "unknown")
                formatter = string.Formatter()
                try:
                    parsed_fields = [
                        fname
                        for _, fname, _, _ in formatter.parse(line_template)
                        if fname is not None
                    ]
                except ValueError as e:
                    raise ManifestSerializationError(
                        f"Cannot serialize manifest for '{game_id}': "
                        f"invalid format in line_template '{line_template}' "
                        f"for entry '{entry.name}': {e}"
                    ) from e

                for fname in parsed_fields:
                    if fname not in context:
                        raise ManifestSerializationError(
                            f"Cannot serialize manifest for '{game_id}': "
                            f"unknown placeholder '{fname}' in line_template '{line_template}' "
                            f"for entry '{entry.name}'"
                        )
                    if fname in ("uuid", "id", "package_id", "mod_id"):
                        if not str(context[fname]).strip():
                            raise ManifestSerializationError(
                                f"Cannot serialize manifest for '{game_id}': "
                                f"entry '{entry.name}' has empty value for required "
                                f"placeholder '{fname}' in line_template '{line_template}'"
                            )

                try:
                    line = line_template.format_map(context)
                except Exception as e:
                    raise ManifestSerializationError(
                        f"Cannot serialize manifest for '{game_id}': "
                        f"failed formatting line_template '{line_template}' "
                        f"for entry '{entry.name}': {e}"
                    ) from e

                if not line.strip():
                    raise ManifestSerializationError(
                        f"Cannot serialize manifest for '{game_id}': "
                        f"line_template '{line_template}' evaluated to empty string "
                        f"for enabled entry '{entry.name}'"
                    )
            else:
                game_id = getattr(plugin, "game_id", "unknown")
                val = context.get(id_field)
                if val is None or not str(val).strip():
                    raise ManifestSerializationError(
                        f"Cannot serialize manifest for '{game_id}': "
                        f"enabled entry '{entry.name}' is missing required "
                        f"identity field '{id_field}'"
                    )
                line = str(val).strip()

            cleaned = line.strip()
            if cleaned:
                pair = (entry, cleaned)
                formatted_active.append(pair)
                active_by_uid.setdefault(entry.mod_uid, []).append(pair)

        if existing_content and existing_content.strip():
            return self._reconcile_existing(
                existing_content=existing_content,
                entries=entries,
                formatted_active=formatted_active,
                active_by_uid=active_by_uid,
                builtins=builtins,
                builtins_lower=builtins_lower,
                header=header,
                preserve_external_order=preserve_external_order,
            )

        lines: list[str] = []
        placed_set: set[str] = set()

        if header:
            lines.append(header.strip())

        for b in builtins:
            if b.lower() not in placed_set:
                lines.append(b)
                placed_set.add(b.lower())

        for _entry, line in formatted_active:
            if line.lower() not in placed_set:
                lines.append(line)
                placed_set.add(line.lower())

        return "\n".join(lines) + ("\n" if lines else "")

    def _reconcile_existing(
        self,
        *,
        existing_content: str,
        entries: list[ManifestEntry],
        formatted_active: list[tuple[ManifestEntry, str]],
        active_by_uid: dict[str, list[tuple[ManifestEntry, str]]],
        builtins: list[str],
        builtins_lower: set[str],
        header: str | None,
        preserve_external_order: bool,
    ) -> str:
        """Reconcile existing text content while preserving comments and unmanaged placement."""
        leading_comments: list[str] = []
        pending_comments: list[str] = []
        seen_first_item = False

        unmanaged_before: list[_AttachedUnmanaged] = []
        unmanaged_by_anchor: dict[str, list[_AttachedUnmanaged]] = {}
        managed_comments: dict[str, list[str]] = {}
        builtin_comments: dict[str, list[str]] = {}

        # Track the exact sequence of managed anchors seen on disk.
        existing_managed_anchors: list[tuple[str, ManifestEntry]] = []
        last_surviving_active_by_anchor: dict[str, str | None] = {}
        last_active_anchor_key: str | None = None
        last_managed_anchor_key: str | None = None

        active_uid_set = set(active_by_uid)

        for raw_line in existing_content.splitlines():
            stripped = raw_line.strip()
            if _is_comment_or_blank(raw_line):
                if not seen_first_item:
                    leading_comments.append(raw_line)
                else:
                    pending_comments.append(raw_line)
                continue

            seen_first_item = True
            stripped_lower = stripped.lower()

            if stripped_lower in builtins_lower:
                if pending_comments:
                    builtin_comments.setdefault(stripped_lower, []).extend(pending_comments)
                    pending_comments = []
                continue

            matched = next((e for e in entries if e.matches_identifier(stripped)), None)
            if matched is None:
                attached = _AttachedUnmanaged(
                    raw_line=raw_line,
                    stripped=stripped,
                    comments=pending_comments,
                )
                pending_comments = []
                if last_managed_anchor_key is None:
                    unmanaged_before.append(attached)
                else:
                    unmanaged_by_anchor.setdefault(last_managed_anchor_key, []).append(attached)
                continue

            anchor_key = matched.mod_uid
            existing_managed_anchors.append((anchor_key, matched))
            if pending_comments:
                managed_comments.setdefault(anchor_key, []).extend(pending_comments)
                pending_comments = []

            last_managed_anchor_key = anchor_key
            if anchor_key in active_uid_set:
                last_active_anchor_key = anchor_key
            last_surviving_active_by_anchor[anchor_key] = last_active_anchor_key

        trailing_comments = pending_comments

        # Re-home unmanaged items and comments attached to removed/disabled managed entries.
        orphaned_comments: list[str] = []
        seen_anchor_keys = [k for k, _ in existing_managed_anchors]
        for idx, anchor_key in enumerate(seen_anchor_keys):
            if anchor_key in active_uid_set:
                continue
            orphans = unmanaged_by_anchor.pop(anchor_key, [])
            if orphans:
                fallback = last_surviving_active_by_anchor.get(anchor_key)
                if fallback is not None and fallback in active_uid_set:
                    unmanaged_by_anchor.setdefault(fallback, []).extend(orphans)
                else:
                    unmanaged_before.extend(orphans)
            dropped_comments = managed_comments.pop(anchor_key, [])
            if dropped_comments:
                next_surviving = next(
                    (k for k in seen_anchor_keys[idx + 1 :] if k in active_uid_set),
                    None,
                )
                if next_surviving is not None:
                    managed_comments.setdefault(next_surviving, [])[0:0] = dropped_comments
                else:
                    orphaned_comments.extend(dropped_comments)

        # Build the ordered sequence of active (entry, line) pairs to emit.
        if preserve_external_order:
            ordered_output: list[tuple[ManifestEntry, str]] = []
            emitted_uids: set[str] = set()
            for anchor_key, _ in existing_managed_anchors:
                if anchor_key in emitted_uids:
                    continue
                if anchor_key in active_by_uid:
                    ordered_output.extend(active_by_uid[anchor_key])
                    emitted_uids.add(anchor_key)
            for pair in formatted_active:
                if pair[0].mod_uid not in emitted_uids:
                    ordered_output.append(pair)
        else:
            ordered_output = formatted_active

        lines: list[str] = []
        placed_set: set[str] = set()

        if leading_comments:
            lines.extend(leading_comments)
        elif header:
            lines.append(header.strip())

        for b in builtins:
            b_lower = b.lower()
            if b_lower not in placed_set:
                lines.extend(builtin_comments.pop(b_lower, []))
                lines.append(b)
                placed_set.add(b_lower)

        def _emit_unmanaged(items: list[_AttachedUnmanaged]) -> None:
            for item in items:
                u_lower = item.stripped.lower()
                if u_lower not in placed_set:
                    lines.extend(item.comments)
                    lines.append(item.raw_line)
                    placed_set.add(u_lower)
                elif item.comments:
                    lines.extend(item.comments)

        _emit_unmanaged(unmanaged_before)

        emitted_anchor_unmanaged: set[str] = set()
        for idx, (entry, line) in enumerate(ordered_output):
            line_lower = line.lower()
            if line_lower not in placed_set:
                lines.extend(managed_comments.pop(entry.mod_uid, []))
                lines.append(line)
                placed_set.add(line_lower)
            next_uid = ordered_output[idx + 1][0].mod_uid if idx + 1 < len(ordered_output) else None
            if next_uid != entry.mod_uid and entry.mod_uid not in emitted_anchor_unmanaged:
                _emit_unmanaged(unmanaged_by_anchor.pop(entry.mod_uid, []))
                emitted_anchor_unmanaged.add(entry.mod_uid)

        # Flush any remaining anchored unmanaged items (should not normally occur).
        for leftover in unmanaged_by_anchor.values():
            _emit_unmanaged(leftover)

        lines.extend(orphaned_comments)
        lines.extend(trailing_comments)

        return "\n".join(lines) + ("\n" if lines else "")

    def parse_content(self, content: str, plugin: Any = None) -> list[str]:
        """Parses lines into stripped non-empty entries, skipping comments."""
        items: list[str] = []
        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(_COMMENT_PREFIXES):
                continue
            items.append(line)
        return items
