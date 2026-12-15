"""Behavioral coverage for package selection and executable readiness."""

from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import ToolRunnerType
from dunamodmanager.core.models.tool_config import PreconfiguredTool, ToolConfig, ToolMatchRule
from dunamodmanager.core.models.tool_readiness import ExecutionReadiness, inspect_executable
from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService

UID = str(UUID(int=1))


def service(presets=(), ignored=()):
    cfg = ToolConfig(tools=list(presets), ignored_exe_names=set(ignored))
    return ToolDiscoveryService(SimpleNamespace(load_config=lambda game: cfg))


def test_package_and_library_select_same_distinct_entry_points(tmp_path, monkeypatch):
    package = tmp_path / f"Editor_{UID}"
    package.mkdir()
    for name in ("Editor.exe", "Editor.CLI.exe", "helper.exe"):
        (package / name).write_bytes(b"MZtest")
    presets = [
        PreconfiguredTool(
            "gui",
            "Editor",
            match=ToolMatchRule(archive_patterns=["*Editor*"], exe_names=["Editor.exe"]),
        ),
        PreconfiguredTool("cli", "Editor CLI", match=ToolMatchRule(exe_names=["Editor.CLI.exe"])),
    ]
    discovery = service(presets)
    monkeypatch.setattr(config, "get_game_staging_dir", lambda game: tmp_path)
    from dunamodmanager.core.plugins import plugin_registry

    monkeypatch.setattr(plugin_registry, "find_plugin", lambda game: None)
    per_package = discovery.discover_tools_in_staging("test_game", UID, "Editor", package, False)
    library = discovery.discover_all_staged_tools("test_game")
    assert [(t.tool_id, t.executable_path) for t in library] == [
        (t.tool_id, t.executable_path) for t in per_package
    ]
    assert {t.executable_path for t in library} == {"Editor.exe", "Editor.CLI.exe"}
    assert len({t.tool_id for t in library}) == 2
    (package / "Editor.exe").unlink()
    remaining = discovery.discover_tools_in_staging("test_game", UID, "Editor", package, False)
    assert [(t.name, t.executable_path) for t in remaining] == [
        ("Editor (Editor.CLI)", "Editor.CLI.exe")
    ]


def test_identity_only_requires_unambiguous_entry_point(tmp_path, monkeypatch):
    preset = PreconfiguredTool("editor", "Editor", match=ToolMatchRule(nexus_mod_ids=["42"]))
    discovery = service([preset])
    monkeypatch.setattr(discovery, "_configured_nexus_id", lambda game, uid: "42")
    (tmp_path / "main.exe").write_bytes(b"MZtest")
    assert [
        t.name
        for t in discovery.discover_tools_in_staging("test_game", UID, "Package", tmp_path, False)
    ] == ["Editor"]
    (tmp_path / "helper.exe").write_bytes(b"MZtest")
    assert discovery.discover_tools_in_staging("test_game", UID, "Package", tmp_path, False) == []


def test_same_basename_tools_have_stable_distinct_ids_and_ignore_helpers(tmp_path):
    for directory in ("one", "two"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "tool.exe").write_bytes(b"MZtest")
    (tmp_path / "helper.exe").write_bytes(b"MZtest")
    discovery = service(ignored=["helper.exe"])
    first = discovery.discover_tools_in_staging("test_game", UID, "Package", tmp_path, False)
    again = discovery.discover_tools_in_staging("test_game", UID, "Package", tmp_path, False)
    assert len(first) == len({t.tool_id for t in first}) == 2
    assert {t.executable_path for t in first} == {"one/tool.exe", "two/tool.exe"}
    assert [t.tool_id for t in first] == [t.tool_id for t in again]


def test_ignored_or_escaping_explicit_executable_is_never_selected(tmp_path):
    (tmp_path / "helper.exe").write_bytes(b"MZtest")
    preset = PreconfiguredTool(
        "editor",
        "Editor",
        match=ToolMatchRule(archive_patterns=["*"]),
        executable_path="helper.exe",
    )
    assert (
        service([preset], ["helper.exe"]).discover_tools_in_staging(
            "test_game", UID, "Package", tmp_path, False
        )
        == []
    )
    preset.executable_path = "../outside.exe"
    assert (
        service([preset]).discover_tools_in_staging("test_game", UID, "Package", tmp_path, False)
        == []
    )


