"""Display fields in bundled YAML, before workflow expansion or user overlays."""

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

TOOLS = {("tools", "[]"): {"name", "description"}}
TROUBLESHOOT = {
    ("preflight_checks", "[]"): {"label", "description"},
    ("steps", "*"): {"title", "description"},
    ("steps", "*", "options", "[]"): {"label", "text", "description"},
    ("steps", "*", "actions", "[]"): {"label", "title", "description"},
}
SCHEMAS = {
    "tools.yaml": TOOLS,
    "troubleshoot.yaml": TROUBLESHOOT,
    "troubleshooting.yaml": TROUBLESHOOT,
}


@dataclass(frozen=True)
class DisplayField:
    line: int
    context: str
    key: str
    invariant: bool

    @property
    def error(self) -> str | None:
        if self.key:
            return None
        expected = "a literal tool name" if self.invariant else "an i18n: reference"
        return f"{self.context} requires {expected}"


def display_fields(path: Path) -> list[DisplayField]:
    schema = SCHEMAS[path.name]
    fields: list[DisplayField] = []

    def visit(node: yaml.Node, route: tuple[str, ...], context: str) -> None:
        if isinstance(node, yaml.SequenceNode):
            if not any(p[: len(route) + 1] == (*route, "[]") for p in schema):
                return
            for i, item in enumerate(node.value):
                visit(item, (*route, "[]"), f"{context}[{i}]")
        elif isinstance(node, yaml.MappingNode):
            for name, value in node.value:
                if not isinstance(name, yaml.ScalarNode):
                    continue
                field = name.value
                location = f"{context}.{field}" if context else field
                if field in schema.get(route, set()):
                    invariant = path.name == "tools.yaml" and field == "name"
                    text = value.value if isinstance(value, yaml.ScalarNode) else ""
                    if path.name == "tools.yaml":
                        text = text.strip()
                    if invariant and not text.startswith("i18n:"):
                        continue
                    match = re.fullmatch(r"i18n:([\w-]+(?:\.[\w-]+)*)", text)
                    key = match[1] if match else ""
                    if key in {"local", "shared"} or (
                        invariant and key.startswith(("local.", "shared."))
                    ):
                        key = ""
                    fields.append(DisplayField(value.start_mark.line + 1, location, key, invariant))
                child = (*route, "*" if route == ("steps",) else field)
                if any(pattern[: len(child)] == child for pattern in schema):
                    visit(value, child, location)

    root = yaml.compose(path.read_text(encoding="utf-8"), Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        raise ValueError("Expected a YAML mapping")
    visit(root, (), "")
    return fields
