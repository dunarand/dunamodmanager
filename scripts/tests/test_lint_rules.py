"""Unit tests for scripts/lint_rules.py architectural linter."""

import ast
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import lint_rules
import pytest


def test_lint_rules_passes_repository() -> None:
    """The current repository must pass the canonical architectural linter."""
    with patch("sys.argv", ["lint_rules.py"]):
        code = lint_rules.main()
        assert code == 0


def test_gtk_markup_safety_catches_code_tags(tmp_path: Path) -> None:
    """GTK markup check must detect HTML <code> tags that crash Pango markup."""
    bad_code = """
def render():
    label.set_markup("Please read <code>README</code>")
"""
    gui_dir = tmp_path / "gui"
    gui_dir.mkdir(parents=True)
    bad_file = gui_dir / "widget.py"
    bad_file.write_text(bad_code, encoding="utf-8")

    with patch.object(lint_rules, "SRC_DIR", tmp_path):
        errors = lint_rules.check_gtk_markup_safety()
        assert len(errors) == 1
        assert "Invalid Pango tag '<code>'/'</code>'" in errors[0]


def test_gtk_markup_safety_allows_tt_tags(tmp_path: Path) -> None:
    """GTK markup check must allow valid Pango <tt> tags."""
    good_code = """
def render():
    label.set_markup("Please read <tt>README</tt>")
"""
    gui_dir = tmp_path / "gui"
    gui_dir.mkdir(parents=True)
    good_file = gui_dir / "widget.py"
    good_file.write_text(good_code, encoding="utf-8")

    with patch.object(lint_rules, "SRC_DIR", tmp_path):
        errors = lint_rules.check_gtk_markup_safety()
        assert errors == []


def test_canonical_desktop_utils_catches_raw_xdg(tmp_path: Path) -> None:
    """Raw xdg-open subprocess calls should be flagged."""
    bad_code = """
import subprocess
def open_it(url):
    subprocess.Popen(["xdg-open", url])
"""
    bad_file = tmp_path / "opener.py"
    bad_file.write_text(bad_code, encoding="utf-8")

    with patch.object(lint_rules, "SRC_DIR", tmp_path):
        errors = lint_rules.check_canonical_desktop_utils(baseline=set(), strict=True)
        assert len(errors) == 1
        assert "Direct 'xdg-open' subprocess call detected" in errors[0]


def test_sys_modules_lookups_catches_reflection(tmp_path: Path) -> None:
    """Dynamic sys.modules scraping should be flagged."""
    bad_code = """
import sys
def get_mod(name):
    return sys.modules.get(name)
"""
    bad_file = tmp_path / "lookup.py"
    bad_file.write_text(bad_code, encoding="utf-8")

    with patch.object(lint_rules, "SRC_DIR", tmp_path):
        errors = lint_rules.check_sys_modules_lookups(baseline=set(), strict=True)
        assert len(errors) == 1
        assert "Dynamic 'sys.modules' lookup detected" in errors[0]


def test_gtk_markup_safety_catches_unescaped_fstring() -> None:
    code = 'label.set_markup(f"<b>{user_var}</b>")'
    tree = ast.parse(code)
    errors = lint_rules.check_node_markup_safety("widget.py", tree)
    assert len(errors) == 1
    assert "Unescaped variable 'user_var' inside set_markup(f'...')" in errors[0]


def test_gtk_markup_safety_catches_translate_in_set_markup() -> None:
    code = 'label.set_markup(translate("ui.sample.key"))'
    tree = ast.parse(code)
    errors = lint_rules.check_node_markup_safety("widget.py", tree)
    assert len(errors) == 1
    assert "set_markup(translate(...)) detected" in errors[0]


def test_gtk_markup_safety_catches_dynamic_translate_in_set_description() -> None:
    code = 'status_page.set_description(translate("ui.sample.desc", game=game_name))'
    tree = ast.parse(code)
    errors = lint_rules.check_node_markup_safety("widget.py", tree)
    assert len(errors) == 1
    assert "set_description(translate(" in errors[0]
    assert "translate_markup" in errors[0]


