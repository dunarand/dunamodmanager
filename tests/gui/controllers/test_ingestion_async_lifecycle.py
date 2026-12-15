from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from requests import HTTPError, Response

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.dialogs import provider_mod_dialog
from tests.async_helpers import run_in_background_sync


@pytest.fixture(params=["github", "thunderstore"])
def provider_dialog(request, monkeypatch, test_plugin):
    provider = request.param
    dialog_type, url, method_names = {
        "github": (
            provider_mod_dialog.AddGitHubModDialog,
            "https://github.com/TestAuthor/SampleMod",
            (
                "fetch_github_repo_summary",
                "ingest_github_mod_from_path",
                "download_github_release_asset",
            ),
        ),
        "thunderstore": (
            provider_mod_dialog.AddThunderstoreModDialog,
            "https://thunderstore.io/c/test-community/p/TestAuthor/SampleMod/",
            (
                "fetch_thunderstore_package_summary",
                "ingest_thunderstore_mod_from_path",
                "download_thunderstore_package",
            ),
        ),
    }[provider]
    controller = MagicMock()
    controller.manager.db.identities.get_by_provider.return_value = None
    dialog = dialog_type(controller, test_plugin.game_id)
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", run_in_background_sync)
    dialog.url_row.set_text(url)
    toasts = MagicMock()
    monkeypatch.setattr(dialog.toast_overlay, "add_toast", toasts)
    fetch, ingest, download = [getattr(controller.manager, name) for name in method_names]
    fetch.return_value = SimpleNamespace(
        name="Sample Mod",
        author="Test Author",
        latest_version="1.2.3",
        latest_assets=[{"file_id": "sample_asset", "file_name": "sample.zip"}],
    )
    try:
        yield SimpleNamespace(
            widget=dialog,
            controller=controller,
            fetch=fetch,
            ingest=ingest,
            download=download,
            toasts=toasts,
            keys=f"ui.dialogs.add_{provider}_mod",
            url=url,
        )
    finally:
        dialog.destroy()


@pytest.mark.parametrize(
    ("status", "reason"), [(None, ""), (404, "Not Found"), (429, "Rate Limit Exceeded")]
)
def test_provider_fetch_restores_controls(provider_dialog, monkeypatch, status, reason):
    case = provider_dialog
    dialog = case.widget
    failure = None
    if status is not None:
        response = Response()
        response.status_code = status
        failure = HTTPError(f"{status} {reason} <provider> & retry", response=response)
        case.fetch.side_effect = failure
    pending = MagicMock()
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", pending)

    dialog.fetch_btn.emit("clicked")
    assert not dialog.fetch_btn.get_sensitive()
    assert dialog.fetch_btn.get_label() == translate(f"{case.keys}.fetching_btn")
    case.fetch.assert_not_called()
    pending.assert_called_once()
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", run_in_background_sync)
    run_in_background_sync(*pending.call_args.args)
    case.fetch.assert_called_once()
    assert case.fetch.call_args.args == (case.url,)
    assert case.fetch.call_args.kwargs["include_readme"] is True
    assert dialog.fetch_btn.get_sensitive()
    assert dialog.fetch_btn.get_label() == translate(f"{case.keys}.fetch_btn")
    if failure is None:
        assert dialog.summary_group.get_visible()
        assert dialog.name_row.get_text() == "Sample Mod"
        assert dialog.get_selected_version() == "1.2.3"
        assert dialog.confirm_btn.get_sensitive()
        case.toasts.assert_not_called()
    else:
        assert not dialog.summary_group.get_visible()
        case.toasts.assert_called_once()
        toast = case.toasts.call_args.args[0]
        assert toast.get_title() == translate(f"{case.keys}.fetch_failed_toast", error=str(failure))
        assert not toast.get_use_markup()