def test_native_preset_discovered_without_windows_binary(tmp_path):
    script = tmp_path / "run.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    preset = PreconfiguredTool(
        "native",
        "Native",
        match=ToolMatchRule(exe_names=["run.sh"]),
        runner_type=ToolRunnerType.NATIVE,
    )
    found = service([preset]).discover_tools_in_staging(
        "test_game", UID, "Package", tmp_path, False
    )
    assert len(found) == 1
    assert found[0].runner_type == ToolRunnerType.NATIVE
    assert inspect_executable(script, found[0].runner_type) == ExecutionReadiness.NOT_EXECUTABLE
    script.chmod(0o700)
    assert inspect_executable(script, found[0].runner_type) == ExecutionReadiness.READY


@pytest.mark.parametrize(
    ("content", "mode", "expected"),
    [
        (b"#!/bin/sh\nexit 0", 0o600, ExecutionReadiness.NOT_EXECUTABLE),
        (b"exit 0", 0o700, ExecutionReadiness.MISSING_SHEBANG),
        (b"#!/missing/interpreter\n", 0o700, ExecutionReadiness.MISSING_INTERPRETER),
        (
            b"#!/usr/bin/env missing_test_interpreter\n",
            0o700,
            ExecutionReadiness.MISSING_INTERPRETER,
        ),
        (b"#!/bin/sh\nexit 0", 0o700, ExecutionReadiness.READY),
    ],
)
def test_native_readiness_distinguishes_failures(tmp_path, content, mode, expected):
    script = tmp_path / "run.sh"
    script.write_bytes(content)
    script.chmod(mode)
    assert inspect_executable(script, ToolRunnerType.NATIVE) == expected
    assert script.stat().st_mode & 0o777 == mode


def test_missing_malformed_and_unreadable_binaries(tmp_path, monkeypatch):
    executable = tmp_path / "tool.exe"
    assert (
        inspect_executable(executable, ToolRunnerType.PROTON)
        == ExecutionReadiness.MISSING_EXECUTABLE
    )
    executable.write_bytes(b"broken")
    assert (
        inspect_executable(executable, ToolRunnerType.PROTON) == ExecutionReadiness.INVALID_BINARY
    )

    def denied(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "open", denied)
    assert inspect_executable(executable, ToolRunnerType.PROTON) == ExecutionReadiness.UNREADABLE


def test_native_package_identity_does_not_select_documentation(tmp_path):
    (tmp_path / "README.md").write_text("Instructions")
    preset = PreconfiguredTool(
        "native",
        "Native",
        match=ToolMatchRule(archive_patterns=["*Package*"]),
        runner_type=ToolRunnerType.NATIVE,
    )
    discovery = service([preset])
    assert discovery.discover_tools_in_staging("test_game", UID, "Package", tmp_path, False) == []
    (tmp_path / "run.sh").write_text("#!/bin/sh\nexit 0\n")
    assert [
        t.executable_path
        for t in discovery.discover_tools_in_staging("test_game", UID, "Package", tmp_path, False)
    ] == ["run.sh"]


@pytest.mark.parametrize("shebang", ["#!/bin/sh\r\n", "#!/usr/bin/env python3 -u\n", "#!/tmp\n"])
def test_native_shebang_requires_kernel_compatible_interpreter(tmp_path, shebang):
    script = tmp_path / "run.sh"
    script.write_bytes(shebang.encode())
    script.chmod(0o700)
    assert (
        inspect_executable(script, ToolRunnerType.NATIVE) == ExecutionReadiness.MISSING_INTERPRETER
    )


def test_native_env_split_string_interpreter(tmp_path):
    script = tmp_path / "run.sh"
    script.write_text("#!/usr/bin/env -S sh -e\nexit 0\n")
    script.chmod(0o700)
    assert inspect_executable(script, ToolRunnerType.NATIVE) == ExecutionReadiness.READY


def test_package_scan_preserves_existing_registration_settings(
    isolated_db, tmp_path, register_test_mod
):
    db = isolated_db
    from dunamodmanager.core.models.tool import Tool

    uid = register_test_mod(db, "42")
    package = tmp_path / "package"
    package.mkdir()
    (package / "editor.exe").write_bytes(b"MZtest")
    db.tools.save_tool(
        Tool(
            f"{uid}_editor",
            "test_game",
            "Custom Editor",
            "editor.exe",
            mod_uid=uid,
            command_args="--custom",
            working_dir="custom",
            is_post_launch=True,
        )
    )
    preset = PreconfiguredTool(
        "editor", "Editor", match=ToolMatchRule(exe_names=["editor.exe"]), auto_register=True
    )
    discovery = service([preset])
    discovery.db = db
    result = discovery.discover_tools_in_staging("test_game", uid, "Package", package, False)
    assert len(result) == 1
    assert result[0].tool_id == f"{uid}_editor"
    assert result[0].name == "Custom Editor"
    assert result[0].command_args == "--custom"
    assert result[0].working_dir == "custom"
    assert result[0].is_post_launch
    assert not result[0].auto_register
    assert len(db.tools.list_tools("test_game")) == 1


