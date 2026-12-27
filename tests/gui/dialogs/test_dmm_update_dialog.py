"""Tests for DMM Application Update Dialog (DmmUpdateDialog)."""

from unittest.mock import MagicMock

import pytest
from gi.repository import GLib, Gtk, Pango  # type: ignore

from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo, DmmUpdateResult
from dunamodmanager.gui import dmm_update_dialog
from dunamodmanager.gui.dmm_update_dialog import DmmUpdateDialog
from tests.async_helpers import find_widgets, wait_until


@pytest.mark.parametrize("indicator", ["APPIMAGE", "APPDIR", "DMM_APPIMAGE"])
@pytest.mark.parametrize("simulated", [False, True])
def test_appimage_release_action_opens_manual_download_without_installing(
    monkeypatch, indicator: str, simulated: bool
) -> None:
    for name in ("APPIMAGE", "APPDIR", "DMM_APPIMAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(indicator, "1" if indicator == "DMM_APPIMAGE" else "/missing/bundle")
    release = DmmReleaseInfo("1.2.0", "v1.2.0", "", "Release notes", is_simulated=simulated)
    manager = MagicMock()
    callback = MagicMock()
    dispatch = MagicMock()
    monkeypatch.setattr(dmm_update_dialog, "run_in_background", dispatch)
    dialog = DmmUpdateDialog(None, release, manager=manager, on_updated_callback=callback)
    opened = []

    def capture_link(button):
        opened.append(button.get_uri())
        return True

    try:
        assert isinstance(dialog.btn_update, Gtk.LinkButton)
        dialog.btn_update.connect("activate-link", capture_link)
        dialog.btn_update.emit("clicked")
        assert opened == ["https://github.com/dunarand/dunamodmanager/releases/tag/v1.2.0"]
        assert "In-app updates are not supported" in dialog.status_label.get_text()
        assert dialog.btn_update.get_label() == "Open Release Page"
        assert dialog.btn_later.get_sensitive()
        assert not dialog.btn_restart.get_visible()
        assert not dialog.spinner.get_visible()
        manager.apply_dmm_update.assert_not_called()
        dispatch.assert_not_called()
        callback.assert_not_called()
        dialog.close()
    finally:
        dialog.destroy()


def test_dmm_update_dialog_init_simulated() -> None:
    """Test initializing DmmUpdateDialog with simulated release info."""
    release = DmmReleaseInfo(
        version="0.9.9",
        tag_name="v0.9.9",
        release_date="2026-10-02T22:00:00Z",
        changelog_markdown="## Release Notes\n* Feature A\n* Fix B",
        is_newer=True,
        is_simulated=True,
    )

    dialog = DmmUpdateDialog(parent=None, release=release)

    assert "0.9.9" in dialog.get_title()
    assert dialog.get_default_size() == (680, 560)

    # Scrolled rich text container contains rendered changelog content
    [view] = find_widgets(dialog.rich_text_container.content_box, Gtk.TextView)
    buffer = view.get_buffer()
    notes = buffer.get_text(*buffer.get_bounds(), False)
    assert "Release Notes" in notes
    assert "Feature A" in notes
    assert "Fix B" in notes

    # Buttons initial state
    assert dialog.btn_update.get_visible() is True
    assert dialog.btn_update.get_sensitive() is True
    assert dialog.btn_later.get_visible() is True
    assert dialog.btn_later.get_sensitive() is True
    assert dialog.btn_restart.get_visible() is False
    assert dialog.spinner.get_visible() is False


@pytest.mark.parametrize("needs_restart", [True, False])
def test_dmm_update_dialog_success_flow(needs_restart: bool) -> None:
    """Test UI state transitions when an update completes successfully."""
    release = DmmReleaseInfo(
        version="1.2.0",
        tag_name="v1.2.0",
        release_date="2026-10-02T22:00:00Z",
        changelog_markdown="## Changelog\n* Improvements",
        is_newer=True,
    )
    callback_mock = MagicMock()
    dialog = DmmUpdateDialog(parent=None, release=release, on_updated_callback=callback_mock)

    result = DmmUpdateResult(
        success=True,
        message="Update applied successfully!",
        needs_restart=needs_restart,
        previous_version="1.0.0",
        new_version="1.2.0",
    )

    try:
        dialog._on_update_success(result)

        callback_mock.assert_called_once_with(result)
        assert dialog.spinner.get_visible() is False
        assert dialog.btn_update.get_visible() is False
        assert dialog.btn_restart.get_visible() is needs_restart
        if not needs_restart:
            assert dialog.btn_later.get_visible() and dialog.btn_later.get_sensitive()
    finally:
        dialog.destroy()


def test_dmm_update_dialog_failure_flow(monkeypatch) -> None:
    """Test UI state transitions when an update fails."""
    release = DmmReleaseInfo(
        version="1.2.0",
        tag_name="v1.2.0",
        release_date="2026-10-02T22:00:00Z",
        changelog_markdown="## Changelog",
        is_newer=True,
    )
    manager = MagicMock()
    result = DmmUpdateResult(
        success=False,
        message="Release tag v1.2.0 is unavailable.",
        previous_version="1.0.0",
    )
    manager.apply_dmm_update.return_value = result
    callback = MagicMock()
    dialog = DmmUpdateDialog(
        parent=None, release=release, manager=manager, on_updated_callback=callback
    )

    def dispatch(worker, *, on_success, on_error):
        on_success(worker())

    monkeypatch.setattr(dmm_update_dialog, "run_in_background", dispatch)
    try:
        dialog.btn_update.emit("clicked")
        assert manager.apply_dmm_update.call_args.args == (release,)
        callback.assert_not_called()
        assert dialog.spinner.get_visible() is False
        assert dialog.btn_update.get_visible() is True
        assert dialog.btn_update.get_sensitive() is True
        assert dialog.btn_later.get_sensitive() is True
        assert dialog.btn_restart.get_visible() is False
        assert dialog.banner.get_revealed() is True
        assert result.message in dialog.banner.get_title()
        assert result.message in (dialog.banner.get_tooltip_text() or "")
    finally:
        dialog.destroy()


def test_dmm_update_dialog_rollback_failure_shows_recovery_action_without_restart(
    monkeypatch,
) -> None:
    """Dialog surfaces manual recovery details and offers no restart when rollback fails."""
    release = DmmReleaseInfo(
        version="2.0.0",
        tag_name="v2.0.0",
        release_date="2026-11-23T12:00:00Z",
        changelog_markdown="## Changelog",
        is_newer=True,
    )
    manager = MagicMock()
    recovery_message = (
        "Could not install release v2.0.0, and automatic rollback failed. "
        "/tmp/app still contains the incomplete update; your previous installation "
        "is preserved at /tmp/app.backup.123/app. Replace /tmp/app with "
        "/tmp/app.backup.123/app to restore it."
    )
    manager.apply_dmm_update.return_value = DmmUpdateResult(
        success=False,
        message=recovery_message,
        needs_restart=False,
        previous_version="1.0.0",
    )
    dialog = DmmUpdateDialog(parent=None, release=release, manager=manager)

    def dispatch(worker, *, on_success, on_error):
        on_success(worker())

    monkeypatch.setattr(dmm_update_dialog, "run_in_background", dispatch)
    try:
        dialog.btn_update.emit("clicked")
        assert dialog.btn_restart.get_visible() is False
        assert dialog.btn_update.get_visible() is True
        assert dialog.btn_update.get_sensitive() is True
        assert dialog.banner.get_revealed() is True
        assert "/tmp/app.backup.123/app" in dialog.banner.get_title()
        assert recovery_message in (dialog.banner.get_tooltip_text() or "")
    finally:
        dialog.destroy()


def test_restart_failure_keeps_manual_guidance_visible(monkeypatch) -> None:
    release = DmmReleaseInfo("1.2.0", "v1.2.0", "", "", is_newer=True)
    dialog = DmmUpdateDialog(parent=None, release=release)
    try:
        dialog._on_update_success(DmmUpdateResult(True, "Update applied", needs_restart=True))
        # The shared fixture suppresses present() to keep other tests unshown.
        dialog.set_property("visible", True)
        assert dialog.get_visible()
        dialog.btn_restart.emit("clicked")

        assert dialog.get_visible()
        assert dialog.banner.get_revealed()
        assert "restart the app manually" in dialog.banner.get_title()
    finally:
        dialog.destroy()


def test_dmm_update_dialog_constrains_width_for_long_post_update_backup_message() -> None:
    """Long post-update backup messages wrap instead of widening past the default dialog width."""
    release = DmmReleaseInfo(
        version="1.2.0",
        tag_name="v1.2.0",
        release_date="2026-10-02T22:00:00Z",
        changelog_markdown="## Changelog\n* Improvements",
        is_newer=True,
    )
    dialog = DmmUpdateDialog(parent=None, release=release)
    long_message = (
        "Updated to 1.2.0. Your previous installation is saved at "
        "/home/very-long-username/.local/share/dunamodmanager/"
        "app.backup.1234567890abcdef/app. "
        "You can remove that backup after verifying the update."
    )
    try:
        dialog._on_update_success(
            DmmUpdateResult(
                success=True,
                message=long_message,
                needs_restart=True,
                previous_version="1.0.0",
                new_version="1.2.0",
            )
        )
        default_width, _default_height = dialog.get_default_size()
        min_width, nat_width, _, _ = dialog.measure(Gtk.Orientation.HORIZONTAL, -1)

        assert dialog.status_label.get_text() == long_message
        assert dialog.status_label.get_tooltip_text() == long_message
        assert dialog.status_label.get_wrap() is True
        assert dialog.status_label.get_wrap_mode() == Pango.WrapMode.WORD_CHAR
        assert min_width <= default_width
        assert nat_width <= default_width

        dialog._handle_failure("Simulated error")
        assert dialog.status_label.get_text() == ""
        assert dialog.status_label.get_tooltip_text() is None
    finally:
        dialog.destroy()


def test_dmm_update_dialog_exception_flow() -> None:
    """Test handling unexpected exceptions during update worker execution."""
    release = DmmReleaseInfo(
        version="1.2.0",
        tag_name="v1.2.0",
        release_date="2026-10-02T22:00:00Z",
        changelog_markdown="## Changelog",
        is_newer=True,
    )
    dialog = DmmUpdateDialog(parent=None, release=release)

    dialog._on_update_error(RuntimeError("Network connection reset"))

    assert dialog.spinner.get_visible() is False
    assert dialog.btn_update.get_sensitive() is True
    assert dialog.btn_later.get_sensitive() is True
    assert dialog.banner.get_revealed() is True
    assert "Network connection reset" in dialog.banner.get_title()


def _find_first_label_matching(root: Gtk.Widget, substring: str) -> Gtk.Label | None:
    if isinstance(root, Gtk.Label) and substring in root.get_text():
        return root
    child = root.get_first_child()
    while child is not None:
        match = _find_first_label_matching(child, substring)
        if match is not None:
            return match
        child = child.get_next_sibling()
    return None


def test_dmm_update_dialog_header_avoids_double_escaping() -> None:
    """Release version with XML punctuation renders cleanly without double-escaped entities."""
    release = DmmReleaseInfo(
        version="1.2.3 & 'rc1'",
        tag_name="v1.2.3",
        release_date="2026-10-02T22:00:00Z",
        changelog_markdown="Notes",
        is_newer=True,
    )
    dialog = DmmUpdateDialog(parent=None, release=release)
    try:
        header_lbl = _find_first_label_matching(dialog.get_content(), "1.2.3")
        assert header_lbl is not None
        assert "1.2.3 & 'rc1'" in header_lbl.get_text()
        assert "&amp;" not in header_lbl.get_text()
        assert "&apos;" not in header_lbl.get_text()
        Pango.parse_markup(header_lbl.get_label(), -1, "\0")
    finally:
        dialog.destroy()


def test_dmm_update_dialog_blocks_close_during_active_update_and_guards_late_callbacks(
    monkeypatch,
) -> None:
    """Active update blocks closing, and post-close progress/completion callbacks are no-ops."""
    release = DmmReleaseInfo(
        version="2.1.0",
        tag_name="v2.1.0",
        release_date="2026-10-02T22:00:00Z",
        changelog_markdown="Notes",
        is_newer=True,
    )
    captured: dict[str, object] = {}

    def queued_bg(worker, *, on_success, on_error):
        captured["worker"] = worker
        captured["on_success"] = on_success
        captured["on_error"] = on_error

    progress_refs: list = []
    manager = MagicMock()

    def fake_apply(_rel, on_progress=None):
        progress_refs.append(on_progress)
        return DmmUpdateResult(success=True, message="Done", needs_restart=False)

    manager.apply_dmm_update.side_effect = fake_apply
    callback = MagicMock()

    monkeypatch.setattr(dmm_update_dialog, "run_in_background", queued_bg)
    dialog = DmmUpdateDialog(
        parent=None, release=release, manager=manager, on_updated_callback=callback
    )
    try:
        dialog.btn_update.emit("clicked")
        assert dialog._updating is True

        # Close attempts are blocked while update is active
        assert dialog._on_close_request(dialog) is True
        dialog.close()
        assert dialog._closed is False

        # Progress callback updates status while dialog is open
        worker = captured["worker"]
        result = worker()  # type: ignore[operator]
        progress_cb = progress_refs[0]
        progress_cb("Downloading package...", 0.5)
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)
        assert dialog.status_label.get_text() == "Downloading package..."

        # Completion re-enables closing
        on_success = captured["on_success"]
        on_success(result)  # type: ignore[operator]
        assert dialog._updating is False
        assert dialog._on_close_request(dialog) is False
        dialog.close()
        assert dialog._closed is True

        # Late progress or completion callbacks after close must not mutate widgets or fire callback
        progress_cb("Stale late progress", 0.9)
        while ctx.pending():
            ctx.iteration(False)
        assert dialog.status_label.get_text() != "Stale late progress"

        on_success(DmmUpdateResult(success=True, message="Late", needs_restart=True))  # type: ignore[operator]
        callback.assert_called_once()
    finally:
        dialog.destroy()


