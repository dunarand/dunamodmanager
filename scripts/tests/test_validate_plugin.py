"""Tests for scripts/validate_plugin.py."""

from pathlib import Path
from shutil import copyfile
from unittest.mock import patch

import pytest
import validate_plugin
import yaml
from validate_plugin import (
    main,
    validate_game_yaml,
    validate_plugin_dir,
    validate_tools_yaml,
    validate_troubleshoot_yaml,
)


def test_validate_game_yaml_valid(tmp_path: Path) -> None:
    path = tmp_path / "game.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "test_game",
                "domain_name": "testgame",
                "display_name": "Test Game",
                "deployment_rules": [
                    {"pattern": "mods/*", "strategy": "symlink", "fallback": "copy"}
                ],
            }
        ),
        encoding="utf-8",
    )
    errors = validate_game_yaml(path)
    assert errors == []


@pytest.mark.parametrize(
    ("value", "valid"), [(None, True), ("ui/icon.png", True), (" ", False), (42, False)]
)
def test_validate_game_yaml_custom_icon(
    tmp_path: Path, value: str | int | None, valid: bool
) -> None:
    path = tmp_path / "game.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "test_game",
                "domain_name": "testgame",
                "display_name": "Test Game",
                "custom_icon_path": value,
            }
        ),
        encoding="utf-8",
    )
    errors = validate_game_yaml(path)
    if valid:
        assert errors == []
    else:
        assert len(errors) == 1
        assert errors[0].startswith("custom_icon_path must be")


def test_validate_game_yaml_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "nonexistent.yaml"
    errors = validate_game_yaml(path)
    assert len(errors) == 1
    assert "Missing required file" in errors[0]


def test_validate_game_yaml_invalid_structure(tmp_path: Path) -> None:
    path = tmp_path / "game.yaml"
    path.write_text("just a string\n", encoding="utf-8")
    errors = validate_game_yaml(path)
    assert any("must be a mapping" in e for e in errors)


def test_validate_game_yaml_missing_fields(tmp_path: Path) -> None:
    path = tmp_path / "game.yaml"
    path.write_text(yaml.safe_dump({"game_id": "test"}), encoding="utf-8")
    errors = validate_game_yaml(path)
    assert any("domain_name" in e for e in errors)
    assert any("display_name" in e for e in errors)


def test_validate_game_yaml_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "game.yaml"
    # 1. Missing schema_version
    path.write_text(
        yaml.safe_dump(
            {
                "game_id": "test",
                "domain_name": "test",
                "display_name": "Test",
            }
        ),
        encoding="utf-8",
    )
    errors = validate_game_yaml(path)
    assert any("Missing required 'schema_version' field" in e for e in errors)

    # 2. Invalid schema_version type or non-positive
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "one",
                "game_id": "test",
                "domain_name": "test",
                "display_name": "Test",
            }
        ),
        encoding="utf-8",
    )
    errors = validate_game_yaml(path)
    assert any("must be a positive integer" in e for e in errors)


def test_validate_game_yaml_invalid_strategy(tmp_path: Path) -> None:
    path = tmp_path / "game.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "test",
                "domain_name": "test",
                "display_name": "Test",
                "deployment_rules": [{"pattern": "*", "strategy": "invalid_strat"}],
            }
        ),
        encoding="utf-8",
    )
    errors = validate_game_yaml(path)
    assert any("invalid strategy 'invalid_strat'" in e for e in errors)


def test_validate_troubleshoot_yaml_valid(tmp_path: Path) -> None:
    path = tmp_path / "troubleshoot.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "entry_point": "start",
                "steps": {"start": {"type": "resolution", "description": "hello"}},
            }
        ),
        encoding="utf-8",
    )
    errors = validate_troubleshoot_yaml(path)
    assert errors == []


def test_validate_troubleshoot_yaml_missing_entry(tmp_path: Path) -> None:
    path = tmp_path / "troubleshoot.yaml"
    path.write_text(yaml.safe_dump({"steps": {}}), encoding="utf-8")
    errors = validate_troubleshoot_yaml(path)
    assert any("missing 'entry_point'" in e for e in errors)


def test_validate_tools_yaml_valid(tmp_path: Path) -> None:
    path = tmp_path / "tools.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "tools": [
                    {"id": "tool_a", "name": "Tool A", "config": {"executable_path": "bin/tool"}}
                ]
            }
        ),
        encoding="utf-8",
    )
    errors = validate_tools_yaml(path)
    assert errors == []


