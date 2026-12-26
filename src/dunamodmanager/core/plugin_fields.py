"""Bundled YAML display fields shared by source validation and runtime binding."""

TOOL_FIELDS = ("name", "description")
TOOLS = {("tools", "[]"): set(TOOL_FIELDS)}
TROUBLESHOOT = {
    ("preflight_checks", "[]"): {"label", "description"},
    ("steps", "*"): {"title", "description"},
    ("steps", "*", "options", "[]"): {"label", "text", "description"},
    ("steps", "*", "actions", "[]"): {"label", "title", "description"},
}