@pytest.mark.parametrize("outcome", ["success", "error", "closed_success", "closed_error"])
def test_provider_local_ingest_completion(provider_dialog, monkeypatch, tmp_path, outcome):
    case = provider_dialog
    dialog = case.widget
    archive = tmp_path / "sample.zip"
    archive.touch()
    dialog.set_local_path(archive)
    dialog.name_row.set_text("Custom mod")
    assert dialog.confirm_btn.get_sensitive()
    case.ingest.return_value = "new_mod_uid"
    error = OSError("archive <unreadable> & retry")
    if outcome.endswith("error"):
        case.ingest.side_effect = error
    pending = MagicMock()
    close = MagicMock()
    monkeypatch.setattr(dialog, "close", close)
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", pending)

    dialog.confirm_btn.emit("clicked")
    assert not dialog.confirm_btn.get_sensitive()
    case.ingest.assert_not_called()
    pending.assert_called_once()
    if outcome.startswith("closed"):
        assert dialog.emit("close-request") is False
    run_in_background_sync(*pending.call_args.args)

    case.ingest.assert_called_once()
    assert case.ingest.call_args.args[:2] == (dialog.game_id, archive)
    assert case.ingest.call_args.kwargs["custom_name"] == "Custom mod"
    window = case.controller.window
    if outcome == "success":
        close.assert_called_once_with()
        case.controller.show_toast.assert_called_once_with(
            translate(
                "ui.controllers.mod_actions.ingestion.ingest_success_single", name="Custom mod"
            )
        )
        window.load_mods_from_db.assert_called_once()
        window.load_mods_from_db.call_args.kwargs["on_loaded"]()
        window.navigation.switch_to_mods_list.assert_called_once_with(dialog.game_id, "new_mod_uid")
        case.toasts.assert_not_called()
    else:
        close.assert_not_called()
        case.controller.show_toast.assert_not_called()
        window.load_mods_from_db.assert_not_called()
        window.navigation.switch_to_mods_list.assert_not_called()
        if outcome == "error":
            assert dialog.confirm_btn.get_sensitive()
            case.toasts.assert_called_once()
            assert case.toasts.call_args.args[0].get_title() == translate(
                "ui.controllers.mod_actions.ingestion.ingest_failed", error=str(error)
            )
        else:
            assert not dialog.confirm_btn.get_sensitive()
            case.toasts.assert_not_called()


@pytest.mark.parametrize("close_pending", [False, True])
def test_provider_download_error_recovers_open_dialog(provider_dialog, monkeypatch, close_pending):
    case = provider_dialog
    dialog = case.widget
    dialog.fetch_btn.emit("clicked")
    assert dialog.confirm_btn.get_sensitive()
    pending = MagicMock()
    error = OSError("download <offline> & retry")
    case.download.side_effect = error
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", pending)

    dialog.confirm_btn.emit("clicked")
    assert not dialog.confirm_btn.get_sensitive()
    pending.assert_called_once()
    if close_pending:
        assert dialog.emit("close-request") is False
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", run_in_background_sync)
    run_in_background_sync(*pending.call_args.args)

    case.download.assert_called_once()
    assert case.download.call_args.args == (dialog.game_id, case.url)
    case.controller.window.switch_to_downloads.assert_not_called()
    if close_pending:
        assert not dialog.confirm_btn.get_sensitive()
        case.toasts.assert_not_called()
    else:
        assert dialog.confirm_btn.get_sensitive()
        case.toasts.assert_called_once()
        assert case.toasts.call_args.args[0].get_title() == translate(
            f"{case.keys}.download_failed_toast", error=str(error)
        )


@pytest.mark.parametrize("failure", [None, OSError("provider disconnected")])
def test_provider_fetch_discards_completion_after_close(provider_dialog, monkeypatch, failure):
    case = provider_dialog
    dialog = case.widget
    case.fetch.side_effect = failure
    pending = MagicMock()
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", pending)

    dialog.fetch_btn.emit("clicked")
    pending.assert_called_once()
    assert dialog.emit("close-request") is False
    run_in_background_sync(*pending.call_args.args)

    case.fetch.assert_called_once()
    assert not dialog.fetch_btn.get_sensitive()
    assert not dialog.summary_group.get_visible()
    assert not dialog.name_row.get_text()
    case.toasts.assert_not_called()
    dialog.fetch_btn.emit("clicked")
    pending.assert_called_once()