def test_validate_plugin_dir_complete(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "my_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "my_game",
                "domain_name": "mygame",
                "display_name": "My Game",
            }
        ),
        encoding="utf-8",
    )
    (plugin_dir / "troubleshooting.yaml").write_text(
        yaml.safe_dump({"entry_point": "init", "steps": {"init": {"type": "resolution"}}}),
        encoding="utf-8",
    )
    (plugin_dir / "tools.yaml").write_text(
        yaml.safe_dump({"tools": []}),
        encoding="utf-8",
    )

    errors = validate_plugin_dir(plugin_dir)
    assert errors == []


def test_validate_plugin_dir_nonexistent(tmp_path: Path) -> None:
    errors = validate_plugin_dir(tmp_path / "missing")
    assert any("Directory not found" in e for e in errors)


def test_main_cli_all(capsys) -> None:
    from scripts.validate_plugin import PLUGINS_DIR

    bundled = [p for p in PLUGINS_DIR.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))]
    assert len(bundled) > 0, "No bundled plugins found to validate"
    with patch("sys.argv", ["validate_plugin.py", "--all"]):
        code = main()
        assert code == 0
        captured = capsys.readouterr()
        assert "All plugin configurations validated successfully" in captured.out


def test_main_cli_invalid_dir(tmp_path: Path, capsys) -> None:
    invalid_dir = tmp_path / "broken_plugin"
    invalid_dir.mkdir()
    with patch("sys.argv", ["validate_plugin.py", str(invalid_dir)]):
        code = main()
        assert code == 1


def test_validate_game_yaml_proxy_overrides_and_onboarding(tmp_path: Path) -> None:
    path = tmp_path / "game.yaml"
    # Valid unified proxy_overrides + framework_onboarding
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "test_game",
                "domain_name": "test_game",
                "display_name": "Test Game",
                "proxy_overrides": [
                    {
                        "id": "loader_one",
                        "name": "Loader One",
                        "target_dll": "winhttp",
                        "probe_patterns": ["winhttp.dll"],
                    }
                ],
                "framework_onboarding": {
                    "enabled": True,
                    "rule_id": "loader_one",
                    "title": "Loader Setup",
                },
            }
        ),
        encoding="utf-8",
    )
    assert validate_game_yaml(path) == []

    # Invalid rule_id reference in framework_onboarding
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "test_game",
                "domain_name": "test_game",
                "display_name": "Test Game",
                "proxy_overrides": [
                    {
                        "id": "loader_one",
                        "name": "Loader One",
                        "target_dll": "winhttp",
                    }
                ],
                "framework_onboarding": {
                    "enabled": True,
                    "rule_id": "unknown_rule",
                },
            }
        ),
        encoding="utf-8",
    )
    errors = validate_game_yaml(path)
    assert any("not found in proxy_overrides" in e for e in errors)


def test_validate_game_yaml_archive_transforms_closed_schema_and_indentation_hint(
    tmp_path: Path,
) -> None:
    path = tmp_path / "game.yaml"

    # Misindented 'missing_all' placed at archive_transforms rule level
    raw_yaml = """
schema_version: 1
game_id: "test_game"
domain_name: "test_game"
display_name: "Test Game"
archive_transforms:
  - id: "test_rule"
    name: "Test Rule"
    when:
      has_any:
        - "Mods/**"
    missing_all:
      - "Data/**"
    route:
      - match: "Mods/**"
        to: "Data/Mods"
"""
    path.write_text(raw_yaml.strip(), encoding="utf-8")
    errors = validate_game_yaml(path)
    assert any("contains unknown field 'missing_all'" in e for e in errors)
    assert any("Check indentation — did you mean to place this under 'when'?" in e for e in errors)

    # Unknown top-level field
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "test_game",
                "domain_name": "test_game",
                "display_name": "Test Game",
                "bogus_top_level": "value",
            }
        ),
        encoding="utf-8",
    )
    top_level_errors = validate_game_yaml(path)
    assert any("contains unknown field 'bogus_top_level'" in e for e in top_level_errors)


def write_game(path: Path, **overrides: object) -> Path:
    content = {
        "schema_version": 1,
        "game_id": "test_game",
        "domain_name": "test_game",
        "display_name": "Test Game",
        **overrides,
    }
    path.write_text(yaml.safe_dump(content), encoding="utf-8")
    return path


@pytest.mark.parametrize("app_id", [123456, True, ["123456"]])
def test_game_rejects_non_string_steam_app_id(tmp_path: Path, app_id: object) -> None:
    path = write_game(tmp_path / "game.yaml", steam_app_id=app_id)
    assert any(
        "steam_app_id must be a string or null" in error for error in validate_game_yaml(path)
    )


