"""End-to-end tests for CLI and GitHub translator review workflows."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
import yaml

from dunamodmanager.core import message_contracts
from scripts.i18n_tools import catalog as catalogs
from scripts.i18n_tools import cli, coverage, freshness, review, review_commands

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def review_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Build a multi-owner workspace with terminology and a partial locale."""
    docs = tmp_path / "docs"
    (docs / "wiki").mkdir(parents=True)
    (docs / "wiki" / "Managing-Mods.md").write_text("# Managing Mods\n", encoding="utf-8")
    (docs / "terminology.yaml").write_text(
        "staging:\n"
        "  term: Staging\n"
        "  definition: Preparing selected mod files in managed storage.\n"
        "  example: Stage a mod before deploying it.\n"
        "  related: []\n"
        "  avoid: []\n"
        "  implementation: [ModService.stage_mod]\n"
        "  guidance: Use stage for preparing files before deployment.\n"
        "  guide: Managing-Mods.md\n"
        "deployment:\n"
        "  term: Deployment\n"
        "  definition: Linking or copying staged files into the game directory.\n"
        "  example: Deploy enabled mods.\n"
        "  related: [staging]\n"
        "  avoid: []\n"
        "  implementation: [ModService.enable_mod]\n"
        "  guidance: Use deploy for placing files at game targets.\n"
        "  guide: Managing-Mods.md\n",
        encoding="utf-8",
    )

    translations = tmp_path / "translations"
    app_en = translations / "en-US.json"
    app_en.parent.mkdir(parents=True)
    app_en.write_text(
        json.dumps(
            {
                "ui": {
                    "stage_btn": "Start staging {mod_name}",
                    "deploy_btn": "Run deployment",
                }
            }
        ),
        encoding="utf-8",
    )

    legacy_en = translations / "game_plugins" / "en-US.json"
    legacy_en.parent.mkdir(parents=True)
    legacy_en.write_text(json.dumps({"legacy": {"note": "Legacy note"}}), encoding="utf-8")

    src = tmp_path / "source"
    src.mkdir()
    (src / "view.py").write_text(
        'translate("ui.stage_btn", mod_name=mod_name)\ntranslate("ui.deploy_btn")\n',
        encoding="utf-8",
    )

    plugins = src / "configs" / "plugins"
    generic_dir = plugins / "generic"
    (generic_dir / "translations").mkdir(parents=True)
    generic_en = generic_dir / "translations" / "en-US.json"
    generic_en.write_text(json.dumps({"shared_desc": "Shared tool description"}), encoding="utf-8")
    (generic_dir / "tools.yaml").write_text(
        "tools:\n  - name: SharedTool\n    description: i18n:shared.shared_desc\n",
        encoding="utf-8",
    )

    workflow_dir = plugins / "_workflows" / "verify_flow"
    (workflow_dir / "translations").mkdir(parents=True)
    workflow_en = workflow_dir / "translations" / "en-US.json"
    workflow_en.write_text(json.dumps({"check_step": "Verify deployment"}), encoding="utf-8")
    (workflow_dir / "troubleshoot.yaml").write_text(
        "steps:\n  start:\n    title: i18n:local.check_step\n",
        encoding="utf-8",
    )

    game_dir = plugins / "example_game"
    (game_dir / "translations").mkdir(parents=True)
    game_en = game_dir / "translations" / "en-US.json"
    game_en.write_text(
        json.dumps(
            {
                "stage_tip": "Check staging for {mod_name}",
                "unchanged_ok": "OK",
                "missing_step": "Restart after deployment",
                "skipped_step": "Verify files",
            }
        ),
        encoding="utf-8",
    )
    (game_dir / "tools.yaml").write_text(
        "tools:\n  - name: ExampleTool\n    description: i18n:local.stage_tip\n",
        encoding="utf-8",
    )
    (game_dir / "troubleshoot.yaml").write_text(
        "steps:\n"
        "  one:\n"
        "    title: i18n:local.unchanged_ok\n"
        "    description: i18n:local.missing_step\n"
        "  two:\n"
        "    title: i18n:local.skipped_step\n"
        "    description: i18n:legacy.note\n",
        encoding="utf-8",
    )

    # Partial de-DE locale: ONLY plugin:example_game has a translation file.
    game_de = game_en.with_name("de-DE.json")
    game_de.write_text(
        json.dumps(
            {
                "stage_tip": "Staging für {mod_name} prüfen",
                "unchanged_ok": "OK",
                "skipped_step": "Dateien überprüfen",
            }
        ),
        encoding="utf-8",
    )
    # Previous reviewed English for 'stage_tip' differed so previous vs current English is shown.
    freshness.save_review_metadata(
        freshness.metadata_path(game_en, "de-DE"),
        locale="de-DE",
        owner="plugin:example_game",
        records={
            "stage_tip": freshness.ReviewRecord.from_messages(
                "Inspect staging for {mod_name}",
                "Staging für {mod_name} prüfen",
            ),
            "unchanged_ok": freshness.ReviewRecord.from_messages("Okay", "OK"),
        },
    )

    monkeypatch.setattr(catalogs, "DEFAULT_CATALOG", app_en)
    monkeypatch.setattr(catalogs, "DEFAULT_PLUGIN_CATALOG", legacy_en)

    return {
        "src": src,
        "docs": docs,
        "app_en": app_en,
        "legacy_en": legacy_en,
        "generic_en": generic_en,
        "workflow_en": workflow_en,
        "game_en": game_en,
        "game_de": game_de,
    }


