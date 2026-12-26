"""Bundled YAML display fields shared by source validation and runtime binding."""

TOOL_FIELDS = ("name", "description")
TOOLS = {("tools", "[]"): set(TOOL_FIELDS)}
TROUBLESHOOT = {
    ("preflight_checks", "[]"): {"label", "description"},
    ("steps", "*"): {"title", "description"},
    ("steps", "*", "options", "[]"): {"label", "text", "description"},
    ("steps", "*", "actions", "[]"): {"label", "title", "description"},
}


def overlay_workflow_messages(shared: dict, game: dict) -> dict:
    """Apply sparse display overrides without replacing a workflow's transitions or list items."""
    from copy import deepcopy

    merged = deepcopy(shared)

    def apply(target: dict, patch: dict, route: tuple[str, ...]) -> None:
        if not isinstance(patch, dict) or not patch:
            raise ValueError("Expected a nonempty workflow display override")
        for field, value in patch.items():
            if field in TROUBLESHOOT.get(route, set()):
                target[field] = value
            elif field == "steps" and not route and isinstance(value, dict) and value:
                for step_id, step in value.items():
                    base = target.get("steps", {}).get(step_id)
                    if not isinstance(base, dict):
                        raise ValueError(f"Unknown workflow step {step_id!r}")
                    apply(base, step, ("steps", "*"))
            elif (*route, field, "[]") in TROUBLESHOOT and isinstance(value, list) and value:
                items = target.get(field)
                if not isinstance(items, list):
                    raise ValueError(f"Unknown workflow list {field!r}")
                for index, entry in enumerate(value):
                    if not isinstance(entry, dict):
                        raise ValueError(f"Expected a mapping for {field}")
                    fields = entry.copy()
                    selector = fields.pop("id", None)
                    matches = [
                        item
                        for pos, item in enumerate(items)
                        if isinstance(item, dict)
                        and (item.get("id") == selector if selector is not None else pos == index)
                    ]
                    if len(matches) != 1:
                        raise ValueError(f"Unknown or ambiguous workflow item in {field}")
                    apply(matches[0], fields, (*route, field, "[]"))
            else:
                raise ValueError(f"Unexpected workflow override {field!r}")

    if game:
        apply(merged, game, ())
    return merged