@pytest.mark.parametrize("list_form", [False, True])
def test_game_validates_deployment_target_references_and_paths(
    tmp_path: Path, list_form: bool
) -> None:
    config_root = {"label": "User Config", "path": "$XDG_CONFIG_HOME/test_game"}
    roots = [{"id": "user_config", **config_root}] if list_form else {"user_config": config_root}
    rule = {"pattern": "*.ini", "strategy": "copy"}
    path = tmp_path / "game.yaml"
    write_game(
        path,
        target_roots=roots,
        deployment_rules=[
            {**rule, "target_root": "user_config"},
            {**rule, "target_root": "game_root"},
        ],
    )
    assert validate_game_yaml(path) == []

    bad_root = {"label": "User Config", "path": ["test_game"]}
    bad_roots = [{"id": "user_config", **bad_root}] if list_form else {"user_config": bad_root}
    write_game(
        path,
        target_roots=bad_roots,
        deployment_rules=[{**rule, "target_root": "unknown_root"}],
    )
    errors = validate_game_yaml(path)
    assert any(
        "target_roots[" in error and ".path must be a string or null" in error for error in errors
    )
    assert any("target_root references unknown root 'unknown_root'" in error for error in errors)


def test_game_validates_proton_target_for_a_native_root(tmp_path: Path) -> None:
    roots = {
        "user_mods": {
            "label": "User Mods",
            "native_path": "$XDG_DATA_HOME/test_game/Mods",
            "proton_target": "proton_mods",
        },
        "proton_mods": {"label": "Proton Mods", "path": "%LOCALAPPDATA%/test_game/Mods"},
    }
    path = write_game(tmp_path / "game.yaml", target_roots=roots)
    assert validate_game_yaml(path) == []

    roots["user_mods"]["proton_target"] = "missing"
    write_game(path, target_roots=roots)
    assert any(
        ".proton_target must name a declared leaf target root" in error
        for error in validate_game_yaml(path)
    )

    roots["user_mods"]["proton_target"] = "proton_mods"
    del roots["proton_mods"]["path"]
    write_game(path, target_roots=roots)
    assert any(
        ".path must specify the alternate location" in error for error in validate_game_yaml(path)
    )


@pytest.mark.parametrize("guard", ["has_all", "missing_any"])
def test_game_rejects_archive_guards_ignored_by_runtime(tmp_path: Path, guard: str) -> None:
    path = write_game(
        tmp_path / "game.yaml",
        archive_transforms=[
            {"id": "route_mods", "name": "Route mods", "when": {guard: ["Mods/**"]}}
        ],
    )
    assert any(
        f".when contains unknown field '{guard}'" in error for error in validate_game_yaml(path)
    )


@pytest.mark.parametrize(
    "configuration",
    [
        {"step_size": "banana"},
        {"step_size": None},
        {"step_size": True},
        {"step_size": 0},
        {"backup_retention": -1},
        {"entry_mapping": []},
        {"hardcoded_masters": None},
        {"medium_plugins_supported": "yes"},
        {"full_plugin_limit": True},
        {"light_plugin_limit": "1024"},
        {"medium_plugin_limit": None},
    ],
)
def test_rejects_invalid_deploy_order_values(tmp_path: Path, configuration: dict) -> None:
    path = write_game(tmp_path / "game.yaml", deploy_order={"enabled": True, **configuration})
    errors = validate_game_yaml(path)
    assert errors
    assert any("deploy_order" in error for error in errors)


def test_supported_game_configuration_agrees_with_runtime(tmp_path: Path) -> None:
    from dunamodmanager.core.plugins.models import ArchiveTransformMapping, DeployOrderConfig

    order = {
        "enabled": True,
        "step_size": 3,
        "backup_retention": 2,
        "entry_mapping": {"name": "id"},
        "medium_plugins_supported": True,
        "full_plugin_limit": 200,
        "light_plugin_limit": 1024,
        "medium_plugin_limit": 128,
    }
    route = {"match": "Mods/**", "to": "Data/Mods", "exclude": ["Mods/readme.txt"]}
    path = write_game(
        tmp_path / "game.yaml",
        deploy_order=order,
        archive_transforms=[{"id": "route_mods", "name": "Route mods", "route": [route]}],
    )
    assert validate_game_yaml(path) == []
    parsed_order = DeployOrderConfig.from_dict(order)
    assert parsed_order.enabled and parsed_order.step_size == 3
    assert parsed_order.entry_mapping == {"name": "id"}
    parsed_route = ArchiveTransformMapping.from_dict(route)
    assert parsed_route.exclude == ["Mods/readme.txt"]
    assert parsed_route.to_dict()["exclude"] == route["exclude"]