@pytest.mark.parametrize("stale_failure", [None, OSError("stale provider timeout")])
def test_provider_fetch_ignores_stale_completion_while_newer_fetch_active(
    provider_dialog, monkeypatch, stale_failure
):
    """Older fetches finishing during a newer fetch keep state and controls intact."""
    case = provider_dialog
    dialog = case.widget
    pending: list[tuple] = []
    monkeypatch.setattr(
        provider_mod_dialog,
        "run_in_background",
        lambda task, on_success=None, on_error=None: pending.append((task, on_success, on_error)),
    )

    old_summary = SimpleNamespace(
        name="Older Mod",
        author="Older Author",
        latest_version="1.0.0",
        latest_assets=[{"file_id": "old_asset", "file_name": "old.zip"}],
    )
    new_summary = SimpleNamespace(
        name="Newer Mod",
        author="Newer Author",
        latest_version="2.0.0",
        latest_assets=[{"file_id": "new_asset", "file_name": "new.zip"}],
    )

    # Start fetch 1, then overlap fetch 2 via entry apply while fetch 1 is still pending.
    dialog.fetch_btn.emit("clicked")
    assert len(pending) == 1
    first_task, first_success, first_error = pending.pop()
    assert not dialog.fetch_btn.get_sensitive()

    dialog.url_row.emit("apply")
    assert len(pending) == 1
    second_task, second_success, _second_error = pending.pop()
    assert not dialog.fetch_btn.get_sensitive()

    # Older fetch resolves first (success or error) and must be ignored.
    if stale_failure is None:
        case.fetch.return_value = old_summary
        first_success(first_task())
    else:
        case.fetch.side_effect = stale_failure
        with pytest.raises(OSError):
            first_task()
        first_error(stale_failure)

    assert not dialog.fetch_btn.get_sensitive()
    assert dialog.fetch_btn.get_label() == translate(f"{case.keys}.fetching_btn")
    assert dialog.fetched_summary is None
    assert not dialog.summary_group.get_visible()
    case.toasts.assert_not_called()

    # Newer fetch completes and populates the dialog.
    case.fetch.side_effect = None
    case.fetch.return_value = new_summary
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", run_in_background_sync)
    second_success(second_task())

    assert dialog.fetch_btn.get_sensitive()
    assert dialog.fetch_btn.get_label() == translate(f"{case.keys}.fetch_btn")
    assert dialog.fetched_summary is new_summary
    assert dialog.name_row.get_text() == "Newer Mod"
    assert dialog.author_row.get_subtitle() == "Newer Author"
    assert dialog.get_selected_version() == "2.0.0"
    assert dialog.summary_group.get_visible()
    case.toasts.assert_not_called()


@pytest.mark.parametrize("stale_failure", [None, OSError("late stale failure")])
def test_provider_fetch_ignores_out_of_order_completion_after_newer_fetch_finishes(
    provider_dialog, monkeypatch, stale_failure
):
    """A late stale fetch resolving after a newer fetch succeeded preserves the newer metadata."""
    case = provider_dialog
    dialog = case.widget
    pending: list[tuple] = []

    second_url = (
        "https://github.com/NewAuthor/NewMod"
        if isinstance(dialog, provider_mod_dialog.AddGitHubModDialog)
        else "https://thunderstore.io/c/test-community/p/NewAuthor/NewMod/"
    )
    old_summary = SimpleNamespace(
        name="Stale Mod",
        author="Stale Author",
        provider_mod_id="TestAuthor/SampleMod",
        latest_version="1.0.0",
        latest_assets=[{"file_id": "stale_asset", "file_name": "stale.zip"}],
    )
    new_summary = SimpleNamespace(
        name="Current Mod",
        author="Current Author",
        provider_mod_id="NewAuthor/NewMod",
        latest_version="3.1.0",
        latest_assets=[{"file_id": "current_asset", "file_name": "current.zip"}],
    )

    # Start fetch 1 on original URL.
    monkeypatch.setattr(
        provider_mod_dialog,
        "run_in_background",
        lambda task, on_success=None, on_error=None: pending.append((task, on_success, on_error)),
    )
    dialog.fetch_btn.emit("clicked")
    first_task, first_success, first_error = pending.pop()
    assert not dialog.fetch_btn.get_sensitive()

    # Editing the URL invalidates fetch 1 and restores the fetch button for the new URL.
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", run_in_background_sync)
    dialog.url_row.set_text(second_url)
    assert dialog.fetch_btn.get_sensitive()
    assert dialog.fetch_btn.get_label() == translate(f"{case.keys}.fetch_btn")

    # Start and complete fetch 2 first.
    monkeypatch.setattr(
        provider_mod_dialog,
        "run_in_background",
        lambda task, on_success=None, on_error=None: pending.append((task, on_success, on_error)),
    )
    dialog.fetch_btn.emit("clicked")
    second_task, second_success, _second_error = pending.pop()

    case.fetch.return_value = new_summary
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", run_in_background_sync)
    second_success(second_task())

    assert dialog.fetched_summary is new_summary
    assert dialog.name_row.get_text() == "Current Mod"
    assert dialog.author_row.get_subtitle() == "Current Author"
    assert dialog.get_selected_version() == "3.1.0"
    assert dialog.fetch_btn.get_sensitive()
    assert dialog.confirm_btn.get_sensitive()

    # Late resolution of fetch 1 must not clobber newer data or toast an error.
    if stale_failure is None:
        case.fetch.return_value = old_summary
        first_success(first_task())
    else:
        case.fetch.side_effect = stale_failure
        with pytest.raises(OSError):
            first_task()
        first_error(stale_failure)

    assert dialog.fetched_summary is new_summary
    assert dialog.name_row.get_text() == "Current Mod"
    assert dialog.author_row.get_subtitle() == "Current Author"
    assert dialog.get_selected_version() == "3.1.0"
    assert dialog.fetch_btn.get_sensitive()
    assert dialog.confirm_btn.get_sensitive()
    case.toasts.assert_not_called()