def test_gtk_markup_safety_allows_translate_markup() -> None:
    code = 'status_page.set_description(translate_markup("ui.sample.desc", game=game_name))'
    tree = ast.parse(code)
    errors = lint_rules.check_node_markup_safety("widget.py", tree)
    assert errors == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            'label.set_markup(f"<b>{title}</b>" if show_title else "")',
            "Unescaped variable 'title' inside set_markup",
        ),
        (
            'label.set_markup("" if hidden else ("Ready" if ready else translate("ui.title")))',
            "set_markup(translate(...)) detected",
        ),
        (
            'page.set_description(desc="" if hidden else f"Details: {title}")',
            "Unescaped variable 'title' inside set_description",
        ),
        (
            'page.set_description(translate("ui.desc", name=title) if visible else "")',
            "set_description(translate(...)) detected",
        ),
    ],
)
def test_gtk_markup_safety_checks_conditional_branches(source: str, expected: str) -> None:
    errors = lint_rules.check_node_markup_safety("widget.py", ast.parse(source))
    assert len(errors) == 1
    assert expected in errors[0]


def test_gtk_markup_safety_tracks_instance_widgets_across_methods() -> None:
    tree = ast.parse(
        dedent("""\
        class MarkupView:
            def update(self, title):
                self.group.set_title(f"Details: {title}")

            def __init__(self):
                self.group = Adw.PreferencesGroup()

        class PlainView:
            def __init__(self):
                self.group = make_plain_preferences_group()
                self.row = Adw.ActionRow()
                self.row.set_use_markup(False)

            def update(self, title):
                self.group.set_title(f"Group: {title}")
                self.row.set_title(f"Row: {title}")
        """)
    )
    errors = lint_rules.check_node_markup_safety("widget.py", tree)
    assert len(errors) == 1
    assert errors[0].startswith("widget.py:3: Unescaped variable 'title' inside set_title")


@pytest.fixture
def source_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "dunamodmanager"
    root.mkdir()
    (root / "__init__.py").write_text("", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_sample.py").write_text(
        "def test_sample(value):\n    assert value\n", encoding="utf-8"
    )
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(lint_rules, "ROOT", tmp_path)
    monkeypatch.setattr(lint_rules, "SRC_DIR", root)
    monkeypatch.setattr(lint_rules, "TESTS_DIR", tests)
    monkeypatch.setattr(lint_rules, "BASELINE_FILE", baseline)
    return root


def write_source(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "call", ["time.sleep(10)", "pause(10)", "requests.get('https://example.invalid')"]
)
def test_gui_blocking_calls_are_detected(source_tree: Path, call: str) -> None:
    write_source(
        source_tree,
        "gui/view.py",
        f"import time\nimport requests\nfrom time import sleep as pause\ndef render():\n    {call}\n",
    )
    assert lint_rules.check_no_blocking_network_in_gui()


def test_explicit_background_worker_can_use_blocking_io(source_tree: Path) -> None:
    write_source(
        source_tree,
        "gui/view.py",
        "import time\ndef refresh():\n    def worker():\n        time.sleep(1)\n    run_in_background(worker)\n",
    )
    assert lint_rules.check_no_blocking_network_in_gui() == []


@pytest.mark.parametrize(
    "call",
    [
        "GLib.timeout_add(10, lambda: widget.grab_focus())",
        "GLib.timeout_add(interval=10, function=lambda: widget.activate())",
        "GLib.idle_add(widget.grab_focus)",
        "later(10, widget.activate)",
    ],
)
def test_glib_callback_positions_and_aliases(source_tree: Path, call: str) -> None:
    write_source(
        source_tree,
        "gui/view.py",
        f"from gi.repository import GLib\nfrom gi.repository.GLib import timeout_add as later\n{call}\n",
    )
    assert lint_rules.check_glib_event_loop_safety(set(), strict=True)


def test_glib_callback_discarding_boolean_is_safe(source_tree: Path) -> None:
    write_source(
        source_tree,
        "gui/view.py",
        "from gi.repository import GLib\nGLib.idle_add(lambda: (widget.grab_focus(), False)[1])\n",
    )
    assert lint_rules.check_glib_event_loop_safety(set(), strict=True) == []


@pytest.mark.parametrize(
    "source",
    [
        "label.set_markup(f'<b>{status}</b>')",
        "label.set_markup(str=f'<b>{user}</b>')",
        "esc_title = user\nlabel.set_markup(f'<b>{esc_title}</b>')",
        "status = safe_markup_escape(user)\nstatus = user\nlabel.set_markup(f'<b>{status}</b>')",
        "title = safe_markup_escape(user) if safe else user\nlabel.set_markup(f'<b>{title}</b>')",
    ],
)
def test_markup_traces_escaping_not_variable_spelling(source: str) -> None:
    assert lint_rules.check_node_markup_safety("example.py", ast.parse(source))