@pytest.mark.parametrize(
    "configuration",
    [
        {"deployment_rules": [{"pattern": "Mods/**", "strategy": ["copy"]}]},
        {"deployment_rules": [{"pattern": "Mods/**", "strategy": "copy", "fallback": []}]},
        {"deploy_order": {"strategy": []}},
        {"deploy_order": {"rule": {}}},
        {"launch_method": []},
        {"launch_targets": [{"id": "custom", "name": "Custom", "runner": []}]},
    ],
)
def test_unhashable_enum_values_report_errors(tmp_path: Path, configuration: dict) -> None:
    assert validate_game_yaml(write_game(tmp_path / "game.yaml", **configuration))


@pytest.mark.parametrize("config", [[], None, {"runner_type": []}, {"deployment_strategy": {}}])
def test_tools_rejects_runtime_incompatible_config(tmp_path: Path, config: object) -> None:
    path = tmp_path / "tools.yaml"
    path.write_text(
        yaml.safe_dump({"tools": [{"id": "test_tool", "name": "Test tool", "config": config}]})
    )
    errors = validate_tools_yaml(path)
    assert errors
    assert any("config" in error for error in errors)


def test_tools_configuration_agrees_with_runtime(tmp_path: Path) -> None:
    from dunamodmanager.core.models.tool_config import PreconfiguredTool

    tool = {
        "id": "test_tool",
        "name": "Test tool",
        "match": {"mod_ids": [123], "exe_names": ["tool.exe"]},
        "config": {"executable_path": "bin/tool.exe", "runner_type": "native"},
    }
    path = tmp_path / "tools.yaml"
    path.write_text(yaml.safe_dump({"tools": [tool]}))
    assert validate_tools_yaml(path) == []
    parsed = PreconfiguredTool.from_dict(tool)
    assert parsed.executable_path == "bin/tool.exe"
    assert parsed.match.nexus_mod_ids == ["123"]


@pytest.mark.parametrize(
    "step",
    [
        {"type": "question", "options": [1]},
        {"type": "question", "options": None},
        {"type": "branch", "conditions": ["bad"]},
        {"type": "resolution", "actions": [1]},
        {"type": "resolution", "severity": []},
        {"type": "action", "params": []},
    ],
)
def test_troubleshoot_rejects_nested_runtime_incompatibilities(tmp_path: Path, step: dict) -> None:
    path = tmp_path / "troubleshoot.yaml"
    path.write_text(yaml.safe_dump({"entry_point": "start", "steps": {"start": step}}))
    assert validate_troubleshoot_yaml(path)


def test_troubleshooting_configuration_agrees_with_runtime(tmp_path: Path) -> None:
    from dunamodmanager.core.troubleshooting.models import TroubleshootConfig

    config = {
        "entry_point": "start",
        "steps": {
            "start": {
                "type": "question",
                "options": [{"id": "continue", "label": "Continue", "next": "done"}],
            },
            "done": {
                "type": "resolution",
                "actions": [{"type": "open_url", "url": "https://example.invalid"}],
            },
        },
    }
    path = tmp_path / "troubleshoot.yaml"
    path.write_text(yaml.safe_dump(config))
    assert validate_troubleshoot_yaml(path) == []
    parsed = TroubleshootConfig.from_dict(config)
    assert parsed.steps["start"].options[0].next == "done"
    assert parsed.steps["done"].actions[0].url == "https://example.invalid"


def test_empty_reference_sets_do_not_disable_validation(tmp_path: Path) -> None:
    path = write_game(
        tmp_path / "game.yaml",
        framework_onboarding={"enabled": True, "rule_id": "missing", "checks": []},
        active_launch_target="missing",
    )
    errors = validate_game_yaml(path)
    assert any("not found in proxy_overrides" in error for error in errors)
    assert any("active_launch_target" in error for error in errors)


@pytest.mark.parametrize(
    "configuration",
    [
        {"active_launch_target": "steam"},
        {"launch_method": "proton", "steam_app_id": "123", "active_launch_target": "vanilla"},
        {
            "framework_onboarding": {
                "enabled": True,
                "rule_id": "legacy",
                "checks": [{"target_dll": "loader.dll"}],
            }
        },
    ],
)
def test_supported_synthesized_references_are_valid(tmp_path: Path, configuration: dict) -> None:
    assert validate_game_yaml(write_game(tmp_path / "game.yaml", **configuration)) == []


def test_cli_validates_exact_file_without_requiring_sibling_game(tmp_path: Path, capsys) -> None:
    path = tmp_path / "tools.yaml"
    path.write_text("tools: []\n")
    with patch("sys.argv", ["validate_plugin.py", str(path)]):
        assert main() == 0
    assert "validated successfully" in capsys.readouterr().out