def test_unidentified_library_folder_retains_absolute_runnable_location(tmp_path, monkeypatch):
    package = tmp_path / "ImportedUtility"
    package.mkdir()
    executable = package / "tool.exe"
    executable.write_bytes(b"MZtest")
    discovery = service()
    monkeypatch.setattr(config, "get_game_staging_dir", lambda game: tmp_path)
    from dunamodmanager.core.plugins import plugin_registry

    monkeypatch.setattr(plugin_registry, "find_plugin", lambda game: None)
    candidates = discovery.discover_all_staged_tools("test_game")
    assert len(candidates) == 1
    assert candidates[0].mod_uid is None
    assert candidates[0].executable_path == str(executable.resolve())
    assert (
        inspect_executable(Path(candidates[0].executable_path), candidates[0].runner_type)
        == ExecutionReadiness.READY
    )


def test_external_rescan_preserves_saved_configuration(isolated_db, tmp_path):
    db = isolated_db
    from dunamodmanager.core.models.tool import Tool

    directory = tmp_path / "Utility"
    directory.mkdir()
    executable = directory / "tool.exe"
    executable.write_bytes(b"MZtest")
    saved = Tool(
        "old_external_id", "test_game", "Custom Utility", str(executable), command_args="--custom"
    )
    db.tools.save_tool(saved)
    discovery = service()
    discovery.db = db
    candidates = discovery.discover_tools_in_directory("test_game", directory)
    assert len(candidates) == 1
    assert candidates[0].tool_id == saved.tool_id
    assert candidates[0].command_args == "--custom"
    assert candidates[0].name == saved.name
    assert len(db.tools.list_tools("test_game")) == 1


def test_bepinex_launch_wrappers_are_ignored_during_tool_discovery(tmp_path):
    """Framework launch wrapper scripts must never be surfaced as standalone modding tools."""
    nested = tmp_path / "FrameworkPack_TestGame"
    nested.mkdir()
    for script_name in ("run_bepinex.sh", "start_game_bepinex.sh", "start_server_bepinex.sh"):
        script = nested / script_name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)

    discovery = service()
    assert (
        discovery.discover_tools_in_staging("test_game", UID, "FrameworkPack", tmp_path, False)
        == []
    )


@pytest.mark.parametrize("has_deployable_files", [None, False])
def test_wrapped_game_scripts_are_not_generic_tools(tmp_path, monkeypatch, has_deployable_files):
    from dunamodmanager.core.plugins import plugin_registry
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule("mod/**", "copy"), DeploymentRule("**", "ignore")],
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda game: plugin)
    package = tmp_path / "package"
    script = package / "release/mod/script/dialog.py"
    script.parent.mkdir(parents=True)
    script.write_text("game dialogue data")
    assert (
        service().discover_tools_in_staging(
            "test_game", UID, "Package", package, has_deployable_files
        )
        == []
    )
    # An actual setup executable still needs manual tool handling.
    script.unlink()
    setup = package / "release/setup.exe"
    setup.write_bytes(b"MZtest")
    tools = service().discover_tools_in_staging(
        "test_game", UID, "Package", package, has_deployable_files
    )
    assert [tool.executable_path for tool in tools] == ["release/setup.exe"]


def test_binary_data_does_not_immunize_a_mod_from_archive_transforms(tmp_path):
    data = tmp_path / "plugins/version.bin"
    data.parent.mkdir()
    data.write_bytes(b"address table")
    data.chmod(0o644)
    assert service().discover_tools_in_staging("test_game", UID, "Library", tmp_path, False) == []
    # A runnable binary installer remains a candidate.
    data.chmod(0o755)
    assert [
        tool.executable_path
        for tool in service().discover_tools_in_staging(
            "test_game", UID, "Installer", tmp_path, False
        )
    ] == ["plugins/version.bin"]
