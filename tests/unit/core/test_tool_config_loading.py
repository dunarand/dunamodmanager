"""Tool schema failures and sparse overlay behavior at the runtime boundary."""

from pathlib import Path

import pytest
import yaml

from dunamodmanager.core.models.enums import ToolRunnerType
from dunamodmanager.core.models.tool_config import PreconfiguredTool, validate_tools_config
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService


def write_config(root: Path, domain: str, data: object) -> Path:
    path = root / domain / "tools.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_sparse_overlay_preserves_matching_and_execution_defaults(tmp_path: Path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    write_config(
        bundled,
        "test_game",
        {
            "tools": [
                {
                    "id": "editor",
                    "name": "Editor",
                    "match": {"mod_ids": [123], "exe_names": ["editor.exe"]},
                    "config": {"runner_type": "native", "url": "https://example.test/tool"},
                    "auto_register": True,
                }
            ]
        },
    )
    overlay = write_config(
        user,
        "test_game",
        {
            "tools": [
                {
                    "id": "editor",
                    "match": {"archive_patterns": ["*editor*"]},
                    "config": {"command_args": "--custom"},
                }
            ]
        },
    )
    original = overlay.read_bytes()
    tool = ToolConfigLoader(bundled, user).load_config("test_game").tools[0]
    assert tool.match.nexus_mod_ids == ["123"]
    assert tool.match.exe_names == ["editor.exe"]
    assert tool.match.archive_patterns == ["*editor*"]
    assert tool.runner_type == ToolRunnerType.NATIVE
    assert tool.command_args == "--custom"
    assert tool.url == "https://example.test/tool"
    assert tool.auto_register
    assert overlay.read_bytes() == original


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"tools": None},
        {"ignored": {"exe_names": "helper.exe"}},
        {"tools": [{"id": "editor", "config": None}]},
        {"tools": [{"id": "editor", "config": {"is_pre_launch": "false"}}]},
        {"tools": [{"id": "editor", "exe_name": "editor.exe"}]},
        {"tools": [{"id": "editor", "config": {"arguments": []}}]},
        {"tools": [{"id": "editor", "match": {"exe_names": "editor.exe"}}]},
        {"schema_version": 2},
    ],
)
def test_malformed_overlay_is_reported_without_replacing_user_data(tmp_path: Path, data: object):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    write_config(bundled, "test_game", {"tools": [{"id": "editor", "name": "Editor"}]})
    overlay = write_config(user, "test_game", data)
    original = overlay.read_bytes()
    loader = ToolConfigLoader(bundled, user)
    with pytest.raises(ValueError, match="Invalid tool configuration") as caught:
        loader.load_config("test_game")
    assert str(overlay) in str(caught.value)
    assert overlay.read_bytes() == original
    write_config(user, "test_game", {"tools": [{"id": "editor", "name": "Custom editor"}]})
    assert loader.load_config("test_game").tools[0].name == "Custom editor"


def test_unreadable_configuration_reports_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bundled = tmp_path / "bundled"
    path = write_config(bundled, "test_game", {"tools": []})

    def denied(*args, **kwargs):
        raise PermissionError("test permission denied")

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(ValueError, match=str(path)) as caught:
        ToolConfigLoader(bundled, tmp_path / "user").load_config("test_game")
    assert isinstance(caught.value.__cause__, PermissionError)


def test_starter_example_discovers_its_entry_point(tmp_path: Path):
    example = (
        Path(__file__).resolve().parents[3] / "docs/examples/starter_plugin/tools.yaml.example"
    )
    data = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert validate_tools_config(data) == []
    bundled = tmp_path / "bundled"
    write_config(bundled, "test_game", data)
    loader = ToolConfigLoader(bundled, tmp_path / "user")
    package = tmp_path / "package"
    (package / "Tools").mkdir(parents=True)
    (package / "Tools/SampleTool.exe").write_bytes(b"MZ")
    tools = ToolDiscoveryService(config_loader=loader).discover_tools_in_staging(
        "test_game",
        "00000000-0000-0000-0000-000000000001",
        "Sample package",
        package,
        has_deployable_files=False,
    )
    assert len(tools) == 1
    assert tools[0].executable_path == "Tools/SampleTool.exe"
    assert tools[0].command_args == ""


def test_typed_configuration_rejects_invalid_runner():
    with pytest.raises(ValueError, match="runner_type"):
        PreconfiguredTool.from_dict(
            {"id": "editor", "name": "Editor", "config": {"runner_type": "unsupported"}}
        )