def test_github_download_snapshots_asset_on_main_thread_before_worker_runs(
    monkeypatch, test_plugin
):
    """Confirming a GitHub download captures asset_id on the main loop without worker GTK access."""
    controller = MagicMock()
    controller.manager.db.identities.get_by_provider.return_value = None
    controller.manager.download_github_release_asset.return_value = "mod-uid-1"
    dialog = provider_mod_dialog.AddGitHubModDialog(controller, test_plugin.game_id)
    try:
        monkeypatch.setattr(provider_mod_dialog, "run_in_background", run_in_background_sync)
        url = "https://github.com/TestAuthor/SampleMod"
        dialog.url_row.set_text(url)
        dialog.apply_fetched_summary(
            SimpleNamespace(
                name="Sample Mod",
                author="Test Author",
                latest_version="2.0.0",
                releases=[
                    SimpleNamespace(
                        release_id="r2",
                        tag_name="v2.0.0",
                        name="v2.0.0",
                        version="2.0.0",
                        is_prerelease=False,
                        assets=[
                            {"file_id": "asset-primary", "file_name": "primary.zip"},
                            {"file_id": "asset-alt", "file_name": "alt.zip"},
                        ],
                    ),
                    SimpleNamespace(
                        release_id="r1",
                        tag_name="v1.0.0",
                        name="v1.0.0",
                        version="1.0.0",
                        is_prerelease=False,
                        assets=[{"file_id": "asset-old", "file_name": "old.zip"}],
                    ),
                ],
            )
        )
        dialog.asset_combo.set_selected(1)
        assert dialog.confirm_btn.get_sensitive()

        pending: list[tuple] = []
        monkeypatch.setattr(
            provider_mod_dialog,
            "run_in_background",
            lambda task, on_success=None, on_error=None: pending.append(
                (task, on_success, on_error)
            ),
        )
        dialog.confirm_btn.emit("clicked")
        assert len(pending) == 1
        task, on_success, _on_error = pending.pop()

        # Release changes while confirming must be ignored, and worker execution must not touch GTK.
        dialog.release_combo.set_selected(1)
        assert [a["file_id"] for a in dialog.available_assets] == ["asset-primary", "asset-alt"]
        monkeypatch.setattr(
            dialog.asset_combo,
            "get_selected",
            lambda: (_ for _ in ()).throw(AssertionError("worker accessed GTK widget")),
        )
        dialog.available_assets.clear()

        result_uid = task()
        assert result_uid == "mod-uid-1"
        controller.manager.download_github_release_asset.assert_called_once_with(
            test_plugin.game_id,
            url,
            asset_id="asset-alt",
            custom_name="Sample Mod",
            custom_version="2.0.0",
        )
        on_success(result_uid)
    finally:
        dialog.destroy()