def test_cli_rejects_missing_and_unsupported_file_targets(tmp_path: Path, capsys) -> None:
    write_game(tmp_path / "game.yaml")
    unsupported = tmp_path / "notes.yaml"
    unsupported.write_text("{}\n")
    for target in (tmp_path / "nonexistent.yaml", unsupported):
        with patch("sys.argv", ["validate_plugin.py", str(target)]):
            assert main() == 1
        assert "validated successfully" not in capsys.readouterr().out


def test_cli_empty_discovery_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(validate_plugin, "PLUGINS_DIR", tmp_path)
    with patch("sys.argv", ["validate_plugin.py", "--all"]):
        assert main() == 1
    assert "No plugin directories found" in capsys.readouterr().err


def test_all_reports_errors_across_multiple_plugins(tmp_path: Path, monkeypatch, capsys) -> None:
    for name, strategy in (("one", []), ("two", "unsupported")):
        directory = tmp_path / name
        directory.mkdir()
        write_game(
            directory / "game.yaml", deployment_rules=[{"pattern": "Mods/**", "strategy": strategy}]
        )
    monkeypatch.setattr(validate_plugin, "PLUGINS_DIR", tmp_path)
    with patch("sys.argv", ["validate_plugin.py", "--all"]):
        assert main() == 1
    output = capsys.readouterr()
    assert str(tmp_path / "one/game.yaml") in output.err
    assert str(tmp_path / "two/game.yaml") in output.err
    assert "invalid strategy" in output.err


@pytest.mark.parametrize(
    "field",
    ["deployment_rules", "proxy_overrides", "archive_transforms", "launch_targets", "exe_names"],
)
def test_explicit_null_runtime_collections_are_rejected(tmp_path: Path, field: str) -> None:
    errors = validate_game_yaml(write_game(tmp_path / "game.yaml", **{field: None}))
    assert errors
    assert any(field in error for error in errors)


def test_yaml_read_failure_is_a_contextual_error(tmp_path: Path, monkeypatch) -> None:
    path = write_game(tmp_path / "game.yaml")

    def denied_read(self: Path, *args, **kwargs):
        raise PermissionError("isolated permission denial")

    monkeypatch.setattr("dunamodmanager.core.plugins.validation.load_mapping", denied_read)
    errors = validate_game_yaml(path)
    assert errors
    assert any("game.yaml" in error and "permission denial" in error for error in errors)


def test_troubleshoot_rejects_dangling_next_reference(tmp_path: Path) -> None:
    path = tmp_path / "troubleshoot.yaml"
    path.write_text(
        yaml.safe_dump(
            {"entry_point": "start", "steps": {"start": {"type": "action", "next": "missing"}}}
        )
    )
    errors = validate_troubleshoot_yaml(path)
    assert any("next must reference a defined step" in error for error in errors)


@pytest.mark.parametrize(
    ("step", "error_fragment"),
    [
        ({"type": "action", "next": "done"}, ".tool None is not a recognized action tool"),
        ({"type": "action", "tool": "gamelogs_parser", "next": "done"}, ".tool 'gamelogs_parser'"),
        (
            {"type": "action", "tool": "verify_deployments", "next_step": "done"},
            "unknown field 'next_step'",
        ),
        ({"type": "question", "options": [{"next": "done"}]}, ".options[0].id"),
        ({"type": "question", "options": [{"id": "choice"}]}, ".options[0].next"),
        ({"type": "resolution", "severity": "fatal"}, ".severity must be"),
        ({"type": "resolution", "actions": [{}]}, ".actions[0].type"),
        ({"type": "resolution", "actions": [{"type": "bogus"}]}, ".actions[0].type"),
        (
            {"type": "resolution", "actions": [{"type": "navigate_view"}]},
            ".actions[0].target must be a non-empty string for navigate_view actions",
        ),
        (
            {"type": "resolution", "actions": [{"type": "navigate_view", "target": "   "}]},
            ".actions[0].target must be a non-empty string for navigate_view actions",
        ),
        (
            {"type": "resolution", "actions": [{"type": "launch_tool", "tool_id": "editor"}]},
            "unknown field 'tool_id'",
        ),
        (
            {"type": "custom_python", "function": "inspect", "module": "hooks.py"},
            ".module must be a Python identifier",
        ),
        ({"type": "custom_python"}, ".function must be a Python identifier"),
        ({"type": "bisector"}, ".on_complete must reference a defined step"),
        (
            {"type": "bisector", "on_complete": "missing"},
            ".on_complete must reference a defined step",
        ),
    ],
)
def test_troubleshoot_rejects_invalid_step_fields(
    tmp_path: Path, step: dict, error_fragment: str
) -> None:
    path = tmp_path / "troubleshoot.yaml"
    path.write_text(
        yaml.safe_dump(
            {"entry_point": "start", "steps": {"start": step, "done": {"type": "resolution"}}}
        ),
        encoding="utf-8",
    )
    assert any(error_fragment in error for error in validate_troubleshoot_yaml(path))