@pytest.mark.parametrize(
    "source",
    [
        "esc_title = safe_markup_escape(user)\nlabel.set_markup(str=f'<b>{esc_title}</b>')",
        "label.set_markup(markup=translate_markup('ui.example', name=user))",
        "url = safe_markup_escape(user_url) if user_url else ''\nlabel.set_markup(f'<a href=\"{url}\">Link</a>' if url else '')",
    ],
)
def test_markup_allows_actual_escaping_and_keyword_helpers(source: str) -> None:
    assert lint_rules.check_node_markup_safety("example.py", ast.parse(source)) == []


@pytest.mark.parametrize(
    "source",
    [
        "Adw.PreferencesGroup(title=f'Group: {name}')",
        "Adw.PreferencesGroup(description=translate('ui.example', name=name))",
        "Adw.ActionRow(title=f'Row: {name}')",
        "Adw.ActionRow(subtitle=translate('ui.example', name=name))",
        "Adw.ActionRow(subtitle=safe_markup_escape(a) if cond else translate('ui.example', id=x))",
        "row = Adw.ActionRow()\nrow.set_title(f'Row: {name}')",
        "row = Adw.ActionRow()\nrow.set_subtitle(translate('ui.example', name=name))",
        "group = Adw.PreferencesGroup()\ngroup.set_title(f'Group: {name}')",
        "translate_markup('ui.example', name=safe_markup_escape(user))",
        "esc = safe_markup_escape(user)\ntranslate_markup('ui.example', name=esc)",
    ],
)
def test_markup_flags_preferences_widgets_and_double_escaping(source: str) -> None:
    assert lint_rules.check_node_markup_safety("example.py", ast.parse(source))


@pytest.mark.parametrize(
    "source",
    [
        "Adw.PreferencesGroup(title=safe_markup_escape(name), description=translate_markup('ui.example', name=name))",
        "Adw.ActionRow(title=f'Row: {name}', use_markup=False)",
        "row = Adw.ActionRow()\nrow.set_use_markup(False)\nrow.set_title(f'Row: {name}')\nrow.set_subtitle(translate('ui.example', name=name))",
        "row = make_plain_action_row(title=f'Row: {name}')\nrow.set_subtitle(translate('ui.example', name=name))",
        "translate_markup('ui.example', name=user)",
    ],
)
def test_markup_allows_escaped_preferences_and_plain_rows(source: str) -> None:
    assert lint_rules.check_node_markup_safety("example.py", ast.parse(source)) == []


def test_markup_catches_unescaped_catalog_text_through_helper() -> None:
    code = """
def _add_row(group, title, subtitle=""):
    row = Adw.ActionRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    group.add(row)

def build(group):
    _add_row(group, translate("ui.help.title"), translate("ui.help.desc"))
"""
    catalog = {
        "ui.help.title": "Help & Shortcuts",
        "ui.help.desc": "Open Help & Shortcuts",
    }
    errors = lint_rules.check_node_markup_safety("example.py", ast.parse(code), catalog=catalog)
    assert len(errors) == 2
    assert any("ui.help.title" in err for err in errors)
    assert any("ui.help.desc" in err for err in errors)


def test_markup_allows_plain_helper_and_escaped_catalog_text() -> None:
    code = """
def _add_plain_row(group, title, subtitle=""):
    row = make_plain_action_row(title=title, subtitle=subtitle)
    group.add(row)

def build(group):
    _add_plain_row(group, translate("ui.help.title"), translate("ui.help.desc"))
    Adw.PreferencesGroup(title=translate("ui.help.escaped"))
"""
    catalog = {
        "ui.help.title": "Help & Shortcuts",
        "ui.help.desc": "Open Help & Shortcuts",
        "ui.help.escaped": "Navigation &amp; Search",
    }
    assert lint_rules.check_node_markup_safety("example.py", ast.parse(code), catalog=catalog) == []


@pytest.mark.parametrize(
    "handler",
    [
        "except Exception:\n    message = 'please raise this'\n    return None",
        "except Exception:\n    _logical_result()\n    return None",
        "except Exception:\n    unrelated.info()\n    return None",
        "except Exception:\n    def unused():\n        logger.exception('failed')\n    return None",
    ],
)
def test_handler_strings_and_unused_helpers_are_not_diagnostics(
    source_tree: Path, handler: str
) -> None:
    code = "def parse():\n    try:\n        operation()\n" + "\n".join(
        "    " + line for line in handler.splitlines()
    )
    write_source(source_tree, "parser.py", code)
    assert lint_rules.check_swallowed_exceptions(set(), strict=True)


