"""Plain-text line-by-line load order manifest serializer.

Used for games like Kingdom Come: Deliverance (mod_order.txt) and REDmod (modlist.txt).
"""

from __future__ import annotations

import logging
import string
from typing import Any

from dunamodmanager.core.services.manifest.base import (
    BaseManifestWriter,
    ManifestEntry,
    ManifestSerializationError,
)

logger = logging.getLogger(__name__)


class TxtLinesManifestWriter(BaseManifestWriter):
    """Writes and parses newline-delimited mod order files."""

    def generate_content(
        self,
        entries: list[ManifestEntry],
        plugin: Any,
        existing_content: str | None = None,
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

        # Validate active entries and format lines
        active_entries = [e for e in entries if e.enabled]
        formatted_active: list[tuple[ManifestEntry, str]] = []

        for entry in active_entries:
            # Surface metadata discovery failure explicitly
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
                    # Required identity fields must not evaluate to empty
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

            if line.strip():
                formatted_active.append((entry, line.strip()))

        if existing_content and existing_content.strip():
            comments_at_top: list[str] = []
            unmanaged_before: list[str] = []
            unmanaged_after: list[str] = []
            seen_managed = False
            in_header = True

            for raw_line in existing_content.splitlines():
                stripped = raw_line.strip()
                if in_header and (not stripped or stripped.startswith(("#", "//", ";"))):
                    comments_at_top.append(raw_line)
                    continue
                in_header = False
                if not stripped or stripped.startswith(("#", "//", ";")):
                    continue

                is_builtin = any(stripped.lower() == b.lower() for b in builtins)
                matched = next((e for e in entries if e.matches_identifier(stripped)), None)
                if matched is None and not is_builtin:
                    if not seen_managed:
                        unmanaged_before.append(stripped)
                    else:
                        unmanaged_after.append(stripped)
                else:
                    seen_managed = True

            lines: list[str] = []
            placed_set: set[str] = set()

            if comments_at_top:
                lines.extend(comments_at_top)
            elif header:
                lines.append(header.strip())

            for b in builtins:
                if b.lower() not in placed_set:
                    lines.append(b)
                    placed_set.add(b.lower())

            for u in unmanaged_before:
                if u.lower() not in placed_set:
                    lines.append(u)
                    placed_set.add(u.lower())

            for entry, line in formatted_active:
                if line.lower() not in placed_set:
                    lines.append(line)
                    placed_set.add(line.lower())

            for u in unmanaged_after:
                if u.lower() not in placed_set:
                    lines.append(u)
                    placed_set.add(u.lower())

            return "\n".join(lines) + ("\n" if lines else "")

        lines = []
        placed_set = set()

        if header:
            lines.append(header.strip())

        for b in builtins:
            if b.lower() not in placed_set:
                lines.append(b)
                placed_set.add(b.lower())

        for entry, line in formatted_active:
            if line.lower() not in placed_set:
                lines.append(line)
                placed_set.add(line.lower())

        return "\n".join(lines) + ("\n" if lines else "")

    def parse_content(self, content: str) -> list[str]:
        """Parses lines into stripped non-empty entries, skipping comments."""
        items: list[str] = []
        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(("#", "//", ";")):
                continue
            items.append(line)
        return items
