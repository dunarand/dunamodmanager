"""Data models for pre-configured tools and anti-false-positive filtering."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from dunamodmanager.core.i18n import translate_config_text
from dunamodmanager.core.models.enums import ToolDeploymentStrategy, ToolRunnerType


def validate_tools_config(data: object, *, partial: bool = False) -> list[str]:
    """Validate runtime tool configuration, including sparse user overlays."""
    errors: list[str] = []

    def mapping(value: object, context: str, allowed: set[str]) -> bool:
        if not isinstance(value, dict):
            errors.append(f"{context} must be a mapping")
            return False
        for key in value:
            if key not in allowed:
                errors.append(f"{context}.{key} is unsupported")
        return True

    def identifiers(value: object, context: str) -> None:
        if not isinstance(value, list) or not all(
            isinstance(item, (str, int)) and not isinstance(item, bool) for item in value
        ):
            errors.append(f"{context} must be a list of identifiers")

    if not mapping(data, "tools configuration", {"schema_version", "ignored", "tools"}):
        return errors
    assert isinstance(data, dict)
    if "schema_version" in data and (
        type(data["schema_version"]) is not int or data["schema_version"] != 1
    ):
        errors.append("schema_version must be 1")
    ignored = data.get("ignored", {})
    if mapping(ignored, "ignored", {"mod_ids", "exe_names"}):
        assert isinstance(ignored, dict)
        for key, value in ignored.items():
            identifiers(value, f"ignored.{key}")
    tools = data.get("tools", [])
    if not isinstance(tools, list):
        return [*errors, "tools must be a list"]
    known_ids: set[str] = set()
    for index, tool in enumerate(tools):
        context = f"tools[{index}]"
        if not mapping(
            tool,
            context,
            {"id", "name", "description", "icon_name", "match", "config", "auto_register", "url"},
        ):
            continue
        assert isinstance(tool, dict)
        for key in ("id", "name", "description", "icon_name", "url"):
            if key in tool and not isinstance(tool[key], str):
                errors.append(f"{context}.{key} must be a string")
        for key in ("id",) if partial else ("id", "name"):
            value = tool.get(key)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{context}.{key} must be a non-empty string")
        tool_id = tool.get("id")
        if isinstance(tool_id, str):
            tool_id = tool_id.strip()
            if tool_id in known_ids:
                errors.append(f"{context}.id duplicates '{tool_id}'")
            known_ids.add(tool_id)
        if "auto_register" in tool and not isinstance(tool["auto_register"], bool):
            errors.append(f"{context}.auto_register must be a boolean")
        match = tool.get("match", {})
        if mapping(match, f"{context}.match", {"mod_ids", "exe_names", "archive_patterns"}):
            assert isinstance(match, dict)
            for key, value in match.items():
                identifiers(value, f"{context}.match.{key}")
        config = tool.get("config", {})
        if not mapping(
            config,
            f"{context}.config",
            {
                "executable_path",
                "runner_type",
                "deployment_strategy",
                "command_args",
                "working_dir",
                "is_pre_launch",
                "is_post_launch",
                "url",
            },
        ):
            continue
        assert isinstance(config, dict)
        for key in ("executable_path", "working_dir"):
            if config.get(key) is not None and not isinstance(config[key], str):
                errors.append(f"{context}.config.{key} must be a string or null")
        for key in ("command_args", "url"):
            if key in config and not isinstance(config[key], str):
                errors.append(f"{context}.config.{key} must be a string")
        for key in ("is_pre_launch", "is_post_launch"):
            if key in config and not isinstance(config[key], bool):
                errors.append(f"{context}.config.{key} must be a boolean")
        for key, allowed in (
            ("runner_type", {runner.value for runner in ToolRunnerType}),
            ("deployment_strategy", {strategy.value for strategy in ToolDeploymentStrategy}),
        ):
            if key in config and (not isinstance(config[key], str) or config[key] not in allowed):
                errors.append(f"{context}.config.{key} is invalid")
    return errors


@dataclass(slots=True)
class ToolMatchRule:
    """Rules for identifying if a mod corresponds to a specific tool."""

    nexus_mod_ids: list[str] = field(default_factory=list)
    exe_names: list[str] = field(default_factory=list)
    archive_patterns: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ToolMatchRule:
        if not data:
            return cls()
        return cls(
            nexus_mod_ids=[str(m).strip() for m in data.get("mod_ids", []) if str(m).strip()],
            exe_names=[str(e).strip() for e in data.get("exe_names", []) if str(e).strip()],
            archive_patterns=[
                str(p).strip() for p in data.get("archive_patterns", []) if str(p).strip()
            ],
        )


@dataclass(slots=True)
class PreconfiguredTool:
    """A pre-configured tool definition loaded from tools.yaml."""

    id: str
    name: str
    description: str = ""
    icon_name: str = "utilities-terminal-symbolic"
    match: ToolMatchRule = field(default_factory=ToolMatchRule)
    executable_path: str | None = None
    runner_type: ToolRunnerType = ToolRunnerType.PROTON
    deployment_strategy: ToolDeploymentStrategy = ToolDeploymentStrategy.ISOLATED
    command_args: str = ""
    working_dir: str | None = None
    is_pre_launch: bool = False
    is_post_launch: bool = False
    auto_register: bool = False
    url: str = ""

    def get_url(self, game_domain: str = "") -> str:
        """Returns the explicit URL or generated Nexus Mods URL if mod_id is present."""
        if self.url:
            return self.url
        if self.match.nexus_mod_ids and game_domain:
            first_id = self.match.nexus_mod_ids[0]
            if first_id.isdigit():
                return f"https://www.nexusmods.com/{game_domain}/mods/{first_id}"
        return ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PreconfiguredTool:
        errors = validate_tools_config({"tools": [data]})
        if errors:
            raise ValueError("; ".join(errors))
        config_data = data.get("config", {})
        runner_raw = config_data.get("runner_type", "proton")
        strategy_raw = config_data.get("deployment_strategy", "isolated")

        runner_type = ToolRunnerType(runner_raw)
        strategy = ToolDeploymentStrategy(strategy_raw)

        return cls(
            id=str(data.get("id", "")).strip(),
            name=translate_config_text(data.get("name", "").strip()),
            description=translate_config_text(data.get("description", "").strip()),
            icon_name=str(data.get("icon_name", "utilities-terminal-symbolic")).strip(),
            match=ToolMatchRule.from_dict(data.get("match")),
            executable_path=config_data.get("executable_path"),
            runner_type=runner_type,
            deployment_strategy=strategy,
            command_args=str(config_data.get("command_args", "")),
            working_dir=config_data.get("working_dir"),
            is_pre_launch=bool(config_data.get("is_pre_launch", False)),
            is_post_launch=bool(config_data.get("is_post_launch", False)),
            auto_register=bool(data.get("auto_register", False)),
            url=str(data.get("url") or config_data.get("url") or "").strip(),
        )


@dataclass(slots=True)
class ToolConfig:
    """Aggregated tool configuration for a specific game."""

    ignored_nexus_mod_ids: set[str] = field(default_factory=set)
    ignored_exe_names: set[str] = field(default_factory=set)
    tools: list[PreconfiguredTool] = field(default_factory=list)