@pytest.mark.parametrize(
    "handler",
    [
        "except ValueError:\n    return None",
        "except Exception:\n    logger.exception('failed')\n    return None",
        "except Exception:\n    raise",
    ],
)
def test_specific_recovery_and_real_diagnostics_are_allowed(
    source_tree: Path, handler: str
) -> None:
    code = "def parse():\n    try:\n        operation()\n" + "\n".join(
        "    " + line for line in handler.splitlines()
    )
    write_source(source_tree, "parser.py", code)
    assert lint_rules.check_swallowed_exceptions(set(), strict=True) == []


@pytest.mark.parametrize(
    "statement",
    [
        "from ..gui import widgets",
        "from dunamodmanager import gui",
        "import dunamodmanager.gui.widgets as widgets",
    ],
)
def test_gui_import_forms_cannot_cross_core_boundary(source_tree: Path, statement: str) -> None:
    write_source(source_tree, "core/service.py", statement)
    assert lint_rules.check_gui_imports_in_core()


@pytest.mark.parametrize(
    "source, forbidden",
    [
        ("import sys as runtime\nvalue = runtime.modules.get('module')", True),
        ("from sys import modules as registry\nvalue = registry['module']", True),
        ("value = self.modules.get('module')", False),
        ("value = self.modules['module']", False),
    ],
)
def test_module_lookup_requires_actual_sys_import(
    source_tree: Path, source: str, forbidden: bool
) -> None:
    write_source(source_tree, "service.py", source)
    assert bool(lint_rules.check_sys_modules_lookups(set(), strict=True)) is forbidden


@pytest.mark.parametrize(
    "source",
    [
        "async def test_empty():\n    await operation()",
        "def test_nested():\n    def unused():\n        assert result",
        "def test_trivial():\n    assert True\n    assert True",
    ],
)
def test_assertions_must_belong_to_executable_test_scope(source_tree: Path, source: str) -> None:
    write_source(lint_rules.TESTS_DIR, "test_case.py", source)
    assert lint_rules.check_test_assert_hygiene(set(), strict=True)


def test_async_test_assertions_are_recognized(source_tree: Path) -> None:
    write_source(
        lint_rules.TESTS_DIR,
        "test_case.py",
        "async def test_result():\n    assert await operation()",
    )
    assert lint_rules.check_test_assert_hygiene(set(), strict=True) == []


@pytest.mark.parametrize(
    "statement",
    [
        "import time as clock\nclock.sleep(1)",
        "from time import sleep as pause\npause(1)",
        "import asyncio as aio\naio.sleep(1)",
        "from asyncio import sleep as pause\npause(1)",
    ],
)
@pytest.mark.parametrize("directory", ["tests", "scripts/tests"])
def test_sleep_imports_in_helpers_are_rejected(
    source_tree: Path, statement: str, directory: str
) -> None:
    write_source(lint_rules.ROOT / directory, "helper.py", statement)
    assert len(lint_rules.check_no_arbitrary_test_sleeps(set(), strict=True)) == 1


@pytest.mark.parametrize("exception", ["Exception", "BaseException"])
def test_broad_exception_expectations_are_rejected_in_script_tests(
    source_tree: Path, exception: str
) -> None:
    write_source(
        lint_rules.ROOT / "scripts/tests",
        "test_case.py",
        f"import pytest as pt\ndef test_failure():\n    with pt.raises({exception}):\n        operation()",
    )
    assert any(
        "specific exception" in error
        for error in lint_rules.check_test_assert_hygiene(set(), strict=True)
    )


def test_script_tests_require_observable_assertions(source_tree: Path) -> None:
    write_source(
        lint_rules.ROOT / "scripts/tests", "test_case.py", "def test_empty():\n    operation()"
    )
    assert any(
        "test_empty" in error for error in lint_rules.check_test_assert_hygiene(set(), strict=True)
    )


@pytest.mark.parametrize(
    "source",
    [
        "import pytest as pt",
        "from unittest.mock import Mock",
        "import os\nvalue = os.environ.get('PYTEST_CURRENT_TEST')",
        "# fallback for tests only",
    ],
)
def test_test_specific_production_code_is_rejected(source_tree: Path, source: str) -> None:
    write_source(source_tree, "service.py", source)
    assert lint_rules.check_production_shims_for_tests(set(), strict=True)


def test_generic_tests_reject_bundled_game_identity(source_tree: Path) -> None:
    write_source(
        source_tree,
        "configs/plugins/sample/game.yaml",
        'game_id: "Sample Game"\ndomain_name: "samplegame"\ndisplay_name: "Sample Game"',
    )
    write_source(
        lint_rules.TESTS_DIR,
        "test_case.py",
        'values = ["Sample Game", "https://example.invalid/samplegame/mods", "test_game"]',
    )
    write_source(lint_rules.TESTS_DIR, "test_plugins.py", 'value = "samplegame"')
    errors = lint_rules.check_hardcoded_game_identities()
    assert len(errors) == 2
    assert all("test_case.py" in error for error in errors)


