"""Offline configuration commands operate on only the selected inputs."""

import errno
import json

import pytest

from dunamodmanager.cli import run


def invoke(capsys, *args, status=0):
    assert run(["--json", "config", *map(str, args)]) == status
    result = json.loads(capsys.readouterr().out)
    assert result["success"] is (status == 0)
    return result


@pytest.mark.parametrize(
    ("name", "body", "field"),
    [
        ("settings.json", '{"staging_root":"relative"}', "staging_root"),
        ("bad.json", '{"log_soft_wrap":1}', "log_soft_wrap"),
        ("legacy.json", '{"debug_memory":true}', "debug_memory"),
        ("bad.json", '{"unknown_option":true}', "unknown_option"),
        ("bad.json", "{", "line 1"),
        ("bad.json", '{"startup_page":"typo"}', "startup_page"),
        ("bad.json", '{"dependency_check_on_deploy":"typo"}', "dependency_check_on_deploy"),
        ("bad.json", '{"smart_update_unit":"typo"}', "smart_update_unit"),
        ("generic.yaml", "domain_name: ../bad", "domain_name"),
        ("generic.yaml", 'display_name: "  "', "display_name"),
        (
            "generic.yaml",
            'dismissed_framework_onboarding: "false"',
            "dismissed_framework_onboarding",
        ),
        ("generic.yaml", "preferred_exe: []", "preferred_exe"),
        ("generic.yaml", "domains: false", "domains"),
        ("generic.yaml", "deploy_order: {native_output_file: []}", "native_output_file"),
        ("generic.yaml", "deployment_rules: false", "deployment_rules"),
        ("generic.yaml", "archive_transform_overrides: []", "archive_transform_overrides"),
        ("game.yaml", "display_name: Test", "schema_version"),
        ("game.yaml", "broken: [", "game.yaml:"),
        ("game.yaml", "[]", "mapping"),
        ("test.txt", "{}", ".json"),
    ],
)
def test_validate_rejects_invalid_input_without_rewriting(tmp_path, capsys, name, body, field):
    path = tmp_path / name
    path.write_text(body)
    error = invoke(capsys, "validate", path, status=3)["error"]
    assert error["code"] == "invalid_configuration"
    assert field in error["message"]
    assert path.read_text() == body