def test_troubleshoot_rejects_unknown_top_level_fields(tmp_path: Path) -> None:
    path = tmp_path / "troubleshoot.yaml"
    path.write_text(
        "entry_point: done\nsteps: {done: {type: resolution}}\nnodes: {}\n", encoding="utf-8"
    )
    assert validate_troubleshoot_yaml(path) == ["troubleshoot.yaml contains unknown field 'nodes'"]


def test_shared_troubleshoot_reference_validates_the_referenced_graph(tmp_path: Path) -> None:
    game = tmp_path / "test_game"
    game.mkdir()
    reference = game / "troubleshoot.yaml"
    reference.write_text("workflow: shared_loader\n", encoding="utf-8")
    assert any(
        "unknown shared workflow" in error for error in validate_troubleshoot_yaml(reference)
    )

    shared = tmp_path / "_workflows" / "shared_loader"
    shared.mkdir(parents=True)
    template = shared / "troubleshoot.yaml"
    template.write_text(
        "entry_point: ready\nsteps: {ready: {type: resolution}}\n", encoding="utf-8"
    )
    assert validate_troubleshoot_yaml(reference) == []

    template.write_text("workflow: shared_loader\n", encoding="utf-8")
    assert any("entry_point" in error for error in validate_troubleshoot_yaml(reference))
    assert validate_troubleshoot_yaml(template)

    reference.write_text("workflow: ../test_game\n", encoding="utf-8")
    assert any(
        "unknown shared workflow" in error for error in validate_troubleshoot_yaml(reference)
    )

    reference.write_text("workflow: shared_loader\nsteps: {}\n", encoding="utf-8")
    assert any("only a reference" in error for error in validate_troubleshoot_yaml(reference))


def test_starter_plugin_examples_validate_as_plugin_directory(tmp_path: Path) -> None:
    starter = validate_plugin.ROOT / "docs" / "examples" / "starter_plugin"
    archetypes = sorted(starter.glob("*_game.example.yaml"))
    assert len(archetypes) == 7

    for archetype in archetypes:
        plugin_dir = tmp_path / archetype.stem
        plugin_dir.mkdir()
        copyfile(archetype, plugin_dir / "game.yaml")
        copyfile(starter / "tools.yaml.example", plugin_dir / "tools.yaml")
        copyfile(starter / "troubleshoot.yaml.example", plugin_dir / "troubleshoot.yaml")
        (plugin_dir / "translations").mkdir()
        copyfile(
            starter / "translations" / "en-US.json.example",
            plugin_dir / "translations" / "en-US.json",
        )
        assert validate_plugin_dir(plugin_dir) == [], f"{archetype.name} failed validation"


