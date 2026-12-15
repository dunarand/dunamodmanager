"""Unit tests for TroubleshootingContext and diagnostic facades."""

from pathlib import Path
from unittest.mock import MagicMock

from dunamodmanager.core.troubleshooting.context import (
    LinuxEnvironmentService,
    ModQueryService,
    TroubleshootingContext,
)


def test_context_state_get_and_set():
    """Verify state manipulation on context."""
    ctx = TroubleshootingContext(game_id="test_game")
    assert ctx.get_state("my_var") is None
    assert ctx.get_state("my_var", default=42) == 42

    ctx.set_state("my_var", 100)
    assert ctx.get_state("my_var") == 100


def test_context_read_game_log_safe(tmp_path: Path):
    """Verify safe game log reading and path traversal guards."""
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    log_file = game_dir / "r6" / "logs" / "test.log"
    log_file.parent.mkdir(parents=True)
    log_file.write_text("Hello from log\nSecond line", encoding="utf-8")

    ctx = TroubleshootingContext(game_id="test_game", game_path=game_dir)
    content = ctx.read_game_log("r6/logs/test.log")
    assert content == "Hello from log\nSecond line"

    # Test path traversal guard
    traversal = ctx.read_game_log("../../outside.log")
    assert traversal is None

    # Test non-existent file
    missing = ctx.read_game_log("does_not_exist.log")
    assert missing is None


def test_mod_query_service():
    """Verify ModQueryService facades querying mods from manager."""
    mock_mgr = MagicMock()
    mock_mgr.get_local_mods.return_value = [
        {
            "mod_uid": "8445745e-c524-5369-82cf-45014f45c4f3",
            "title": "Mod One",
            "is_enabled": True,
            "status": "Enabled",
        },
        {
            "mod_uid": "a8b1c891-2159-55c2-919c-25228e41aa91",
            "title": "Mod Two",
            "is_enabled": False,
            "status": "Disabled",
        },
    ]

    ctx = TroubleshootingContext(game_id="test_game", manager=mock_mgr)
    query = ModQueryService(ctx)

    all_mods = query.get_all_mods()
    assert len(all_mods) == 2

    active = query.get_active_mods()
    assert len(active) == 1
    assert active[0]["mod_uid"] == "8445745e-c524-5369-82cf-45014f45c4f3"

    disabled = query.get_disabled_mods()
    assert len(disabled) == 1
    assert disabled[0]["mod_uid"] == "a8b1c891-2159-55c2-919c-25228e41aa91"

    assert query.is_mod_enabled("8445745e-c524-5369-82cf-45014f45c4f3") is True
    assert query.is_mod_enabled("a8b1c891-2159-55c2-919c-25228e41aa91") is False
    assert query.is_mod_enabled("999") is False

    mod1 = query.get_mod("8445745e-c524-5369-82cf-45014f45c4f3")
    assert mod1 is not None and mod1["title"] == "Mod One"


def test_linux_environment_service(tmp_path: Path):
    """Verify LinuxEnvironmentService reading Proton version and DLL overrides."""
    prefix_dir = tmp_path / "prefix"
    prefix_dir.mkdir()

    # Proton version
    version_file = prefix_dir / "version"
    version_file.write_text("Proton Experimental 9.0-1\n", encoding="utf-8")

    # user.reg with DllOverrides
    user_reg = prefix_dir / "user.reg"
    user_reg.write_text(
        """WINE REGISTRY Version 2
[Software\\\\Wine\\\\DllOverrides] 1728394012
"version"="native,builtin"
"winmm"="native"

[Software\\\\SomethingElse]
"other"="val"
""",
        encoding="utf-8",
    )

    ctx = TroubleshootingContext(
        game_id="test_game",
        prefix_path=prefix_dir,
    )
    env = LinuxEnvironmentService(ctx)

    assert env.get_proton_version() == "Proton Experimental 9.0-1"
    overrides = env.get_dll_overrides()
    assert overrides.get("version") == "native,builtin"
    assert overrides.get("winmm") == "native"
    assert "other" not in overrides
