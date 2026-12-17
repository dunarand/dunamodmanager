"""Unit tests for ProfileDraftSession."""

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.profile_draft import ProfileDraftSession


def test_profile_draft_session_init_and_get():
    initial = {
        "mod_a.zip": {
            "status": ModStatus.ENABLED,
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
        },
        "mod_b.zip": ModStatus.DISABLED,
    }
    session = ProfileDraftSession("game1", "prof_2", "Second Profile", initial_states=initial)

    assert session.game_id == "game1"
    assert session.profile_id == "prof_2"
    assert session.profile_name == "Second Profile"
    assert session.get_status("mod_a.zip") == ModStatus.ENABLED
    assert session.get_status("mod_b.zip") == ModStatus.DISABLED
    assert session.get_status("unknown.zip") == ModStatus.DOWNLOADED
    assert session.get_status("unknown.zip", fallback="custom") == "custom"
    assert not session.is_dirty
    assert session.dirty_count == 0


def test_profile_draft_session_set_and_dirty():
    initial = {
        "mod_a.zip": ModStatus.DISABLED,
    }
    session = ProfileDraftSession("game1", "prof_2", "Second Profile", initial_states=initial)

    session.set_status(
        "mod_a.zip", ModStatus.ENABLED, mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8"
    )
    assert session.is_dirty
    assert session.dirty_count == 1
    assert session.get_status("mod_a.zip") == ModStatus.ENABLED

    # Setting back to original clears dirty
    session.set_status("mod_a.zip", ModStatus.DISABLED)
    assert not session.is_dirty
    assert session.dirty_count == 0


def test_profile_draft_session_toggle():
    initial = {
        "mod_a.zip": ModStatus.DISABLED,
        "mod_b.zip": ModStatus.ENABLED,
        "mod_c.zip": ModStatus.DOWNLOADED,
    }
    session = ProfileDraftSession("game1", "prof_2", "Second Profile", initial_states=initial)

    # Disabled -> Enabled
    new_status = session.toggle_mod("mod_a.zip", mod_uid="8d5699c8-8534-5c29-9f9f-17eb2662aae8")
    assert new_status == ModStatus.ENABLED
    assert session.get_status("mod_a.zip") == ModStatus.ENABLED

    # Enabled -> Disabled
    new_status_b = session.toggle_mod("mod_b.zip")
    assert new_status_b == ModStatus.DISABLED
    assert session.get_status("mod_b.zip") == ModStatus.DISABLED

    # Downloaded -> Enabled
    new_status_c = session.toggle_mod("mod_c.zip")
    assert new_status_c == ModStatus.ENABLED
    assert session.get_status("mod_c.zip") == ModStatus.ENABLED

    assert session.dirty_count == 3
    assert session.is_dirty


def test_profile_draft_session_reset():
    initial = {
        "mod_a.zip": ModStatus.DISABLED,
    }
    session = ProfileDraftSession("game1", "prof_2", "Second Profile", initial_states=initial)
    session.toggle_mod("mod_a.zip")
    assert session.is_dirty

    session.reset()
    assert not session.is_dirty
    assert session.dirty_count == 0
    assert session.get_status("mod_a.zip") == ModStatus.DISABLED


def test_profile_draft_session_mark_saved_and_export():
    initial = {
        "mod_a.zip": {
            "status": ModStatus.DISABLED,
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
        },
    }
    session = ProfileDraftSession("game1", "prof_2", "Second Profile", initial_states=initial)
    session.toggle_mod("mod_a.zip")
    session.set_status(
        "mod_new.zip", ModStatus.ENABLED, mod_uid="ff716cc2-9b3b-5723-b580-64a9d0b232e7"
    )

    assert session.is_dirty
    assert session.dirty_count == 2

    exported = session.export_states_for_db()
    assert len(exported) == 2
    row_a = next(r for r in exported if r["file_name"] == "mod_a.zip")
    assert row_a["status"] == ModStatus.ENABLED
    assert row_a["mod_uid"] == "6dcf3a00-ca67-5330-b45d-a0288305979e"

    row_new = next(r for r in exported if r["file_name"] == "mod_new.zip")
    assert row_new["status"] == ModStatus.ENABLED
    assert row_new["mod_uid"] == "ff716cc2-9b3b-5723-b580-64a9d0b232e7"

    session.mark_saved()
    assert not session.is_dirty
    assert session.dirty_count == 0


def test_mark_saved_snapshot_preserves_concurrent_draft_edits() -> None:
    """Passing the saved snapshot preserves edits toggled while an async DB write was in flight."""
    session = ProfileDraftSession(
        "test_game",
        "prof-1",
        "Alt Profile",
        initial_states={
            "mod_a.zip": {
                "status": ModStatus.DOWNLOADED,
                "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            },
            "mod_b.zip": {
                "status": ModStatus.DOWNLOADED,
                "mod_uid": "ff716cc2-9b3b-5723-b580-64a9d0b232e7",
            },
        },
    )
    session.toggle_mod("mod_a.zip")
    saved_snapshot = dict(session.draft_states)

    # User edits mod_b while mod_a's save is still executing in the background.
    session.toggle_mod("mod_b.zip")
    session.mark_saved(saved_snapshot)

    assert session.is_dirty is True
    assert session.dirty_count == 1
    assert session.original_states["mod_a.zip"] == ModStatus.ENABLED
    assert session.original_states["mod_b.zip"] == ModStatus.DOWNLOADED
    assert session.draft_states["mod_b.zip"] == ModStatus.ENABLED