def test_validate_game_yaml_launch_targets(tmp_path: Path) -> None:
    """Verify validate_game_yaml checks launch_targets and active_launch_target."""
    from scripts.validate_plugin import validate_game_yaml

    game_yaml = tmp_path / "game.yaml"

    # 1. Valid targets & active target
    valid_content = """
schema_version: 1
game_id: "testgame"
domain_name: "testgame"
display_name: "Test Game"
launch_method: "proton"
active_launch_target: "loader"
launch_targets:
  - id: "loader"
    name: "Loader Target"
    runner: "proton"
    executable: "loader.exe"
    default: true
  - id: "vanilla"
    name: "Vanilla Target"
    runner: "steam"
"""
    game_yaml.write_text(valid_content.strip(), encoding="utf-8")
    assert validate_game_yaml(game_yaml) == []

    # 2. Invalid launch_method
    invalid_method = valid_content.replace(
        'launch_method: "proton"', 'launch_method: "invalid_method"'
    )
    game_yaml.write_text(invalid_method.strip(), encoding="utf-8")
    errors = validate_game_yaml(game_yaml)
    assert any("invalid 'invalid_method'" in e for e in errors)

    # 3. Unknown field in target
    unknown_field = valid_content + "    unknown_target_key: 123\n"
    game_yaml.write_text(unknown_field.strip(), encoding="utf-8")
    errors = validate_game_yaml(game_yaml)
    assert any("unknown field 'unknown_target_key'" in e for e in errors)

    # 4. Duplicate target ID
    dup_id = """
schema_version: 1
game_id: "testgame"
domain_name: "testgame"
display_name: "Test Game"
launch_targets:
  - id: "dup"
    name: "Target 1"
  - id: "dup"
    name: "Target 2"
"""
    game_yaml.write_text(dup_id.strip(), encoding="utf-8")
    errors = validate_game_yaml(game_yaml)
    assert any("duplicate target id 'dup'" in e for e in errors)

    # 5. Invalid runner
    invalid_runner = """
schema_version: 1
game_id: "testgame"
domain_name: "testgame"
display_name: "Test Game"
launch_targets:
  - id: "target1"
    name: "Target 1"
    runner: "invalid_runner"
"""
    game_yaml.write_text(invalid_runner.strip(), encoding="utf-8")
    errors = validate_game_yaml(game_yaml)
    assert any("invalid runner 'invalid_runner'" in e for e in errors)

    # 6. active_launch_target not matching declared targets
    mismatch_active = """
schema_version: 1
game_id: "testgame"
domain_name: "testgame"
display_name: "Test Game"
active_launch_target: "non_existent"
launch_targets:
  - id: "target1"
    name: "Target 1"
"""
    game_yaml.write_text(mismatch_active.strip(), encoding="utf-8")
    errors = validate_game_yaml(game_yaml)
    assert any("does not match any declared target id" in e for e in errors)

    # 7. Explicit targets replace synthesized ones; vanilla must be declared here.
    vanilla_active = """
schema_version: 1
game_id: "testgame"
domain_name: "testgame"
display_name: "Test Game"
active_launch_target: "vanilla"
launch_targets:
  - id: "target1"
    name: "Target 1"
"""
    game_yaml.write_text(vanilla_active.strip(), encoding="utf-8")
    assert any("active_launch_target" in error for error in validate_game_yaml(game_yaml))
    declared_vanilla = vanilla_active.replace('id: "target1"', 'id: "vanilla"')
    game_yaml.write_text(declared_vanilla.strip(), encoding="utf-8")
    assert validate_game_yaml(game_yaml) == []


@pytest.mark.parametrize(
    "preparation", [[], ["prepare_assets"], ["prepare_assets", "compile_data"]]
)
def test_launch_target_preparation_round_trips_valid_ids(tmp_path: Path, preparation: list) -> None:
    from dunamodmanager.core.plugins.models import LaunchTarget

    target = {
        "id": "modded",
        "name": "Prepared game",
        "runner": "proton",
        "executable": "bin/game.exe",
        "pre_launch_tools": preparation,
    }
    path = write_game(tmp_path / "game.yaml", launch_targets=[target])
    (tmp_path / "tools.yaml").write_text(
        yaml.safe_dump({"tools": [{"id": tool_id, "name": tool_id} for tool_id in preparation]}),
        encoding="utf-8",
    )
    assert validate_plugin_dir(tmp_path) == []
    assert validate_game_yaml(path) == []
    parsed = LaunchTarget.from_dict(target)
    assert parsed.pre_launch_tools == preparation
    assert parsed.to_dict()["pre_launch_tools"] == preparation


@pytest.mark.parametrize("sibling_yaml", [None, "tools: [{id: another_tool, name: Another Tool}]"])
def test_launch_target_rejects_undeclared_tool_preset(
    tmp_path: Path, sibling_yaml: str | None
) -> None:
    target = {"id": "modded", "name": "Prepared game", "pre_launch_tools": ["prepare_assets"]}
    path = write_game(tmp_path / "game.yaml", launch_targets=[target])
    if sibling_yaml is not None:
        (tmp_path / "tools.yaml").write_text(sibling_yaml, encoding="utf-8")

    expected = "launch_targets[0].pre_launch_tools references unknown preset 'prepare_assets'"
    assert any(expected in error for error in validate_plugin_dir(tmp_path))
    assert any(expected in error for error in validate_game_yaml(path))


@pytest.mark.parametrize(
    "preparation",
    [
        None,
        "prepare_assets",
        {"prepare_assets": True},
        [""],
        ["   "],
        [False],
        [1],
        ["prepare_assets", "prepare_assets"],
        [["prepare_assets"]],
        [{"id": "prepare_assets"}],
        ["prepare_assets", {"id": ["compile_data"]}],
    ],
)
def test_launch_target_rejects_malformed_preparation_ids(
    tmp_path: Path, preparation: object
) -> None:
    from dunamodmanager.core.plugins.models import LaunchTarget

    target = {"id": "modded", "name": "Prepared game", "pre_launch_tools": preparation}
    path = write_game(tmp_path / "game.yaml", launch_targets=[target])
    errors = validate_game_yaml(path)
    assert errors
    assert any("launch_targets[0]" in error and "pre_launch_tools" in error for error in errors)
    with pytest.raises(ValueError):
        LaunchTarget.from_dict(target)


