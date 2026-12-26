"""Owner isolation, raw overrides and display-only locale changes."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dunamodmanager.core import i18n
from dunamodmanager.core.i18n.owners import MessageSource
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine


def write(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path, monkeypatch):
    translations = tmp_path / "translations"
    write(
        translations / "en-US.json",
        {"ui": {"back": "Back", "common": {"message_unavailable": "Unavailable"}}},
    )
    write(translations / "de-DE.json", {"ui": {"back": "Zurück"}})
    monkeypatch.setattr(i18n, "_default_manager", i18n.I18nManager(translations))
    return tmp_path / "configs/plugins"


def test_tools_keep_declarations_and_registration_stable(root, tmp_path, monkeypatch):
    user = tmp_path / "user"
    write(root / "generic/translations/en-US.json", {"info": "Generic"})
    write(root / "generic/translations/de-DE.json", {"info": "Allgemein"})
    write(
        root / "generic/tools.yaml",
        {"tools": [{"id": "base", "name": "Base", "description": "i18n:local.info"}]},
    )
    for game in ("test_game", "other_game"):
        write(root / game / "translations/en-US.json", {"info": game})
        write(
            root / game / "tools.yaml",
            {
                "tools": [
                    {"id": "base", "name": "Base", "config": {"command_args": "i18n:local.info"}},
                    {"id": "editor", "name": "Editor", "description": "i18n:local.info"},
                ]
            },
        )
    write(root / "test_game/translations/de-DE.json", {"info": "Editor DE"})
    raw = {
        "tools": [
            {"id": "editor", "description": "i18n:local.info", "config": {"command_args": "--edit"}}
        ]
    }
    path = write(user / "test_game/tools.yaml", raw)
    loader = ToolConfigLoader(root, user)
    first = loader.load_config("test_game")
    assert [tool.description for tool in first.tools] == ["Generic", "test_game"]
    assert loader.load_config("other_game").tools[1].description == "other_game"
    i18n._default_manager.prepare_switch("de-DE")
    with monkeypatch.context() as mp:

        def denied(*args, **kwargs):
            raise AssertionError("Warm display copy must not reload YAML or catalogs")

        mp.setattr("builtins.open", denied)
        mp.setattr(Path, "read_text", denied)
        i18n.set_locale("de-DE")
        base, editor = loader.load_config("test_game").tools
        assert loader.load_config("other_game").tools[1].description == "other_game"
    assert (base.description, editor.description) == ("Allgemein", "Editor DE")
    assert first.tools[1].description == "test_game"
    assert editor.registration_description == "test_game"
    assert (base.command_args, editor.command_args) == ("i18n:local.info", "--edit")
    loader.load_override("test_game")["tools"].clear()
    assert loader.load_override("test_game") == raw == json.loads(path.read_text())


def test_workflow_overrides_and_hook_scope(root, tmp_path):
    user = tmp_path / "user"
    flow = root / "_workflows/test_flow"
    write(
        flow / "translations/en-US.json",
        {"title": "Flow", "answer": "Answer", "hint": "English hint"},
    )
    write(flow / "translations/de-DE.json", {"title": "Ablauf", "answer": "Antwort"})
    write(root / "generic/translations/en-US.json", {"title": "Shared"})
    write(root / "test_game/translations/en-US.json", {"title": "Game", "hook": "Inspect {name}"})
    write(root / "test_game/translations/de-DE.json", {"title": "Spiel", "hook": "Prüfe {name}"})
    write(root / "test_game/troubleshoot.yaml", {"workflow": "test_flow"})
    write(
        flow / "troubleshoot.yaml",
        {
            "entry_point": "question",
            "preflight_checks": [
                {
                    "id": "check",
                    "tool": "verify_deployments",
                    "label": "i18n:local.title",
                    "description": "i18n:shared.title",
                }
            ],
            "steps": {
                "question": {
                    "type": "question",
                    "title": "i18n:local.title",
                    "description": "i18n:local.hint",
                    "options": [
                        {
                            "id": "ok",
                            "text": "i18n:local.answer",
                            "next": "done",
                            "set_state": {"label": "i18n:local.title"},
                        }
                    ],
                },
                "done": {
                    "type": "resolution",
                    "title": "i18n:local.title",
                    "actions": [
                        {
                            "title": "i18n:ui.back",
                            "description": "i18n:shared.title",
                            "target": "i18n:local.title",
                        }
                    ],
                },
            },
        },
    )
    override = {
        "steps": {"question": {"title": "i18n:local.title"}, "done": {"description": "My.literal"}}
    }
    path = write(user / "test_game/troubleshoot.yaml", override)
    (
        root / "test_game/troubleshoot_hooks.py"
    ).write_text("""from dunamodmanager.core.troubleshooting.models import StepResult
def check(ctx):
    return StepResult.resolution(
        title=ctx.translate("local.hook", name="Tool"),
        description=ctx.translate("shared.title"))