def test_pending_filters_and_context_reporting(
    review_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = review_workspace["src"]
    docs = review_workspace["docs"]

    # 1. Plugin-scoped pending JSON includes previous/current English, translation, usage, and terms.
    assert (
        cli.main(
            [
                "pending",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--plugin",
                "example_game",
                "--json",
            ]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert data["missing"] == 1
    assert data["outdated"] == 3
    by_key = {item["key"]: item for item in data["items"]}
    stage_item = by_key["stage_tip"]
    assert stage_item["reviewed_english"] == "Inspect staging for {mod_name}"
    assert stage_item["english"] == "Check staging for {mod_name}"
    assert stage_item["translation"] == "Staging für {mod_name} prüfen"
    assert any(u["file"].endswith("tools.yaml") for u in stage_item["usage"])
    assert [t["id"] for t in stage_item["terms"]] == ["staging"]

    # 2. State filters: --missing and --outdated.
    assert (
        cli.main(
            [
                "pending",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--plugin",
                "example_game",
                "--missing",
                "--json",
            ]
        )
        == 0
    )
    missing_only = json.loads(capsys.readouterr().out)
    assert [item["key"] for item in missing_only["items"]] == ["missing_step"]

    assert (
        cli.main(
            [
                "pending",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--plugin",
                "example_game",
                "--outdated",
            ]
        )
        == 0
    )
    text_out = capsys.readouterr().out
    assert "Previous English: Inspect staging for {mod_name}" in text_out
    assert "Current English:  Check staging for {mod_name}" in text_out
    assert "Translation:      Staging für {mod_name} prüfen" in text_out
    assert "Terminology:      Staging" in text_out
    assert "missing_step" not in text_out

    # 3. Component filters (app, generic, workflow, help).
    for component, expected_owners in (
        ("application", {"app"}),
        ("generic", {"generic"}),
        ("workflow", {"workflow:verify_flow"}),
        ("help", {"help"}),
    ):
        assert (
            cli.main(
                [
                    "pending",
                    "de-DE",
                    "--path",
                    str(src),
                    "--docs",
                    str(docs),
                    "--component",
                    component,
                    "--json",
                ]
            )
            == 0
        )
        comp_data = json.loads(capsys.readouterr().out)
        assert {item["owner"] for item in comp_data["items"]} == expected_owners


def test_validate_locale_matches_ci_checks_and_preserves_partial_locales(
    review_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = review_workspace["src"]
    game_de = review_workspace["game_de"]

    # Partial locale with missing and outdated entries passes validation.
    assert cli.main(["validate", "de-DE", "--path", str(src), "--plugin", "example_game"]) == 0
    out = capsys.readouterr().out
    assert "Locale 'de-DE' is valid" in out
    assert "3 outdated, 1 missing" in out

    # Help component validation cleanly reports 0 Help translations.
    assert cli.main(["validate", "de-DE", "--path", str(src), "--component", "help"]) == 0
    assert "0 Help translations" in capsys.readouterr().out

    # Broken placeholder contract fails locale validation just like CI.
    bad_data = json.loads(game_de.read_text(encoding="utf-8"))
    bad_data["stage_tip"] = "Staging ohne Platzhalter"
    game_de.write_text(json.dumps(bad_data), encoding="utf-8")
    assert cli.main(["validate", "de-DE", "--path", str(src), "--plugin", "example_game"]) == 1
    assert "PLACEHOLDERS" in capsys.readouterr().err


def test_interactive_cli_review_edit_accept_skip_and_quit(
    review_workspace: dict[str, Path],
) -> None:
    src = review_workspace["src"]
    docs = review_workspace["docs"]
    game_de = review_workspace["game_de"]

    # Order of pending keys in plugin:example_game (sorted):
    # 1. missing_step (missing) -> try accept (rejected), edit with valid translation
    # 2. skipped_step (outdated) -> skip
    # 3. stage_tip (outdated) -> edit (first invalid placeholder -> re-prompt -> valid edit)
    # 4. unchanged_ok (outdated) -> accept unchanged (no file change needed)
    # Wait: let's also test quit on a second pass or quit after 3 items!
    answers = iter(
        [
            "a",  # cannot accept missing_step
            "e",
            "Nach Deployment neu starten",
            "s",  # skip skipped_step
            "e",
            "Ungültig ohne Platzhalter",  # rejected by contract check
            "e",
            "Staging für {mod_name} jetzt prüfen",
            "a",  # accept unchanged_ok without editing catalog
        ]
    )
    transcript: list[str] = []
    args = argparse.Namespace(
        file=None,
        locale="de-DE",
        path=str(src),
        docs=str(docs),
        component=None,
        owner=None,
        plugin="example_game",
        workflow=None,
        missing=False,
        outdated=False,
        prepare_review_list=None,
        apply_confirmations=None,
        reconcile_evidence=None,
        actor_role=None,
    )
    assert (
        review_commands.cmd_review(
            args, input_fn=lambda _prompt: next(answers), output_fn=transcript.append
        )
        == 0
    )

    joined = "\n".join(transcript)
    assert "No existing translation to accept" in joined
    assert "placeholder mismatch" in joined
    assert "Previous English: Inspect staging for {mod_name}" in joined
    assert "Term [Staging]:" in joined
    assert "2 edited, 1 accepted, 1 skipped, 0 remaining" in joined

    # Verify catalog and freshness state:
    # - missing_step, stage_tip, unchanged_ok are now CURRENT
    # - skipped_step remains OUTDATED
    # - partial locale preserved (app/generic/workflow de-DE.json still absent)
    report = coverage.evaluate_locale_freshness(src, "de-DE", plugin="example_game")
    game_report = report.owner_report("plugin:example_game")
    assert game_report is not None
    assert game_report.current == 3
    assert game_report.outdated == 1
    assert game_report.missing == 0
    assert game_report.keys_by_state(freshness.FreshnessState.OUTDATED) == ["skipped_step"]
    assert json.loads(game_de.read_text(encoding="utf-8"))["unchanged_ok"] == "OK"
    assert not review_workspace["app_en"].with_name("de-DE.json").exists()

    # Quitting immediately leaves remaining pending items untouched.
    quit_transcript: list[str] = []
    assert (
        review_commands.cmd_review(
            args, input_fn=lambda _prompt: "q", output_fn=quit_transcript.append
        )
        == 0
    )
    assert "0 edited, 0 accepted, 0 skipped, 1 remaining" in "\n".join(quit_transcript)
    still_pending = review_commands.collect_pending_items(
        src, "de-DE", docs_dir=docs, plugin="example_game"
    )
    assert [item.key for item in still_pending] == ["skipped_step"]


def test_github_paths_ordinary_edit_and_authorized_confirmation_end_to_end(
    review_workspace: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = review_workspace["src"]
    docs = review_workspace["docs"]
    game_en = review_workspace["game_en"]
    game_de = review_workspace["game_de"]

    # --- Path A: Ordinary GitHub PR edit ---
    base_en = dict(catalogs.flatten_catalog(catalogs.load_catalog(game_en)))
    base_de = dict(catalogs.flatten_catalog(catalogs.load_catalog(game_de)))

    # Contributor edits ONLY 'missing_step' in GitHub web editor; leaves unchanged keys alone.
    submitted_de = {**base_de, "missing_step": "Nach Deployment neu starten"}
    game_de.write_text(json.dumps(submitted_de, indent=2), encoding="utf-8")

    pr_approvals = freshness.approvals_from_translation_diff(
        "plugin:example_game",
        base_english=base_en,
        base_locale=base_de,
        submitted_locale=submitted_de,
    )
    assert [a.key for a in pr_approvals] == ["missing_step"]
    evidence_file = tmp_path / "pr_evidence.json"
    freshness.save_review_evidence(evidence_file, locale="de-DE", approvals=pr_approvals)

    assert (
        cli.main(
            ["review", "de-DE", "--path", str(src), "--reconcile-evidence", str(evidence_file)]
        )
        == 0
    )
    report_after_pr = coverage.evaluate_locale_freshness(src, "de-DE", plugin="example_game")
    game_after_pr = report_after_pr.owner_report("plugin:example_game")
    assert game_after_pr is not None
    # 'missing_step' is now current; unchanged keys were NOT inferred as approved.
    assert game_after_pr.keys_by_state(freshness.FreshnessState.CURRENT) == ["missing_step"]
    assert set(game_after_pr.keys_by_state(freshness.FreshnessState.OUTDATED)) == {
        "stage_tip",
        "unchanged_ok",
        "skipped_step",
    }

    # --- Path B: Authorized per-entry acceptance without a file edit ---
    checklist_file = tmp_path / "review-preview.md"
    assert (
        cli.main(
            [
                "review",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--plugin",
                "example_game",
                "--prepare-review-list",
                str(checklist_file),
            ]
        )
        == 0
    )
    preview_md = checklist_file.read_text(encoding="utf-8")
    assert "<!-- dmm-i18n-review: locale=de-DE -->" in preview_md
    assert "plugin:example_game::unchanged_ok" in preview_md
    assert "plugin:example_game::stage_tip" in preview_md
    assert "plugin:example_game::skipped_step" in preview_md

    # Check 'unchanged_ok' and 'stage_tip'; leave 'skipped_step' unchecked.
    checked_lines = []
    for line in preview_md.splitlines():
        if "plugin:example_game::unchanged_ok" in line or "plugin:example_game::stage_tip" in line:
            line = line.replace("- [ ] ", "- [x] ", 1)
        checked_lines.append(line)
    confirmed_file = tmp_path / "confirmed.md"
    confirmed_file.write_text("\n".join(checked_lines) + "\n", encoding="utf-8")

    # 1. Unauthorized actor is rejected with zero metadata changes.
    meta_before = freshness.metadata_path(game_en, "de-DE").read_bytes()
    assert (
        cli.main(
            [
                "review",
                "de-DE",
                "--path",
                str(src),
                "--apply-confirmations",
                str(confirmed_file),
                "--actor-role",
                "read",
            ]
        )
        == 1
    )
    assert "unauthorized" in capsys.readouterr().err
    assert freshness.metadata_path(game_en, "de-DE").read_bytes() == meta_before

    # 2. Supersede 'stage_tip' English before confirmation is applied -> rejected as stale!
    en_updated = json.loads(game_en.read_text(encoding="utf-8"))
    en_updated["stage_tip"] = "Verify staging layout for {mod_name}"
    game_en.write_text(json.dumps(en_updated), encoding="utf-8")

    locale_bytes_before = game_de.read_bytes()
    assert (
        cli.main(
            [
                "review",
                "de-DE",
                "--path",
                str(src),
                "--apply-confirmations",
                str(confirmed_file),
                "--actor-role",
                "write",
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "1 accepted, 1 rejected" in captured.out
    assert "superseded_english" in captured.err
    # Locale JSON file was NOT edited by confirmation!
    assert game_de.read_bytes() == locale_bytes_before

    # 'unchanged_ok' is now CURRENT; superseded 'stage_tip' and unchecked 'skipped_step' stay OUTDATED.
    final_report = coverage.evaluate_locale_freshness(src, "de-DE", plugin="example_game")
    final_game = final_report.owner_report("plugin:example_game")
    assert final_game is not None
    assert set(final_game.keys_by_state(freshness.FreshnessState.CURRENT)) == {
        "missing_step",
        "unchanged_ok",
    }
    assert set(final_game.keys_by_state(freshness.FreshnessState.OUTDATED)) == {
        "stage_tip",
        "skipped_step",
    }

    # 3. Supersede 'skipped_step' translation before confirmation -> rejected as superseded_translation!
    de_updated = json.loads(game_de.read_text(encoding="utf-8"))
    de_updated["skipped_step"] = "Dateien verifizieren"
    game_de.write_text(json.dumps(de_updated), encoding="utf-8")
    stale_tr_lines = [
        line.replace("- [ ] ", "- [x] ", 1) if "plugin:example_game::skipped_step" in line else line
        for line in preview_md.splitlines()
    ]
    stale_tr_file = tmp_path / "stale_tr_confirmed.md"
    stale_tr_file.write_text("\n".join(stale_tr_lines) + "\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "review",
                "de-DE",
                "--path",
                str(src),
                "--apply-confirmations",
                str(stale_tr_file),
                "--actor-role",
                "maintain",
            ]
        )
        == 1
    )
    assert "superseded_translation" in capsys.readouterr().err
    after_stale = coverage.evaluate_locale_freshness(
        src, "de-DE", plugin="example_game"
    ).owner_report("plugin:example_game")
    assert after_stale is not None
    assert "skipped_step" in after_stale.keys_by_state(freshness.FreshnessState.OUTDATED)


def test_github_review_workflow_contract() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/i18n-review.yml").read_text(encoding="utf-8")
    )
    assert workflow["permissions"] == {"contents": "read"}
    events = workflow.get("on", workflow.get(True))
    assert "workflow_dispatch" in events
    job = workflow["jobs"]["review"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "write"}
    assert job["if"] == "github.ref == 'refs/heads/main'"
    steps = job["steps"]
    assert steps[-1]["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert steps[-1]["env"]["BOT"] == "github-actions[bot]"
    assert all("gh pr merge" not in step.get("run", "") for step in steps)
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    for step in steps:
        if "run" in step:
            assert "${{" not in step["run"]


def test_pending_and_review_expose_locale_terms_fallback_and_stale_guidance(
    review_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.i18n_tools import terminology

    src = review_workspace["src"]
    docs = review_workspace["docs"]
    registry = terminology.load_registry(docs)

    # Create a partial companion for de-DE:
    # - staging: current digest with locale preferred term + usage note
    # - deployment: omitted (English fallback)
    comp_dir = docs / "terminology"
    comp_dir.mkdir(parents=True)
    comp_file = comp_dir / "de-DE.yaml"
    comp_file.write_text(
        yaml.safe_dump(
            {
                "staging": {
                    "term": "Bereitstellung",
                    "guidance": "Für vorbereitete Dateien im DMM-Speicher verwenden.",
                    "source_digest": terminology.concept_source_digest(registry["staging"]),
                }
            }
        ),
        encoding="utf-8",
    )

    assert (
        cli.main(
            [
                "pending",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--plugin",
                "example_game",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    items_by_key = {item["key"]: item for item in payload["items"]}
    stage_term = items_by_key["stage_tip"]["terms"][0]
    assert stage_term["id"] == "staging"
    assert stage_term["english_term"] == "Staging"
    assert stage_term["preferred_term"] == "Bereitstellung"
    assert stage_term["guidance"] == "Für vorbereitete Dateien im DMM-Speicher verwenden."
    assert stage_term["status"] == "current"
    assert stage_term["stale"] is False
    assert stage_term["fallback"] is False

    deploy_term = items_by_key["missing_step"]["terms"][0]
    assert deploy_term["id"] == "deployment"
    assert deploy_term["preferred_term"] == "Deployment"
    assert deploy_term["status"] == "fallback"
    assert deploy_term["fallback"] is True
    assert deploy_term["stale"] is False

    # Text pending output shows locale preferred term and English fallback clearly.
    assert (
        cli.main(
            [
                "pending",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--plugin",
                "example_game",
            ]
        )
        == 0
    )
    text_out = capsys.readouterr().out
    assert (
        "Staging -> Bereitstellung (Für vorbereitete Dateien im DMM-Speicher verwenden.)"
        in text_out
    )
    assert "Deployment [English fallback]" in text_out

    # Now make staging stale (simulate English concept edit) and verify stale-guidance marker
    # in pending, review preview, and interactive review while keeping sentence translation independent.
    en_reg = yaml.safe_load((docs / "terminology.yaml").read_text(encoding="utf-8"))
    en_reg["staging"]["guidance"] = "Updated English staging guidance."
    (docs / "terminology.yaml").write_text(yaml.safe_dump(en_reg), encoding="utf-8")

    assert (
        cli.main(
            [
                "pending",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--plugin",
                "example_game",
            ]
        )
        == 0
    )
    stale_pending = capsys.readouterr().out
    assert "Staging -> Bereitstellung [stale guidance]" in stale_pending

    assert (
        cli.main(
            [
                "review",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--plugin",
                "example_game",
                "--prepare-review-list",
                "-",
            ]
        )
        == 0
    )
    preview_md = capsys.readouterr().out
    assert "**Staging** -> **Bereitstellung** [stale guidance]" in preview_md

    # Interactive review shows stale guidance and stores the translator's verbatim sentence
    # without assembling or mutating it from glossary entries.
    # Keys in outdated order: skipped_step, stage_tip, unchanged_ok.
    answers = iter(["s", "e", "Eigener Satz für {mod_name}", "q"])
    output_lines: list[str] = []
    args = argparse.Namespace(
        locale="de-DE",
        path=str(src),
        docs=str(docs),
        file=None,
        component=None,
        owner=None,
        plugin="example_game",
        workflow=None,
        missing=False,
        outdated=True,
        prepare_review_list=None,
        apply_confirmations=None,
        reconcile_evidence=None,
        actor_role=None,
    )
    assert (
        review_commands.cmd_review(
            args, input_fn=lambda _: next(answers), output_fn=output_lines.append
        )
        == 0
    )
    joined = "\n".join(output_lines)
    assert "Term [Staging -> Bereitstellung] [stale guidance]:" in joined
    saved = json.loads(review_workspace["game_de"].read_text(encoding="utf-8"))
    assert saved["stage_tip"] == "Eigener Satz für {mod_name}"

    # Validate locale catches stale localized glossary and passes once regenerated.
    assert cli.main(["validate", "de-DE", "--path", str(src), "--docs", str(docs)]) == 1
    assert "stale" in capsys.readouterr().err.lower()
    assert terminology.main(["--write"], root=docs.parent) == 0
    assert cli.main(["validate", "de-DE", "--path", str(src), "--docs", str(docs)]) == 0


def test_validate_locale_without_component_checks_localized_help(
    review_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = review_workspace["src"]
    docs = review_workspace["docs"]
    wiki = docs / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    (wiki / "Home.md").write_text("# Home\n", encoding="utf-8")
    de_wiki = wiki / "locales" / "de-DE"
    de_wiki.mkdir(parents=True, exist_ok=True)
    (de_wiki / "Home.md").write_text("# Startseite\n\n[Broken](Missing.md)\n", encoding="utf-8")

    assert cli.main(["validate", "de-DE", "--path", str(src), "--docs", str(docs)]) == 1
    err = capsys.readouterr().err
    assert "help/de-DE" in err
    assert "Missing.md" in err


def test_pending_review_and_validate_reject_source_locale(
    review_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = review_workspace["src"]
    docs = review_workspace["docs"]
    for subcmd in ("pending", "review", "validate"):
        for variant in ("en-US", "en-us"):
            assert cli.main([subcmd, variant, "--path", str(src), "--docs", str(docs)]) == 1
            assert "source locale" in capsys.readouterr().err.lower()


def test_apply_confirmations_rejects_missing_review_header(
    review_workspace: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = review_workspace["src"]
    docs = review_workspace["docs"]
    confirm_file = tmp_path / "no-header.md"
    confirm_file.write_text("- [x] `plugin:example_game::unchanged_ok`\n", encoding="utf-8")

    assert (
        cli.main(
            [
                "review",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--apply-confirmations",
                str(confirm_file),
                "--actor-role",
                "maintain",
            ]
        )
        == 1
    )
    assert "missing the required" in capsys.readouterr().err


def test_prompt_new_translation_handles_eof_error(review_workspace: dict[str, Path]) -> None:
    src = review_workspace["src"]
    docs = review_workspace["docs"]
    items = review_commands.collect_pending_items(
        src, "de-DE", docs_dir=docs, plugin="example_game"
    )
    item = items[0]
    messages: list[str] = []

    def raise_eof(_prompt: str) -> str:
        raise EOFError

    assert (
        review._prompt_new_translation(item, input_fn=raise_eof, output_fn=messages.append) is None
    )
    assert any("cancelled" in msg.lower() for msg in messages)


def test_interactive_review_preserves_corrupt_metadata_on_value_error(
    review_workspace: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    src = review_workspace["src"]
    docs = review_workspace["docs"]
    game_en = review_workspace["game_en"]
    meta_file = freshness.metadata_path(game_en, "de-DE")
    original_meta = meta_file.read_text(encoding="utf-8")
    real_loader = freshness.load_review_metadata
    call_count = 0

    def fail_on_approval_load(path: Path, **kwargs):
        nonlocal call_count
        if path == meta_file:
            call_count += 1
            if call_count > 1:
                raise ValueError("corrupt metadata mid-session")
        return real_loader(path, **kwargs)

    monkeypatch.setattr(freshness, "load_review_metadata", fail_on_approval_load)
    answers = iter(["e", "Neue Übersetzung", "q"])
    transcript: list[str] = []
    args = argparse.Namespace(
        file=None,
        locale="de-DE",
        path=str(src),
        docs=str(docs),
        component=None,
        owner=None,
        plugin="example_game",
        workflow=None,
        missing=False,
        outdated=False,
        prepare_review_list=None,
        apply_confirmations=None,
        reconcile_evidence=None,
        actor_role=None,
    )
    assert (
        review_commands.cmd_review(
            args, input_fn=lambda _p: next(answers), output_fn=transcript.append
        )
        == 0
    )
    assert "Failed to load review metadata" in "\n".join(transcript)
    assert meta_file.read_text(encoding="utf-8") == original_meta


def test_help_review_snapshot_survives_english_changes(tmp_path):
    wiki = tmp_path / "wiki"
    folder = wiki / "locales/de-DE"
    folder.mkdir(parents=True)
    source = wiki / "Home.md"
    source.write_text("# Old\n")
    (folder / "Home.md").write_text("# Start\n")
    args = argparse.Namespace(
        locale="de-DE", file=None, path=None, docs=str(tmp_path), component="help"
    )
    choices = iter(["a", "q"])
    assert review_commands.cmd_review(args, input_fn=lambda _: next(choices)) == 0
    assert not review_commands.collect_pending_items(
        tmp_path, "de-DE", docs_dir=tmp_path, component="help"
    )
    source.write_text("# New\n")
    (page,) = review_commands.collect_pending_items(
        tmp_path, "de-DE", docs_dir=tmp_path, component="help"
    )
    assert page.reviewed_english == "# Old\n"
    assert page.english == "# New\n"
    assert page.translation == "# Start\n"


def test_plural_count_and_placeholder_access_contracts():
    en = {"one": "One", "other": "{count} items"}
    assert (
        message_contracts.translation_contract_error(
            en, {"one": "{count} item", "other": "{count} items"}
        )
        is None
    )
    assert message_contracts.translation_contract_error(en, {"other": "items"})
    assert message_contracts.translation_contract_error("{user}", "{user.name}")
    assert message_contracts.markup_error("A & B")
    assert message_contracts.markup_error("a < b")
