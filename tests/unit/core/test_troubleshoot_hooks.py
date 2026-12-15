"""Unit tests for TroubleshootingHookLoader and dynamic Python hook invocation."""

from pathlib import Path

import pytest

from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.hooks import TroubleshootingHookLoader


@pytest.mark.parametrize(
    ("game_id", "module_name"),
    [
        ("test_game", "../../outside"),
        ("test_game", "nested/hook"),
        ("test_game", ".."),
        ("test_game", "nested\\hook"),
        ("../external_game", "hook"),
    ],
)
def test_hook_loader_rejects_non_segment_names(tmp_path, game_id, module_name):
    user_dir = tmp_path / "plugins"
    game_dir = user_dir / "test_game"
    for script in (
        tmp_path / "outside.py",
        tmp_path / "external_game" / "hook.py",
        game_dir / "nested" / "hook.py",
        game_dir / "nested\\hook.py",
        game_dir / "...py",
    ):
        script.parent.mkdir(parents=True, exist_ok=True)
        script.touch()
    loader = TroubleshootingHookLoader(user_dir=user_dir, bundled_dir=tmp_path / "bundled")

    assert loader.locate_hook_script(game_id, module_name) is None
    assert loader.locate_hook_script("test_game", str(tmp_path / "outside")) is None
    assert loader.locate_hook_script(str(tmp_path / "external_game"), "hook") is None


@pytest.mark.parametrize("link_directory", [False, True])
def test_hook_loader_uses_bundled_hook_when_user_link_escapes(tmp_path, link_directory):
    user_dir = tmp_path / "user"
    bundled = tmp_path / "bundled"
    external = tmp_path / "external"
    external.mkdir()
    external_hook = external / "hook.py"
    external_hook.touch()
    bundled_hook = bundled / "test_game" / "hook.py"
    bundled_hook.parent.mkdir(parents=True)
    bundled_hook.touch()
    user_dir.mkdir()
    user_game = user_dir / "test_game"
    if link_directory:
        user_game.symlink_to(external, target_is_directory=True)
    else:
        user_game.mkdir()
        (user_game / "hook.py").symlink_to(external_hook)
    loader = TroubleshootingHookLoader(user_dir=user_dir, bundled_dir=bundled)

    assert loader.locate_hook_script("test_game", "hook") == bundled_hook


def test_hook_loader_discovery_and_invocation(tmp_path: Path):
    """Verify loading custom hook module and invoking functions with results."""
    user_plugins = tmp_path / "user_plugins"
    hook_game_dir = user_plugins / "test_game"
    hook_game_dir.mkdir(parents=True)

    hook_file = hook_game_dir / "troubleshoot_hooks.py"
    hook_file.write_text(
        """from dunamodmanager.core.troubleshooting.models import StepResult, ResolutionAction

def custom_triage(ctx):
    val = ctx.get_state("symptom")
    if val == "crash":
        return StepResult.resolution(
            title="Custom Diagnosis",
            description="Found custom issue",
            actions=[ResolutionAction.disable_mod("mod_bad")],
        )
    return "next_default_step"

def failing_hook(ctx):
    raise RuntimeError("Buggy community script")
""",
        encoding="utf-8",
    )

    loader = TroubleshootingHookLoader(user_dir=user_plugins, bundled_dir=tmp_path / "bundled")
    ctx = TroubleshootingContext(game_id="test_game")
    ctx.set_state("symptom", "crash")

    res = loader.call_hook(
        game_id="test_game",
        function_name="custom_triage",
        context=ctx,
    )
    assert res.is_resolution is True
    assert res.resolution_title == "Custom Diagnosis"
    assert len(res.resolution_actions) == 1
    assert res.resolution_actions[0].target == "mod_bad"

    # Test returning string
    ctx.set_state("symptom", "other")
    res_str = loader.call_hook(
        game_id="test_game",
        function_name="custom_triage",
        context=ctx,
    )
    assert res_str.next_step_id == "next_default_step"

    # Test failing hook traps exception cleanly
    res_err = loader.call_hook(
        game_id="test_game",
        function_name="failing_hook",
        context=ctx,
        fallback_next="fallback_on_error",
    )
    assert res_err.error_message is not None
    assert "Buggy community script" in res_err.error_message
    assert res_err.next_step_id == "fallback_on_error"

    # Test non-existent function
    res_missing_fn = loader.call_hook(
        game_id="test_game",
        function_name="does_not_exist",
        context=ctx,
        fallback_next="fallback_step",
    )
    assert res_missing_fn.error_message is not None
    assert res_missing_fn.next_step_id == "fallback_step"


def test_hook_loader_missing_module(tmp_path: Path):
    """Verify clean fallback when hook script does not exist."""
    loader = TroubleshootingHookLoader(user_dir=tmp_path / "user", bundled_dir=tmp_path / "bundled")
    ctx = TroubleshootingContext(game_id="unknown_game")
    res = loader.call_hook(
        game_id="unknown_game",
        function_name="some_func",
        context=ctx,
        fallback_next="start_bisection",
    )
    assert res.error_message is not None
    assert res.next_step_id == "start_bisection"


def test_hook_loader_discovery_with_display_name_and_domain(tmp_path: Path):
    """Verify candidate search resolves hooks when given display name with spaces or domain."""
    user_plugins = tmp_path / "user_plugins"
    game_dir = user_plugins / "testgame"
    game_dir.mkdir(parents=True)

    hook_file = game_dir / "troubleshoot_hooks.py"
    hook_file.write_text(
        """from dunamodmanager.core.troubleshooting.models import StepResult

def triage(ctx):
    return StepResult.checkpoint(next_step_id="start_bisection", title="Test", message="OK")
""",
        encoding="utf-8",
    )

    loader = TroubleshootingHookLoader(user_dir=user_plugins, bundled_dir=tmp_path / "bundled")
    ctx = TroubleshootingContext(game_id="Test Game")

    # Call with display name containing spaces; should resolve to "testgame"
    res = loader.call_hook(
        game_id="Test Game",
        function_name="triage",
        context=ctx,
    )
    assert res.notice is not None
    assert res.next_step_id == "start_bisection"
