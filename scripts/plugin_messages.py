"""Display fields in bundled YAML, before workflow expansion or user overlays."""

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

# The standalone audit runs without installing the application.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dunamodmanager.core.plugin_fields import TOOLS, TROUBLESHOOT  # noqa: E402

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
                    if invariant:
                        if not text.startswith("i18n:"):
                            continue
                        key = ""
                    else:
                        match = re.fullmatch(r"i18n:([\w-]+(?:\.[\w-]+)*)", text)
                        key = match[1] if match else ""
                        if key in {"local", "shared"}:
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


def hook_literals(path: Path) -> list[tuple[int, str]]:
    """Find literal prose in hook result fields and diagnostic messages."""
    findings = []
    fields = {
        "title",
        "description",
        "label",
        "message",
        "error",
        "resolution_title",
        "resolution_description",
    }

    def inspect_value(node: ast.expr) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
        elif isinstance(node, ast.JoinedStr):
            value = "".join(
                str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values
            )
        elif isinstance(node, ast.IfExp):
            inspect_value(node.body)
            inspect_value(node.orelse)
            return
        else:
            return
        if value.strip() and not value.startswith("i18n:") and any(c.isalpha() for c in value):
            findings.append((node.lineno, value))

    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value in fields:
                    inspect_value(value)
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg in fields:
                    inspect_value(keyword.value)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"resolution", "error", "log", "stage"}
                and node.args
            ):
                inspect_value(node.args[0])
    return findings