def test_validate_sparse_inputs_without_loading_live_settings(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings = tmp_path / "dunamodmanager/settings.json"
    settings.parent.mkdir()
    settings.write_text("{")
    for name, body in [
        ("sample.json", '{"log_retention":"all"}'),
        ("generic.yaml", "deployment_root: /tmp/example"),
    ]:
        path = tmp_path / name
        path.write_text(body)
        assert invoke(capsys, "validate", path)["data"]["files"] == [str(path)]
    assert settings.read_text() == "{"


def test_validate_directory_reports_companion_errors(tmp_path, capsys):
    (tmp_path / "game.yaml").write_text(
        "schema_version: 1\ngame_id: test\ndomain_name: test\ndisplay_name: Test"
    )
    tools = tmp_path / "tools.yaml"
    tools.write_text("tools: false")
    assert str(tools) in invoke(capsys, "validate", tmp_path, status=3)["error"]["message"]
    tools.write_text("tools: []")
    assert str(tools) in invoke(capsys, "validate", tmp_path)["data"]["files"]


@pytest.fixture
def config_root(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path / "dunamodmanager"


def test_create_settings_uses_packaged_defaults_only(config_root, tmp_path, capsys):
    from dunamodmanager.core.config import DEFAULT_BUNDLED_SETTINGS_PATH

    path = config_root / "settings.json"
    invoke(capsys, "create", "app")
    assert json.loads(path.read_text()) == {}
    path.write_text('{"locale":"custom"}')
    assert invoke(capsys, "create", "app", "--full", status=3)["error"]["code"] == "output_exists"
    assert json.loads(path.read_text()) == {"locale": "custom"}
    out = tmp_path / "full.json"
    invoke(capsys, "create", "app", "--full", "--out", out)
    full = json.loads(out.read_text())
    assert full == json.loads(DEFAULT_BUNDLED_SETTINGS_PATH.read_text())
    assert {
        "debug_memory",
        "oauth_client_id",
        "api_request_cooldown_seconds",
        "aggressive_cache_eviction",
    }.isdisjoint(full)
    invoke(capsys, "validate", out)


@pytest.mark.parametrize(
    "template",
    [
        "generic",
        "unity-bepinex",
        "unity-melonloader-umm",
        "bethesda-creation-engine",
        "unreal-engine",
        "re-engine",
        "multi-target-native",
    ],
)
def test_create_user_game_is_discovered(config_root, capsys, template):
    from dunamodmanager.core.plugins.overlay import PluginOverlayLoader

    name = "Test: Game & More"
    invoke(capsys, "create", "game", "test_game", "--name", name, "--type", template)
    path = config_root / "plugins/test_game.yaml"
    invoke(capsys, "validate", path)
    plugin = PluginOverlayLoader(read_only=True).load_resolved_plugin_data("test_game")
    assert plugin["domain_name"] == "test_game"
    assert plugin["display_name"] == name
    assert plugin["steam_app_id"] is None
    assert not any(plugin["domains"].values())
    assert "__DOMAIN__" not in path.read_text()
    if template != "generic":
        assert plugin["archive_transforms"]
    if template == "unity-bepinex":
        assert plugin["deployment_rules"][0]["pattern"] == "BepInEx/config/**"
    before = path.read_bytes()
    invoke(capsys, "create", "game", "test_game", status=3)
    assert path.read_bytes() == before


def test_contributor_directory_is_complete_and_never_replaced(
    config_root, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "test_game"
    invoke(capsys, "create", "game", "test_game", "--contributor")
    assert set(invoke(capsys, "validate", out)["data"]["files"]) == {
        str(out / "game.yaml"),
        str(out / "tools.yaml"),
    }
    (out / "tools.yaml").write_text("edited")
    result = invoke(capsys, "create", "game", "test_game", "--contributor", status=3)
    assert result["error"]["code"] == "output_exists"
    assert (out / "tools.yaml").read_text() == "edited"
    assert not config_root.exists()


@pytest.mark.parametrize("domain", ["../other", "/absolute", "test/game", "..", "generic", "tools"])
def test_game_refuses_unsafe_or_reserved_domains(domain, config_root, capsys):
    invoke(capsys, "create", "game", domain, status=3)
    assert not config_root.exists()


def test_no_symlink_overwrites(config_root, tmp_path, capsys):
    plugins = config_root / "plugins"
    config_root.mkdir()
    plugins.symlink_to(tmp_path)
    invoke(capsys, "create", "game", "test_game", status=3)
    assert not (tmp_path / "test_game.yaml").exists()
    target = tmp_path / "missing"
    (config_root / "settings.json").symlink_to(target)
    invoke(capsys, "create", "app", status=3)
    assert not target.exists()


@pytest.mark.parametrize("failure", [errno.ENOSPC, errno.EACCES])
def test_contributor_failure_leaves_no_partial_directory(tmp_path, monkeypatch, capsys, failure):
    from dunamodmanager.cli.commands import config

    write = config.atomic_write_bytes

    def fail_second(path, data):
        if path.name == "tools.yaml":
            raise OSError(failure, "write failed")
        write(path, data)

    monkeypatch.setattr(config, "atomic_write_bytes", fail_second)
    parent = tmp_path / "outputs"
    result = invoke(
        capsys, "create", "game", "test_game", "--contributor", "--out", parent / "new", status=1
    )
    assert result["error"]["details"]["errno"] == failure
    assert not list(parent.iterdir())


def test_validate_application_saved_overlay(tmp_path, capsys):
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.overlay import PluginOverlayLoader

    loader = PluginOverlayLoader(user_dir=tmp_path)
    plugin = BaseGamePlugin.from_dict(loader.load_bundled_raw("generic"))
    plugin.deployment_root = tmp_path
    path = loader.save_plugin_overlay(plugin.domain_name, plugin.to_dict())
    before = path.read_bytes()
    assert b"native_output_file: null" in before
    invoke(capsys, "validate", path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("name", ["tools.yaml", "troubleshoot.yaml", "troubleshooting.yaml"])
def test_create_rejects_companion_filename(tmp_path, capsys, name):
    path = tmp_path / name
    invoke(capsys, "create", "game", "test_game", "--out", path, status=3)
    assert not path.exists()


@pytest.mark.parametrize("name", ["test_game.yml", "Test_Game.yaml", "alias.yaml"])
def test_create_preserves_existing_overlay_identity(config_root, capsys, name):
    plugins = config_root / "plugins"
    plugins.mkdir(parents=True)
    existing = plugins / name
    existing.write_text("domain_name: test_game")
    result = invoke(capsys, "create", "game", "test_game", status=3)
    assert result["error"]["code"] == "output_exists"
    assert result["error"]["details"]["path"] == str(existing)
    assert list(plugins.iterdir()) == [existing]
    assert existing.read_text() == "domain_name: test_game"


def test_validate_directory_rejects_broken_companion(tmp_path, capsys):
    out = tmp_path / "plugin"
    invoke(capsys, "create", "game", "test_game", "--contributor", "--out", out)
    link = out / "troubleshoot.yaml"
    link.symlink_to(tmp_path / "missing")
    assert str(link) in invoke(capsys, "validate", out, status=3)["error"]["message"]
    assert link.is_symlink()


@pytest.mark.parametrize("extension", ["yaml", "json"])
def test_validate_missing_file_identifies_path(tmp_path, capsys, extension):
    path = tmp_path / f"missing.{extension}"
    result = invoke(capsys, "validate", path, status=3)
    assert str(path) in result["error"]["message"]
    assert not path.exists()


def test_nested_user_overlay_is_validated_against_bundled_game(config_root, capsys):
    directory = config_root / "plugins/generic"
    directory.mkdir(parents=True)
    path = directory / "game.yaml"
    path.write_text("deployment_root: /tmp/example")
    invoke(capsys, "validate", directory)
    path.write_text("deployment_root: relative")
    assert "deployment_root" in invoke(capsys, "validate", path, status=3)["error"]["message"]


@pytest.mark.parametrize(
    ("name", "body"),
    [
        (
            "settings.json",
            '{"downloaded_mods_root":"/tmp/example","staging_root":"/tmp/example/sub"}',
        ),
        ("generic.yaml", "deployment_root: /tmp/example\nstaging_root: /tmp/example/sub"),
    ],
)
def test_validate_refuses_overlapping_roots(tmp_path, capsys, name, body):
    path = tmp_path / name
    path.write_text(body)
    assert invoke(capsys, "validate", path, status=3)["error"]["code"] == "invalid_configuration"
    assert path.read_text() == body