def test_generic_tests_handle_apostrophe_titles_and_ambiguous_short_slugs(
    source_tree: Path,
) -> None:
    write_source(
        source_tree,
        "configs/plugins/apostrophe/game.yaml",
        'game_id: "Hero\'s Quest"\ndomain_name: "herosquest"\ndisplay_name: "Hero\'s Quest"',
    )
    write_source(
        source_tree,
        "configs/plugins/repo/game.yaml",
        'game_id: "R.E.P.O."\ndomain_name: "repo"\ndisplay_name: "R.E.P.O."',
    )
    write_source(
        source_tree,
        "configs/plugins/stray/game.yaml",
        'game_id: "Stray"\ndomain_name: "stray"\ndisplay_name: "Stray"',
    )
    write_source(
        lint_rules.TESTS_DIR,
        "test_allowed.py",
        'vals = ["Hero", "repo_root", "https://github.com/owner/repo", "without stray spaces"]',
    )
    write_source(
        lint_rules.TESTS_DIR,
        "test_forbidden.py",
        'vals = ["Hero\'s Quest", "R.E.P.O.", "https://www.nexusmods.com/repo/mods/1", "Stray"]',
    )
    errors = lint_rules.check_hardcoded_game_identities()
    assert len(errors) == 4
    assert all("test_forbidden.py" in error for error in errors)


@pytest.mark.parametrize(
    "count, forbidden",
    [("2", False), ("COUNT", False), ("count + 1", False), ("101", True), ("1, 201, 2", False)],
)
def test_mock_volume_is_based_on_known_range_size(
    source_tree: Path, count: str, forbidden: bool
) -> None:
    write_source(lint_rules.TESTS_DIR, "test_case.py", f"values = [Mock() for _ in range({count})]")
    assert bool(lint_rules.check_no_mock_explosions(set(), strict=True)) is forbidden


def test_main_rejects_invalid_source_before_printing_success(
    source_tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_source(source_tree, "core/service.py", "def broken(")
    monkeypatch.setattr("sys.argv", ["lint_rules.py"])
    assert lint_rules.main() == 2
    captured = capsys.readouterr()
    assert "Cannot analyze Python source" in captured.err
    assert "checks passed" not in captured.out


def test_new_lint_run_discovers_added_test_modules(
    source_tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["lint_rules.py"])
    assert lint_rules.main() == 0
    capsys.readouterr()

    path = write_source(
        source_tree.parent / "scripts/tests", "test_added.py", "def test_added(): pass"
    )
    assert lint_rules.main() == 1
    assert f"{path}:1: Test 'test_added' contains zero assert statements" in capsys.readouterr().out


@pytest.mark.parametrize(
    "baseline",
    [
        "{",
        "[]",
        '{"unknown": []}',
        '{"swallowed_exceptions": [1]}',
        '{"max_best_effort_tags": true}',
    ],
)
def test_main_rejects_invalid_baseline(
    source_tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    baseline: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lint_rules.BASELINE_FILE.write_text(baseline)
    monkeypatch.setattr("sys.argv", ["lint_rules.py"])
    assert lint_rules.main() == 2
    assert "Invalid debt baseline" in capsys.readouterr().err


def test_main_rejects_missing_baseline(source_tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lint_rules.BASELINE_FILE.unlink()
    monkeypatch.setattr("sys.argv", ["lint_rules.py"])
    assert lint_rules.main() == 2


def test_main_rejects_empty_source_scope(
    source_tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (source_tree / "__init__.py").unlink()
    monkeypatch.setattr("sys.argv", ["lint_rules.py"])
    assert lint_rules.main() == 2
    assert "No Python files found" in capsys.readouterr().err


def test_unknown_cli_option_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["lint_rules.py", "--not-a-real-option"])
    with pytest.raises(SystemExit) as error:
        lint_rules.main()
    assert error.value.code == 2


def test_debt_audit_reports_current_diagnostics_without_claiming_gate_success(
    source_tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_source(source_tree, "gui/view.py", "import time\ntime.sleep(1)")
    monkeypatch.setattr("sys.argv", ["lint_rules.py", "--audit-debt"])
    assert lint_rules.main() == 0
    output = capsys.readouterr().out
    assert "time.sleep" in output
    assert "Inventory only:" in output
    assert "checks passed" not in output
