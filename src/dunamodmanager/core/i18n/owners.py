"""Packaged plugin messages. Roots come from loaders, never from YAML keys."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dunamodmanager.core.plugin_fields import TROUBLESHOOT


def valid_locale(locale: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*", locale))


def catalog_path(root: Path, owner: str, locale: str) -> Path | None:
    kind, _, name = owner.partition(":")
    if owner == "generic":
        name = owner
    elif kind not in ("plugin", "workflow"):
        return None
    if not valid_locale(locale) or not re.fullmatch(r"[\w-]+", name):
        return None
    directory = root / "_workflows" / name if kind == "workflow" else root / name
    return directory / "translations" / f"{locale}.json"


def game_owner(name: str) -> str:
    if " " in name:
        from dunamodmanager.core.game_domain import get_game_domain

        name = get_game_domain(name)
    return "generic" if name == "generic" else f"plugin:{name}"


@dataclass(frozen=True)
class MessageSource:
    root: Path
    owner: str

    def resolve(self, key: str, **kwargs: Any) -> str:
        from dunamodmanager.core.i18n import _default_manager

        key = key.removeprefix("i18n:")
        scope, _, local = key.partition(".")
        if scope not in ("local", "shared"):
            return _default_manager.translate(key, **kwargs)
        owner = "generic" if scope == "shared" else self.owner
        return _default_manager.owner_text(self.root, owner, local, **kwargs)

    def english(self, value: str) -> str:
        """Stable registration text, independent of the selected display language."""
        from dunamodmanager.core.i18n import _default_manager

        if not value.startswith("i18n:"):
            return value
        key = value[5:]
        scope, _, local = key.partition(".")
        if scope in ("local", "shared"):
            owner = "generic" if scope == "shared" else self.owner
            return _default_manager.owner_text(self.root, owner, local, locale_code="en-US")
        return _default_manager.english_text(key)

    def bind_workflow(self, data: dict[str, Any]) -> None:
        """Attach source identity only at schema-defined display fields."""
        for route, fields in TROUBLESHOOT.items():
            nodes: list[Any] = [data]
            for segment in route:
                children: list[Any] = []
                for node in nodes:
                    if segment == "[]" and isinstance(node, list):
                        children.extend(node)
                    elif not isinstance(node, dict) or segment == "[]":
                        raise ValueError(f"Invalid workflow structure at {route}")
                    elif segment == "*":
                        children.extend(node.values())
                    elif segment in node:
                        if node[segment] is not None:
                            children.append(node[segment])
                nodes = children
            for item in nodes:
                if not isinstance(item, dict):
                    raise ValueError("Expected workflow display fields in a mapping")
                for field in fields:
                    value = item.get(field)
                    if isinstance(value, str) and value.startswith("i18n:"):
                        item[field] = Message(self, value)


@dataclass(frozen=True)
class Message:
    source: MessageSource
    reference: str

    def render(self) -> str:
        return self.source.resolve(self.reference)