@pytest.mark.parametrize(
    "data",
    [
        {"tools": [{"id": "editor", "name": "Editor", "exe_name": "editor.exe"}]},
        {"tools": [{"id": "editor", "name": "Editor", "runtime": "proton"}]},
        {"tools": [{"id": "editor", "name": "Editor", "relative_path": "bin/editor.exe"}]},
        {"tools": [{"id": "editor", "name": "Editor", "arguments": []}]},
        {"ignored": {"exe_names": "helper.exe"}},
        {"tools": [{"id": "editor", "name": "Editor", "match": {"exe_name": "editor.exe"}}]},
        {"tools": [{"id": "editor", "name": "Editor", "config": {"arguments": []}}]},
    ],
)
def test_tools_rejects_unsupported_fields_and_malformed_ignored_lists(tmp_path: Path, data):
    path = tmp_path / "tools.yaml"
    path.write_text(yaml.safe_dump(data))
    assert validate_tools_yaml(path)


def test_game_yaml_rejects_blank_steam_app_id_negative_limits_and_bad_target_roots(
    tmp_path: Path,
) -> None:
    path = write_game(
        tmp_path / "game.yaml",
        steam_app_id="   ",
        deploy_order={"enabled": True, "full_plugin_limit": -1},
        target_roots=[
            {"id": "cfg", "label": "", "default": "yes"},
            {"id": "cfg", "label": "Duplicate"},
        ],
    )
    errors = validate_game_yaml(path)
    assert any("steam_app_id must be a non-empty string" in e for e in errors)
    assert any("deploy_order.full_plugin_limit must be at least 0" in e for e in errors)
    assert any("missing required non-empty string 'label'" in e for e in errors)
    assert any("default must be a boolean" in e for e in errors)
    assert any("duplicates target_roots id 'cfg'" in e for e in errors)


def test_cli_yaml_syntax_error_identifies_file_and_line(tmp_path: Path, capsys) -> None:
    path = tmp_path / "game.yaml"
    path.write_text("name: Example\ndeployment_rules: [value\n")
    with patch("sys.argv", ["validate_plugin.py", str(path)]):
        assert main() == 1
    output = capsys.readouterr()
    assert f"{path}:3:1: error:" in output.err
    assert "validated successfully" not in output.out


def test_bundled_tools_yaml_rejects_any_i18n_tool_name(tmp_path: Path, monkeypatch) -> None:
    import validate_plugin

    plugins_dir = tmp_path / "plugins"
    tools_path = plugins_dir / "example_game" / "tools.yaml"
    tools_path.parent.mkdir(parents=True)
    tools_path.write_text(
        'tools:\n  - name: "i18n:ui.common.btn_save"\n    description: "i18n:local.desc"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(validate_plugin, "PLUGINS_DIR", plugins_dir)
    errors = validate_plugin.bundled_message_errors(tools_path)
    assert any("requires a literal tool name" in err for err in errors)


def test_hook_literals_distinguish_display_copy_from_identifiers(tmp_path):
    from scripts.plugin_messages import hook_literals

    hook = tmp_path / "test_hooks.py"
    hook.write_text(
        "result = {'title': 'Untranslated', 'id':'target', 'description': ctx.translate('local.info')}\n"
        "return_value = StepResult.resolution(label=f'Fix {item}')\n"
    )
    assert sorted(hook_literals(hook)) == [(1, "Untranslated"), (2, "Fix {}")]


def test_validate_bundled_index_detects_missing_and_stale_index(tmp_path: Path) -> None:
    import validate_plugin

    plugins_dir = tmp_path / "plugins"
    game_dir = plugins_dir / "sample_game"
    game_dir.mkdir(parents=True)
    (game_dir / "game.yaml").write_text(
        'domain_name: "sample_game"\ngame_id: "Sample Game"\ndisplay_name: "Sample Game"\n',
        encoding="utf-8",
    )

    missing_errors = validate_plugin.validate_bundled_index(plugins_dir)
    assert any("Missing bundled plugin index" in err for err in missing_errors)

    validate_plugin.write_bundled_index(plugins_dir)
    assert validate_plugin.validate_bundled_index(plugins_dir) == []

    (game_dir / "game.yaml").write_text(
        'domain_name: "sample_game"\ngame_id: "Sample Game"\ndisplay_name: "Renamed Game"\n',
        encoding="utf-8",
    )
    stale_errors = validate_plugin.validate_bundled_index(plugins_dir)
    assert any("Stale bundled plugin index" in err for err in stale_errors)