""")
    engine = TroubleshootingEngine(bundled_dir=root, user_dir=user)
    cfg = engine.load_config("test_game")
    assert cfg.steps["question"].title == "Game"
    assert cfg.steps["done"].title == "Flow"
    ctx = TroubleshootingContext("test_game", game_path=tmp_path)
    assert (
        engine.hook_loader.call_hook("test_game", "check", ctx).resolution_title == "Inspect Tool"
    )
    i18n.set_locale("de-DE")
    localized = cfg.localized()
    assert localized == engine.load_config("test_game")
    assert localized.entry_point == cfg.entry_point == "question"
    question = localized.steps["question"]
    assert (question.title, question.description) == ("Spiel", "English hint")
    assert question.options[0].label == "Antwort"
    assert question.options[0].set_state["label"] == "i18n:local.title"
    assert localized.preflight_checks[0].label == "Ablauf"
    done = localized.steps["done"]
    assert (done.title, done.description) == ("Ablauf", "My.literal")
    action = done.actions[0]
    assert (action.label, action.description, action.target) == (
        "Zurück",
        "Shared",
        "i18n:local.title",
    )
    assert localized.to_dict() == cfg.to_dict()
    assert question.to_dict()["options"][0]["text"] == "i18n:local.answer"
    assert action.to_dict()["title"] == "i18n:ui.back"
    engine.load_override("test_game")["steps"].clear()
    assert engine.load_override("test_game") == json.loads(path.read_text()) == override
    hook = engine.hook_loader.call_hook("test_game", "check", ctx)
    assert (hook.resolution_title, hook.resolution_description) == ("Prüfe Tool", "Shared")
    with pytest.raises(RuntimeError):
        ctx.translate("local.hook")


@pytest.mark.parametrize(
    "fault", ["bad_json", "denied", "escape", "wrong_type", "missing", "format", "duplicate"]
)
def test_bad_locale_isolated_from_english(root, tmp_path, monkeypatch, fault):
    owner = root / "test_game/translations"
    write(owner / "en-US.json", {"title": "English"})
    path = write(owner / "de-DE.json", {"title": "Private"})
    if fault == "bad_json":
        path.write_text("{")
    elif fault == "denied":
        import builtins

        original = builtins.open

        def denied(file, *args, **kwargs):
            if file == path:
                raise PermissionError(path)
            return original(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", denied)
    elif fault == "escape":
        path.unlink()
        path.symlink_to(write(tmp_path / "outside.json", {"title": "Outside"}))
    elif fault == "format":
        write(path, {"title": "Broken {missing}"})
    elif fault == "duplicate":
        path.write_text('{"title":"First","title":"Second"}')
    elif fault == "wrong_type":
        write(path, {"title": 42})
    else:
        path.unlink()
    i18n.set_locale("de-DE")
    source = MessageSource(root, "plugin:test_game")
    assert source.resolve("local.title") == "English"
    assert source.resolve("local.unknown") == "Unavailable"
    assert MessageSource(root, "plugin:../test_game").resolve("local.title") == "Unavailable"
    i18n.set_locale("../private")
    assert i18n.get_locale() == "en-US"


def test_legacy_aliases_use_declared_owner_for_yaml_and_python(root):
    write(root / "test_game/translations/en-US.json", {"hint": "Test"})
    write(root / "test_game/translations/de-DE.json", {"hint": "Test DE"})
    write(
        i18n._default_manager.translations_dir / ".metadata/aliases.json",
        {
            "ui.old.hint": {"owner": "plugin:test_game", "key": "hint"},
            "tools.presets.sample.name": {"literal": "Sample Tool"},
        },
    )
    assert i18n.translate("ui.old.hint") == "Test"
    assert i18n.translate("tools.presets.sample.name") == "Sample Tool"
    assert i18n.translate_config_text("i18n:tools.presets.sample.name") == "Sample Tool"
    i18n.set_locale("de-DE")
    assert i18n.translate_config_text("i18n:ui.old.hint") == "Test DE"
    assert i18n.translate("ui.old.hint") == "Test DE"
    assert i18n.translate("tools.presets.sample.name") == "Sample Tool"
    assert i18n.translate_config_text("i18n:tools.presets.sample.name") == "Sample Tool"


def test_bundled_legacy_aliases_and_literal_tool_names():
    import yaml

    package_root = Path(i18n.__file__).resolve().parents[2]
    translations_dir = package_root / "translations"
    plugins_dir = package_root / "configs" / "plugins"
    aliases_file = translations_dir / ".metadata" / "aliases.json"

    assert not (translations_dir / "game_plugins" / "en-US.json").exists()
    aliases = json.loads(aliases_file.read_text(encoding="utf-8"))
    assert aliases

    manager = i18n.I18nManager(translations_dir)
    unavailable = manager.translate("ui.common.message_unavailable")
    for legacy_key in aliases:
        resolved = manager.translate(legacy_key)
        assert resolved and resolved != legacy_key and resolved != unavailable

    for tools_file in sorted(plugins_dir.rglob("tools.yaml")):
        data = yaml.safe_load(tools_file.read_text(encoding="utf-8")) or {}
        for tool in data.get("tools", []):
            name = tool.get("name", "")
            assert isinstance(name, str) and name.strip() and not name.startswith("i18n:")


def test_i18n_package_exports_message_and_translate_config_text():
    assert "Message" in i18n.__all__
    assert "translate_config_text" in i18n.__all__


def test_bind_workflow_allows_null_optional_sections_and_rejects_wrong_types(root):
    source = MessageSource(root, "plugin:test_game")
    data = {
        "preflight_checks": None,
        "steps": {
            "start": {
                "title": "i18n:local.title",
                "options": None,
                "actions": None,
            }
        },
    }
    source.bind_workflow(data)
    assert isinstance(data["steps"]["start"]["title"], i18n.Message)

    null_steps = {"preflight_checks": None, "steps": None}
    source.bind_workflow(null_steps)

    for bad_data in (
        {"preflight_checks": "invalid", "steps": {}},
        {"preflight_checks": [None], "steps": {}},
        {"steps": []},
        {"steps": {"start": None}},
        {"steps": {"start": {"options": 42}}},
        {"steps": {"start": {"actions": {}}}},
    ):
        with pytest.raises(ValueError):
            source.bind_workflow(bad_data)


def test_english_missing_key_uses_default_locale_fallback(root, tmp_path):
    translations = i18n._default_manager.translations_dir
    write(
        translations / "de-DE.json",
        {"ui": {"back": "Zurück", "common": {"message_unavailable": "Nicht verfügbar"}}},
    )
    i18n._default_manager.clear_cache()
    i18n.set_locale("de-DE")
    source = MessageSource(root, "plugin:test_game")

    assert source.resolve("local.missing") == "Nicht verfügbar"
    assert source.english("i18n:local.missing") == "Unavailable"
    assert (
        i18n._default_manager.owner_text(root, "plugin:test_game", "missing", locale_code="en-US")
        == "Unavailable"
    )

    custom_translations = tmp_path / "custom_translations"
    write(custom_translations / "en-GB.json", {"ui": {"common": {"message_unavailable": "N/A"}}})
    write(custom_translations / "de-DE.json", {"ui": {"common": {"message_unavailable": "Fehlt"}}})
    custom_manager = i18n.I18nManager(custom_translations, default_locale="en-GB")
    custom_manager.set_locale("de-DE")
    assert (
        custom_manager.owner_text(root, "plugin:test_game", "missing", locale_code="en-GB") == "N/A"
    )
    assert custom_manager.owner_text(root, "plugin:test_game", "missing") == "Fehlt"


def test_concurrent_alias_loading_and_cache_clearing_are_safe(root):
    write(root / "test_game/translations/en-US.json", {"hint": "Hint"})
    write(root / "test_game/translations/de-DE.json", {"hint": "Hinweis"})
    write(
        i18n._default_manager.translations_dir / ".metadata/aliases.json",
        {"ui.legacy.hint": {"owner": "plugin:test_game", "key": "hint"}},
    )
    manager = i18n._default_manager
    barrier = threading.Barrier(6)

    def worker(worker_id: int) -> int:
        barrier.wait()
        reads = 0
        for _ in range(25):
            if worker_id % 3 == 0:
                manager.clear_cache()
            elif worker_id % 3 == 1:
                manager.prepare_locale("de-DE")
            else:
                assert manager.translate("ui.legacy.hint") in ("Hint", "Hinweis")
                reads += 1
        return reads

    with ThreadPoolExecutor(max_workers=6) as executor:
        counts = list(executor.map(worker, range(6)))

    assert sum(counts) == 50
    assert manager.translate("ui.legacy.hint") == "Hint"


def test_concurrent_troubleshooting_config_and_hook_loading_are_safe(root, tmp_path):
    user = tmp_path / "user"
    write(root / "test_game/translations/en-US.json", {"title": "Test Title"})
    write(
        root / "test_game/troubleshoot.yaml",
        {
            "entry_point": "start",
            "steps": {"start": {"type": "resolution", "title": "i18n:local.title"}},
        },
    )
    (root / "test_game/troubleshoot_hooks.py").write_text(
        "LOAD_COUNT = 0\nLOAD_COUNT += 1\ndef check(ctx):\n    return 'done'\n",
        encoding="utf-8",
    )
    engine = TroubleshootingEngine(bundled_dir=root, user_dir=user)
    barrier = threading.Barrier(6)

    def worker(worker_id: int) -> object:
        barrier.wait()
        if worker_id % 2 == 0:
            cfg = engine.load_config("test_game")
            return cfg.steps["start"].title
        return engine.hook_loader.load_module("test_game", "troubleshoot_hooks")

    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(worker, range(6)))

    titles = [r for i, r in enumerate(results) if i % 2 == 0]
    modules = [r for i, r in enumerate(results) if i % 2 == 1]
    assert titles == ["Test Title"] * 3
    assert len({id(mod) for mod in modules}) == 1
    assert modules[0].LOAD_COUNT == 1
