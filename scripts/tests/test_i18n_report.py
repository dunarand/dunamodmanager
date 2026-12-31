"""Tests for read-only PR impact projection, progress dashboard, and fork-safe workflows."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from dunamodmanager.core import message_contracts
from scripts.i18n_tools import catalog as catalogs
from scripts.i18n_tools import cli, freshness, report, sync

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def report_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Create a multi-owner workspace for PR impact and dashboard tests."""
    translations = tmp_path / "translations"
    app_en = translations / "en-US.json"
    app_en.parent.mkdir(parents=True)
    app_en.write_text(
        json.dumps(
            {
                "ui": {
                    "keep": "Keep",
                    "edited": "Edited {count} items",
                    "added": "Brand new label",
                    "moved_dst": "Moved label",
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    app_de = app_en.with_name("de-DE.json")
    app_de.write_text(
        json.dumps(
            {
                "ui": {
                    "keep": "Behalten",
                    "edited": "Bearbeitet",
                    "removed": "Veraltet",
                    "moved_src": "Verschobenes Label",
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    freshness.save_review_metadata(
        freshness.metadata_path(app_en, "de-DE"),
        locale="de-DE",
        owner="app",
        records={
            "ui.keep": freshness.ReviewRecord.from_messages("Keep", "Behalten"),
            "ui.moved_src": freshness.ReviewRecord.from_messages(
                "Moved label", "Verschobenes Label"
            ),
        },
    )

    legacy_en = translations / "game_plugins" / "en-US.json"
    legacy_en.parent.mkdir(parents=True)
    legacy_en.write_text("{}", encoding="utf-8")

    src = tmp_path / "source"
    src.mkdir()
    (src / "view.py").write_text('translate("ui.keep")\n', encoding="utf-8")

    game_dir = src / "configs" / "plugins" / "test_game"
    (game_dir / "translations").mkdir(parents=True)
    game_en = game_dir / "translations" / "en-US.json"
    game_en.write_text(json.dumps({"hint": "Game hint"}), encoding="utf-8")
    (game_dir / "tools.yaml").write_text(
        "tools:\n  - name: Tool\n    description: i18n:local.hint\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(catalogs, "DEFAULT_CATALOG", app_en)
    monkeypatch.setattr(catalogs, "DEFAULT_PLUGIN_CATALOG", legacy_en)

    return {
        "src": src,
        "app_en": app_en,
        "app_de": app_de,
        "legacy_en": legacy_en,
        "game_en": game_en,
    }


def test_pr_impact_projects_sync_read_only_and_separates_errors_from_incomplete_locales(
    report_workspace: dict[str, Path],
) -> None:
    src = report_workspace["src"]
    app_en = report_workspace["app_en"]
    app_de = report_workspace["app_de"]

    # Declare move ui.moved_src -> ui.moved_dst in migrations.json.
    sync.save_migrations(
        sync.migrations_path(app_en),
        sync.MigrationManifest(
            moves=(sync.MoveDeclaration.create("app", "ui.moved_src", "app", "ui.moved_dst"),)
        ),
    )

    base_english = {
        "app": {
            "ui.keep": "Keep",
            "ui.edited": "Edited",  # contract changed in head to include {count}
            "ui.removed": "Removed label",
            "ui.moved_src": "Moved label",
        },
        "legacy": {},
        "plugin:test_game": {"hint": "Game hint"},
    }
    base_locales = {
        "de-DE": {
            "app": {
                "ui.keep": "Behalten",
                "ui.edited": "Bearbeitet",  # untouched in PR; English added {count} -> quarantine
                "ui.removed": "Veraltet",
                "ui.moved_src": "Verschobenes Label",
            }
        }
    }

    owner_masters = {catalogs.catalog_owner(p): p for p in catalogs.read_catalog_paths(None, src)}
    app_de_before = app_de.read_bytes()

    impact = report.analyze_pr_impact(
        owner_masters=owner_masters,
        default_catalog=app_en,
        locales=["de-DE"],
        base_english=base_english,
        base_locales=base_locales,
        load_catalog_fn=catalogs.load_catalog,
        flatten_catalog_fn=catalogs.flatten_catalog,
        contract_error_fn=message_contracts.translation_contract_error,
    )

    # Working tree stayed 100% read-only!
    assert app_de.read_bytes() == app_de_before
    # Passed because incomplete locales are informational and untouched English-contract break is quarantined.
    assert impact.passed is True
    assert impact.projected_moves == ("app::ui.moved_src->app::ui.moved_dst",)
    assert impact.projected_pruned_keys == {"de-DE": ["app::ui.removed"]}
    assert any("ui.edited" in q for q in impact.quarantined_translations)

    md = report.render_pr_impact_markdown(impact)
    assert report.PR_IMPACT_MARKER in md
    assert "### English Changes by Owner" in md
    assert "### Source Deletions" in md
    assert "`app::ui.removed`" in md
    assert "### Projected CI Synchronization" in md
    assert "### Quarantined Translations (Needs Review)" in md
    assert "### Incomplete & Outdated Locales (Informational)" in md

    # Now submit a newly edited incompatible translation -> blocking contract error!
    bad_de = catalogs.load_catalog(app_de)
    catalogs.set_nested(bad_de, "ui.edited", "Neu bearbeitet ohne Platzhalter")
    catalogs.save_catalog_atomic(app_de, bad_de)
    failing = report.analyze_pr_impact(
        owner_masters=owner_masters,
        default_catalog=app_en,
        locales=["de-DE"],
        base_english=base_english,
        base_locales=base_locales,
        load_catalog_fn=catalogs.load_catalog,
        flatten_catalog_fn=catalogs.flatten_catalog,
        contract_error_fn=message_contracts.translation_contract_error,
    )
    assert failing.passed is False
    assert any("ui.edited" in err for err in failing.contract_errors)
    assert "### Validation Errors (Blocking)" in report.render_pr_impact_markdown(failing)


def test_dashboard_totals_empty_components_and_stale_reports(
    report_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = report_workspace["src"]
    app_en = report_workspace["app_en"]

    # Record an older checkpoint revision so the report is detected as stale.
    sync._write_bytes_atomic(
        sync.checkpoint_path(app_en),
        sync._serialize_json_bytes(
            sync.SyncCheckpoint(
                last_synced_revision="old-rev-111",
                applied_move_ids=(),
                known_owners=("app", "legacy", "plugin:test_game"),
            ).to_dict()
        ),
    )

    assert (
        cli.main(
            [
                "dashboard",
                "--path",
                str(src),
                "--revision",
                "new-rev-222",
                "--refreshed-at",
                "2026-12-26T05:00:00Z",
                "--last-successful-refresh",
                "2026-12-25T04:00:00Z",
                "--sync-status",
                "pending",
                "--sync-detail",
                "Rolling synchronization PR is open.",
                "--repo-url",
                "https://github.com/dunarand/dunamodmanager",
                "--open-sync-pr-url",
                "https://github.com/dunarand/dunamodmanager/pull/999",
            ]
        )
        == 0
    )
    md = capsys.readouterr().out
    assert report.DASHBOARD_MARKER in md
    assert "`new-rev-222`" in md
    assert "`old-rev-111`" in md
    assert "**Pending synchronization**" in md
    assert "Report reflects pending, failed, or un-synchronized changes." in md
    assert "https://github.com/dunarand/dunamodmanager/pull/999" in md
    assert "actions/workflows/i18n-review.yml" in md
    # Separate Application, Plugins, and Help rows; empty Help component renders N/A.
    assert "| `de-DE` | Application |" in md
    assert "| `de-DE` | Plugins |" in md
    assert "| `de-DE` | Help | N/A (0/0) | N/A (0/0) |" in md

    # Verify stale detection directly on DashboardData:
    unchanged_since_checkpoint = report.DashboardData(
        analyzed_revision="rev-b",
        refreshed_at="2026-12-26T05:00:00Z",
        last_successful_refresh="2026-12-26T04:00:00Z",
        checkpoint_revision="rev-a",
        sync_status="ok",
        sync_detail=None,
        repo_url=None,
        open_sync_pr_url=None,
        locale_reports=(),
        help_totals_by_locale={},
    )
    assert unchanged_since_checkpoint.is_stale is False

    fresh_data = report.DashboardData(
        analyzed_revision="rev-b",
        refreshed_at="2026-12-26T05:00:00Z",
        last_successful_refresh="2026-12-26T05:00:00Z",
        checkpoint_revision="rev-b",
        sync_status="ok",
        sync_detail=None,
        repo_url=None,
        open_sync_pr_url=None,
        locale_reports=(),
        help_totals_by_locale={},
    )
    assert fresh_data.is_stale is False


def test_fork_pr_and_dashboard_workflows_isolate_privileged_jobs() -> None:
    pr_impact = yaml.safe_load(
        (ROOT / ".github/workflows/i18n-pr-impact.yml").read_text(encoding="utf-8")
    )
    pr_comment = yaml.safe_load(
        (ROOT / ".github/workflows/i18n-pr-comment.yml").read_text(encoding="utf-8")
    )
    dashboard = yaml.safe_load(
        (ROOT / ".github/workflows/i18n-dashboard.yml").read_text(encoding="utf-8")
    )

    # 1. PR impact check runs on contributor PR code with strictly read-only permissions.
    assert pr_impact["permissions"] == {"contents": "read"}
    impact_events = pr_impact.get("on", pr_impact.get(True))
    assert "pull_request" in impact_events
    assert "pull_request_target" not in impact_events
    impact_paths = set(impact_events["pull_request"]["paths"])
    assert "**/*.py" not in impact_paths
    assert "**/*.yaml" not in impact_paths
    assert {
        "src/dunamodmanager/translations/**",
        "src/dunamodmanager/configs/plugins/**/translations/**",
        "src/dunamodmanager/configs/plugins/**/*.yaml",
    } <= impact_paths
    for job in pr_impact["jobs"].values():
        assert "permissions" not in job
        for step in job["steps"]:
            if "run" in step:
                assert "${{" not in step["run"]

    # 2. PR comment job runs only via workflow_run on default-branch code (fork-PR safe).
    comment_events = pr_comment.get("on", pr_comment.get(True))
    assert set(comment_events) == {"workflow_run"}
    assert pr_comment["permissions"] == {
        "contents": "read",
        "pull-requests": "write",
    }
    comment_steps = pr_comment["jobs"]["comment"]["steps"]
    checkout = next(s for s in comment_steps if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    for step in comment_steps:
        if "run" in step:
            assert "${{" not in step["run"]

    # 3. Dashboard job has NO contents:write (zero tracked report churn) and never runs on PRs.
    dash_events = dashboard.get("on", dashboard.get(True))
    assert {"workflow_run", "workflow_dispatch"} <= set(dash_events)
    assert "schedule" not in dash_events
    assert "pull_request" not in dash_events
    assert "pull_request_target" not in dash_events
    assert dashboard["permissions"] == {
        "contents": "read",
        "issues": "write",
        "actions": "read",
        "pull-requests": "read",
    }
    for step in dashboard["jobs"]["dashboard"]["steps"]:
        if "run" in step:
            assert "${{" not in step["run"]


def test_dashboard_help_totals_exclude_generated_glossary(
    report_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from dunamodmanager.core.services.wiki_docs_service import WikiDocsService

    src = report_workspace["src"]
    wiki = src.parent / "docs" / "wiki"
    wiki.mkdir(parents=True)
    home = wiki / "Home.md"
    home.write_text("# Home\n", encoding="utf-8")
    guide = wiki / "Guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    (wiki / "Glossary.md").write_text("# Glossary\n", encoding="utf-8")

    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "Home.md").write_text("# Startseite\n", encoding="utf-8")
    (de_dir / "Glossary.md").write_text("# Glossar\n", encoding="utf-8")
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {"Home": {"english_sha256": WikiDocsService.english_digest(home)}},
            }
        ),
        encoding="utf-8",
    )

    assert cli.main(["dashboard", "--path", str(src), "--revision", "rev-1"]) == 0
    md = capsys.readouterr().out
    # Only Home and Guide are manual Help pages (1/2 = 50.0%); Glossary is excluded.
    assert "| `de-DE` | Help | 50.0% (1/2) | 50.0% (1/2) | 1 | 0 | 1 | 0 |" in md


def test_dashboard_help_only_locale_and_filterable_report(report_workspace, capsys):
    src = report_workspace["src"]
    wiki = src.parent / "docs/wiki"
    folder = wiki / "locales/fr-FR"
    folder.mkdir(parents=True)
    (wiki / "Guide.md").write_text("# Guide\n")
    (folder / "Guide.md").write_text("# <script>test</script>\n")
    (wiki / "Other.md").write_text("# Other\n")
    (folder / "Other.md").write_text("# Autre\n")
    (folder / "manifest.json").write_text(
        json.dumps({"version": 1, "pages": {"Other": {"withdrawn": True}}})
    )
    output = src.parent / "reports"
    assert cli.main(["dashboard", "--path", str(src), "--details-dir", str(output)]) == 0
    assert "| `fr-FR` | Help | 50.0% (1/2)" in capsys.readouterr().out
    details = (output / "fr-FR.html").read_text()
    assert "Guide.md" in details and "&lt;script&gt;test" in details
    assert "just tr review fr-FR --component help" in details