def test_dmm_update_dialog_reuses_manager_service_and_guards_duplicate_clicks(
    monkeypatch,
) -> None:
    from dunamodmanager.core.services.dmm_update_service import DmmUpdateService

    service = DmmUpdateService(current_version="1.0.0", repo="example/custom-repo")
    manager = MagicMock(dmm_update_service=service)
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)
    dispatched = []
    monkeypatch.setattr(
        dmm_update_dialog,
        "run_in_background",
        lambda worker, *, on_success, on_error: dispatched.append(worker),
    )
    dialog = DmmUpdateDialog(parent=None, release=release, manager=manager)
    try:
        assert dialog._update_service is service
        dialog.btn_update.emit("clicked")
        dialog.btn_update.emit("clicked")
        assert len(dispatched) == 1
    finally:
        dialog.destroy()


@pytest.mark.parametrize("size", [(680, 560), (400, 360)])
def test_replace_appimage_reachable_with_long_notes_requires_confirmation(
    monkeypatch, tmp_path, size
):
    from dunamodmanager.core.services.appimage_update import ImageAsset
    from dunamodmanager.core.services.dmm_update_service import DmmUpdateService

    image = tmp_path / "Personal & portable"
    monkeypatch.setenv("DMM_APPIMAGE", "1")
    monkeypatch.setattr(dmm_update_dialog, "eligible_image", lambda: image)
    monkeypatch.setattr(
        dmm_update_dialog,
        "run_in_background",
        lambda worker, *, on_success, on_error: on_success(worker()),
    )
    confirmations = []
    monkeypatch.setattr(
        dmm_update_dialog.Adw.AlertDialog,
        "present",
        lambda alert, _parent: confirmations.append(alert),
    )
    apply = MagicMock(
        return_value=DmmUpdateResult(True, "", needs_restart=True, restart_digest="a" * 64)
    )
    service = DmmUpdateService()
    monkeypatch.setattr(service, "apply_update", apply)
    release = DmmReleaseInfo(
        "2.0.0",
        "v2.0.0",
        "",
        "## Changes\n" + "- **Improved** application startup and update handling.\n" * 100,
        is_newer=True,
        image=ImageAsset("unused", 1, "a" * 64),
    )
    dialog = DmmUpdateDialog(None, release, manager=MagicMock(dmm_update_service=service))
    try:
        dialog.set_default_size(*size)
        Gtk.Widget.set_visible(dialog, True)
        scroll = dialog.rich_text_container.get_child().get_vadjustment()
        wait_until(lambda: scroll.get_upper() > scroll.get_page_size() > 0)
        scroll.set_value(scroll.get_upper() - scroll.get_page_size())
        assert scroll.get_value() > 0
        for action in (dialog.btn_later, *find_widgets(dialog, Gtk.LinkButton), dialog.btn_update):
            ok, bounds = action.compute_bounds(dialog)
            assert ok and action.get_mapped()
            assert 0 <= bounds.get_x() < bounds.get_x() + bounds.get_width() <= dialog.get_width()
            assert 0 <= bounds.get_y() < bounds.get_y() + bounds.get_height() <= dialog.get_height()

        dialog.btn_update.emit("clicked")
        assert str(image) in confirmations[-1].get_body()
        confirmations[-1].emit("response", "cancel")
        apply.assert_not_called()
        dialog.btn_update.emit("clicked")
        confirmations[-1].emit("response", "replace")
        assert apply.call_args.kwargs["approved_image"] == str(image)
        assert dialog.btn_restart.get_visible()
        assert not dialog.btn_update.get_visible()
    finally:
        dialog.destroy()
