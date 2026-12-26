"""Tests for CI catalog synchronization: moves, pruning, checkpoints, rollback, and workflow."""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest
import yaml

from scripts.i18n_tools import catalog as catalogs
from scripts.i18n_tools import cli, coverage, freshness, history, sync, sync_commands

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def sync_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Build a multi-owner workspace with English and partial German catalogs."""
    translations = tmp_path / "translations"
    app_en = translations / "en-US.json"
    app_en.parent.mkdir(parents=True)
    app_en.write_text(
        json.dumps(
            {
                "deployment": {"repair": "Repair deployment", "remove_me": "Old label"},
                "chain": {"start": "Chained message"},
                "common": {"stay": "Stay here", "absent_tr": "Not yet translated"},
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    app_de = app_en.with_name("de-DE.json")
    app_de.write_text(
        json.dumps(
            {
                "deployment": {"repair": "Deployment reparieren", "remove_me": "Altes Label"},
                "chain": {"start": "Verkettete Nachricht"},
                "common": {"stay": "Hier bleiben"},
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
            "deployment.repair": freshness.ReviewRecord.from_messages(
                "Repair deployment", "Deployment reparieren"
            ),
            # Deliberately stale review record for chain.start (reviewed English differs):
            "chain.start": freshness.ReviewRecord.from_messages(
                "Older chained wording", "Verkettete Nachricht"
            ),
            "deployment.remove_me": freshness.ReviewRecord.from_messages(
                "Old label", "Altes Label"
            ),
            "common.stay": freshness.ReviewRecord.from_messages("Stay here", "Hier bleiben"),
        },
    )

    legacy_en = translations / "game_plugins" / "en-US.json"
    legacy_en.parent.mkdir(parents=True)
    legacy_en.write_text(json.dumps({"legacy": {"hint": "Legacy hint"}}), encoding="utf-8")

    src = tmp_path / "source"
    src.mkdir()
    (src / "view.py").write_text(
        'translate("deployment.repair")\ntranslate("common.stay")\n',
        encoding="utf-8",
    )

    game_dir = src / "configs" / "plugins" / "test_game"
    (game_dir / "translations").mkdir(parents=True)
    game_en = game_dir / "translations" / "en-US.json"
    game_en.write_text(json.dumps({"existing": "Existing game text"}), encoding="utf-8")
    (game_dir / "tools.yaml").write_text(
        "tools:\n  - name: Tool\n    description: i18n:local.existing\n",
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


def test_rename_helper_cross_owner_chained_moves_pruning_and_idempotency(
    sync_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = sync_workspace["src"]
    app_en = sync_workspace["app_en"]
    app_de = sync_workspace["app_de"]
    game_en = sync_workspace["game_en"]
    game_de = game_en.with_name("de-DE.json")

    app_de_before = app_de.read_bytes()

    # 1. CLI rename helper moves English key within app and across owners WITHOUT touching locales.
    assert (
        cli.main(["rename", "deployment.repair", "deployment.actions.repair", "--path", str(src)])
        == 0
    )
    assert cli.main(["rename", "chain.start", "chain.mid", "--path", str(src)]) == 0
    assert (
        cli.main(["rename", "chain.mid", "plugin:test_game::final_step", "--path", str(src)]) == 0
    )
    assert app_de.read_bytes() == app_de_before
    assert not game_de.exists()

    # Delete 'deployment.remove_me' and add a brand-new key 'common.brand_new' in English.
    app_en_data = catalogs.load_catalog(app_en)
    catalogs.delete_nested(app_en_data, "deployment.remove_me")
    catalogs.set_nested(app_en_data, "common.brand_new", "Brand new English text")
    catalogs.save_catalog_atomic(app_en, app_en_data)

    # 2. Run sync: moves transfer translations + review records (preserving stale state!),
    # deletions are pruned, empty 'chain' container removed, new key stays absent.
    summary_file = src.parent / "sync-summary.md"
    assert (
        cli.main(
            [
                "sync",
                "--path",
                str(src),
                "--revision",
                "rev-001",
                "--summary-file",
                str(summary_file),
            ]
        )
        == 0
    )
    summary_text = summary_file.read_text(encoding="utf-8")
    assert "Applied moves: `3`" in summary_text
    from check_submission_template import pr_errors

    assert pr_errors(summary_text) == []

    # Verify app de-DE catalog.
    app_de_after = catalogs.load_catalog(app_de)
    assert catalogs.get_nested(app_de_after, "deployment.actions.repair") == "Deployment reparieren"
    assert catalogs.get_nested(app_de_after, "deployment.repair") is None
    assert catalogs.get_nested(app_de_after, "deployment.remove_me") is None
    assert "chain" not in app_de_after  # empty container removed
    assert catalogs.get_nested(app_de_after, "common.brand_new") is None  # new key left absent
    assert catalogs.get_nested(app_de_after, "common.absent_tr") is None  # missing stays missing

    # Verify cross-owner chained move landed in plugin:test_game with stale review record preserved.
    game_de_after = catalogs.load_catalog(game_de)
    assert catalogs.get_nested(game_de_after, "final_step") == "Verkettete Nachricht"
    report = coverage.evaluate_locale_freshness(src, "de-DE")
    app_report = report.owner_report("app")
    game_report = report.owner_report("plugin:test_game")
    assert app_report is not None and game_report is not None
    assert set(app_report.keys_by_state(freshness.FreshnessState.CURRENT)) == {
        "deployment.actions.repair",
        "common.stay",
    }
    assert set(app_report.keys_by_state(freshness.FreshnessState.MISSING)) == {
        "common.absent_tr",
        "common.brand_new",
    }
    assert app_report.obsolete == 0
    assert game_report.keys_by_state(freshness.FreshnessState.OUTDATED) == ["final_step"]
    final_entry = next(e for e in game_report.entries if e.key == "final_step")
    assert final_entry.reviewed_english == "Older chained wording"

    # 3. Second run produces NO diff and no file writes.
    capsys.readouterr()
    assert cli.main(["sync", "--path", str(src), "--revision", "rev-001"]) == 0
    assert "already synchronized (no changes)" in capsys.readouterr().out


def test_never_infers_moves_from_equal_wording_and_supports_web_shorthand(
    sync_workspace: dict[str, Path],
) -> None:
    src = sync_workspace["src"]
    app_en = sync_workspace["app_en"]
    app_de = sync_workspace["app_de"]

    # Remove 'common.stay' and add 'common.renamed_without_declaration' with IDENTICAL wording.
    base_en = {"app": dict(catalogs.flatten_catalog(catalogs.load_catalog(app_en)))}
    en_data = catalogs.load_catalog(app_en)
    catalogs.delete_nested(en_data, "common.stay")
    catalogs.set_nested(en_data, "common.renamed_without_declaration", "Stay here")
    catalogs.save_catalog_atomic(app_en, en_data)
    head_en = {"app": dict(catalogs.flatten_catalog(en_data))}

    # Ambiguity detector flags it, but sync NEVER infers a move.
    ambiguous = sync.detect_ambiguous_renames(base_en, head_en, declared_moves=())
    assert ambiguous == [(("app", "common.stay"), ("app", "common.renamed_without_declaration"))]

    assert cli.main(["sync", "--path", str(src)]) == 0
    de_after = catalogs.load_catalog(app_de)
    assert catalogs.get_nested(de_after, "common.stay") is None
    assert catalogs.get_nested(de_after, "common.renamed_without_declaration") is None

    # Web-editor shorthand declaration ({"from": ..., "to": ...} without explicit id) works.
    en_data = catalogs.load_catalog(app_en)
    catalogs.delete_nested(en_data, "deployment.repair")
    catalogs.set_nested(en_data, "deployment.fix", "Repair deployment")
    catalogs.save_catalog_atomic(app_en, en_data)
    mig_file = sync.migrations_path(app_en)
    mig_file.parent.mkdir(parents=True, exist_ok=True)
    mig_file.write_text(
        json.dumps(
            {
                "version": 1,
                "moves": [{"from": "app::deployment.repair", "to": "app::deployment.fix"}],
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(["sync", "--path", str(src)]) == 0
    assert (
        catalogs.get_nested(catalogs.load_catalog(app_de), "deployment.fix")
        == "Deployment reparieren"
    )


def test_stops_on_collision_cycle_malformed_input_and_undeclared_owner_removal(
    sync_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = sync_workspace["src"]
    app_en = sync_workspace["app_en"]
    game_en = sync_workspace["game_en"]
    game_de = game_en.with_name("de-DE.json")
    mig_file = sync.migrations_path(app_en)

    # 1. Concurrent edit collision: destination already has a translation in de-DE -> STOP!
    game_de.write_text(json.dumps({"existing": "Übersetzer-Arbeit"}), encoding="utf-8")
    mig_file.parent.mkdir(parents=True, exist_ok=True)
    mig_file.write_text(
        json.dumps(
            {
                "version": 1,
                "moves": [{"from": "app::deployment.repair", "to": "plugin:test_game::existing"}],
            }
        ),
        encoding="utf-8",
    )
    before_game_de = game_de.read_bytes()
    assert cli.main(["sync", "--path", str(src)]) == 1
    assert "Collision" in capsys.readouterr().err
    assert game_de.read_bytes() == before_game_de

    # 2. Cycle in move declarations -> STOP!
    mig_file.write_text(
        json.dumps(
            {
                "version": 1,
                "moves": [
                    {"from": "app::deployment.repair", "to": "app::common.stay"},
                    {"from": "app::common.stay", "to": "app::deployment.repair"},
                ],
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(["sync", "--path", str(src)]) == 1
    assert "Cycle detected" in capsys.readouterr().err

    # 3. Malformed locale JSON -> STOP before writing!
    mig_file.unlink()
    game_de.write_text("{broken json", encoding="utf-8")
    assert cli.main(["sync", "--path", str(src)]) == 1
    assert "Malformed locale catalog" in capsys.readouterr().err

    # Fix game_de and establish initial checkpoint with known owners.
    game_de.write_text(json.dumps({"existing": "Übersetzer-Arbeit"}), encoding="utf-8")
    assert cli.main(["sync", "--path", str(src), "--revision", "rev-clean"]) == 0

    # 4. Undeclared owner removal -> STOP!
    game_en.unlink()
    game_de.unlink()
    game_en.parent.rmdir()
    assert cli.main(["sync", "--path", str(src), "--revision", "rev-removed"]) == 1
    assert "Undeclared owner removal" in capsys.readouterr().err

    # Explicitly declaring owner retirement allows sync to proceed.
    sync.save_migrations(mig_file, sync.MigrationManifest(retired_owners=("plugin:test_game",)))
    assert cli.main(["sync", "--path", str(src), "--revision", "rev-retired"]) == 0


def test_failed_write_rolls_back_all_files_and_preserves_checkpoint(
    sync_workspace: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    src = sync_workspace["src"]
    app_en = sync_workspace["app_en"]
    app_de = sync_workspace["app_de"]

    # First establish a clean checkpoint.
    assert cli.main(["sync", "--path", str(src), "--revision", "rev-good"]) == 0
    chk_file = sync.checkpoint_path(app_en)
    chk_before = chk_file.read_bytes()

    # Delete a key in English so next sync must modify app_de, metadata, and checkpoint.
    en_data = catalogs.load_catalog(app_en)
    catalogs.delete_nested(en_data, "deployment.remove_me")
    catalogs.save_catalog_atomic(app_en, en_data)

    app_de_before = app_de.read_bytes()
    meta_before = freshness.metadata_path(app_en, "de-DE").read_bytes()

    real_write = sync._write_bytes_atomic
    writes_seen = 0

    def fail_on_second_write(path: Path, payload: bytes) -> None:
        nonlocal writes_seen
        writes_seen += 1
        if writes_seen == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_write(path, payload)

    monkeypatch.setattr(sync, "_write_bytes_atomic", fail_on_second_write)
    assert cli.main(["sync", "--path", str(src), "--revision", "rev-failed"]) == 1

    # Every file AND checkpoint were rolled back to their exact pre-operation state.
    assert app_de.read_bytes() == app_de_before
    assert freshness.metadata_path(app_en, "de-DE").read_bytes() == meta_before
    assert chk_file.read_bytes() == chk_before


def test_stale_checkpoint_revision_stops_synchronization(sync_workspace: dict[str, Path]) -> None:
    src = sync_workspace["src"]
    app_en = sync_workspace["app_en"]
    assert cli.main(["sync", "--path", str(src), "--revision", "deadbeef"]) == 0

    owner_masters = {catalogs.catalog_owner(p): p for p in catalogs.read_catalog_paths(None, src)}
    with pytest.raises(sync.SyncError, match="Stale or unreachable synchronization checkpoint"):
        sync.synchronize_locales(
            owner_masters=owner_masters,
            default_catalog=app_en,
            locales=["de-DE"],
            load_catalog_fn=catalogs.load_catalog,
            flatten_catalog_fn=catalogs.flatten_catalog,
            target_revision="new-head",
            verify_revision_fn=lambda rev: rev != "deadbeef",
        )


def test_github_sync_workflow_security_and_rolling_pr_contract() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/i18n-sync.yml").read_text(encoding="utf-8")
    )
    events = workflow.get("on", workflow.get(True))
    assert {"push", "schedule", "workflow_dispatch"} <= set(events)
    assert "pull_request" not in events
    assert "pull_request_target" not in events
    assert events["push"]["branches"] == ["main"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "i18n-sync-main",
        "cancel-in-progress": False,
    }
    sync_job = workflow["jobs"]["sync"]
    assert sync_job["permissions"] == {"contents": "write", "pull-requests": "write"}
    publish = sync_job["steps"][-1]
    assert publish["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert publish["env"]["BOT"] == "github-actions[bot]"
    assert (
        "gh pr merge" in publish["run"] and "--auto --squash --match-head-commit" in publish["run"]
    )
    assert "gh api user" not in publish["run"]
    checkout = next(
        step for step in sync_job["steps"] if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["ref"] == "main"
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False
    for step in sync_job["steps"]:
        if "run" in step:
            assert "${{" not in step["run"]


def test_end_to_end_partial_locale_web_only_review_and_sync_idempotency(
    sync_workspace: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exercise a synthetic partial locale + web-only review through sync, glossary gen, and dashboard."""
    from scripts.i18n_tools import terminology

    src = sync_workspace["src"]
    app_en = sync_workspace["app_en"]
    app_de = app_en.with_name("de-DE.json")
    docs = src.parent / "docs"
    wiki = docs / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "Home.md").write_text("# Home\n", encoding="utf-8")
    (wiki / "Managing-Mods.md").write_text("# Managing Mods\n", encoding="utf-8")
    (docs / "terminology.yaml").write_text(
        yaml.safe_dump(
            {
                "staging": {
                    "term": "Staging",
                    "definition": "Prepare mod files in managed storage.",
                    "example": "Stage a mod before enabling it.",
                    "related": [],
                    "avoid": [],
                    "implementation": ["ModService.stage_mod"],
                    "guidance": "Use stage for preparing files.",
                    "guide": "Managing-Mods.md",
                }
            }
        ),
        encoding="utf-8",
    )
    registry = terminology.load_registry(docs)
    (docs / "terminology").mkdir()
    (docs / "terminology" / "de-DE.yaml").write_text(
        yaml.safe_dump(
            {
                "staging": {
                    "term": "Bereitstellung",
                    "guidance": "Für vorbereitete Dateien verwenden.",
                    "source_digest": terminology.concept_source_digest(registry["staging"]),
                }
            }
        ),
        encoding="utf-8",
    )

    # 1. Remove an obsolete English key so sync will prune it, and confirm outdated "chain.start"
    #    without editing the locale catalog via the version-bound Markdown checklist.
    en_data = json.loads(app_en.read_text(encoding="utf-8"))
    del en_data["deployment"]["remove_me"]
    app_en.write_text(json.dumps(en_data, indent=2), encoding="utf-8")

    preview_file = tmp_path / "review-preview.md"
    assert (
        cli.main(
            [
                "review",
                "de-DE",
                "--path",
                str(src),
                "--docs",
                str(docs),
                "--prepare-review-list",
                str(preview_file),
            ]
        )
        == 0
    )
    preview_text = preview_file.read_text(encoding="utf-8")
    confirmed_lines = [
        line.replace("- [ ] ", "- [x] ", 1) if "app::chain.start" in line else line
        for line in preview_text.splitlines()
    ]
    confirmed_file = tmp_path / "review-confirmed.md"
    confirmed_file.write_text("\n".join(confirmed_lines) + "\n", encoding="utf-8")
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
                str(confirmed_file),
                "--actor-role",
                "maintain",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # 2. Run CI synchronization + deterministic glossary generation.
    assert cli.main(["sync", "--path", str(src), "--revision", "rev-e2e-1"]) == 0
    assert terminology.main(["--write"], root=src.parent) == 0
    capsys.readouterr()

    # 3. Verify app::chain.start is now current, obsolete key was pruned, and glossaries exist.
    report = coverage.evaluate_locale_freshness(src, "de-DE")
    app_report = report.owner_report("app")
    assert app_report is not None
    assert "chain.start" in app_report.keys_by_state(freshness.FreshnessState.CURRENT)
    assert "remove_me" not in json.loads(app_de.read_text(encoding="utf-8")).get("deployment", {})
    assert (wiki / "Glossary.md").is_file()
    assert (wiki / "locales" / "de-DE" / "Glossary.md").is_file()

    # 4. Validate locale and render dashboard; Help totals exclude generated Glossary.md.
    assert cli.main(["validate", "de-DE", "--path", str(src), "--docs", str(docs)]) == 0
    assert cli.main(["dashboard", "--path", str(src), "--revision", "rev-e2e-1"]) == 0
    dash_out = capsys.readouterr().out
    assert "| `de-DE` | Help | 0.0% (0/2) | 0.0% (0/2) | 0 | 0 | 2 | 0 |" in dash_out

    # 5. Second sync run yields zero changes (strictly idempotent).
    before_bytes = app_de.read_bytes()
    assert cli.main(["sync", "--path", str(src), "--revision", "rev-e2e-1"]) == 0
    assert "already synchronized" in capsys.readouterr().out
    assert app_de.read_bytes() == before_bytes


def test_sync_detects_prefix_and_subtree_collisions_before_writing(
    sync_workspace: dict[str, Path],
) -> None:
    app_en = sync_workspace["app_en"]
    app_de = sync_workspace["app_de"]
    mig_file = sync.migrations_path(app_en)

    # Ancestor collision: moving to ui.deploy.label when ui.deploy already exists.
    en_data = catalogs.load_catalog(app_en)
    catalogs.set_nested(en_data, "ui.deploy.label", "Deploy")
    catalogs.save_catalog_atomic(app_en, en_data)

    de_data = catalogs.load_catalog(app_de)
    catalogs.set_nested(de_data, "ui.deploy", "Bereitstellen")
    catalogs.save_catalog_atomic(app_de, de_data)

    mig_file.parent.mkdir(parents=True, exist_ok=True)
    sync.save_migrations(
        mig_file,
        sync.MigrationManifest(
            moves=(
                sync.MoveDeclaration.create("app", "deployment.repair", "app", "ui.deploy.label"),
            )
        ),
    )
    before_de = app_de.read_bytes()
    with pytest.raises(sync.SyncError, match="conflicts with existing translation"):
        sync.synchronize_locales(
            owner_masters={"app": app_en},
            default_catalog=app_en,
            locales=["de-DE"],
            load_catalog_fn=catalogs.load_catalog,
            flatten_catalog_fn=catalogs.flatten_catalog,
        )
    assert app_de.read_bytes() == before_de

    # Descendant collision: moving to ui.deploy when ui.deploy.label already exists.
    en_data2 = catalogs.load_catalog(app_en)
    catalogs.delete_nested(en_data2, "ui.deploy")
    catalogs.set_nested(en_data2, "ui.deploy", "Deploy")
    catalogs.save_catalog_atomic(app_en, en_data2)

    de_data2 = catalogs.load_catalog(app_de)
    catalogs.delete_nested(de_data2, "ui.deploy")
    catalogs.set_nested(de_data2, "ui.deploy.label", "Bereitstellen")
    catalogs.save_catalog_atomic(app_de, de_data2)

    sync.save_migrations(
        mig_file,
        sync.MigrationManifest(
            moves=(sync.MoveDeclaration.create("app", "deployment.repair", "app", "ui.deploy"),)
        ),
    )
    before_de2 = app_de.read_bytes()
    with pytest.raises(sync.SyncError, match="Collision in locale 'de-DE'"):
        sync.synchronize_locales(
            owner_masters={"app": app_en},
            default_catalog=app_en,
            locales=["de-DE"],
            load_catalog_fn=catalogs.load_catalog,
            flatten_catalog_fn=catalogs.flatten_catalog,
        )
    assert app_de.read_bytes() == before_de2
    assert sync._find_key_collision({"ui.deploy.label": "Bereitstellen"}, "ui.deploy") == (
        "ui.deploy.label"
    )
    assert sync._find_key_collision({"ui.deploy": "Bereitstellen"}, "ui.deploy.label") == (
        "ui.deploy"
    )


def test_sync_removes_obsolete_files_before_writing_checkpoint_and_sets_0644(
    sync_workspace: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    app_en = sync_workspace["app_en"]
    game_en = sync_workspace["game_en"]
    game_de = game_en.with_name("de-DE.json")
    chk_file = sync.checkpoint_path(app_en)

    # Create a locale file containing only an obsolete key so sync must remove it.
    game_de.write_text(json.dumps({"obsolete_only": "Alt"}), encoding="utf-8")

    events: list[tuple[str, Path]] = []
    real_write = sync._write_bytes_atomic
    real_unlink = Path.unlink

    def track_write(path: Path, payload: bytes) -> None:
        events.append(("write", path))
        real_write(path, payload)

    def track_unlink(self: Path, missing_ok: bool = False) -> None:
        events.append(("unlink", self))
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(sync, "_write_bytes_atomic", track_write)
    monkeypatch.setattr(Path, "unlink", track_unlink)

    result = sync.synchronize_locales(
        owner_masters={"app": app_en, "plugin:test_game": game_en},
        default_catalog=app_en,
        locales=["de-DE"],
        load_catalog_fn=catalogs.load_catalog,
        flatten_catalog_fn=catalogs.flatten_catalog,
    )
    assert game_de in result.files_removed
    assert not game_de.exists()
    unlink_idx = events.index(("unlink", game_de))
    chk_write_idx = events.index(("write", chk_file))
    assert unlink_idx < chk_write_idx
    assert stat.S_IMODE(chk_file.stat().st_mode) == 0o644


def test_revision_only_sync_leaves_checkpoint_unchanged(sync_workspace):
    src = sync_workspace["src"]
    checkpoint = sync.checkpoint_path(sync_workspace["app_en"])
    assert cli.main(["sync", "--path", str(src), "--revision", "first"]) == 0
    previous = checkpoint.read_bytes()
    assert cli.main(["sync", "--path", str(src), "--revision", "second"]) == 0
    assert checkpoint.read_bytes() == previous


def test_reverse_move_chain_checks_final_destination(sync_workspace):
    app = sync_workspace["app_en"]
    sync.save_migrations(
        sync.migrations_path(app),
        sync.MigrationManifest(
            moves=(
                sync.MoveDeclaration.create("app", "absent", "app", "common.stay"),
                sync.MoveDeclaration.create("app", "chain.start", "app", "absent"),
            )
        ),
    )
    before = app.with_name("de-DE.json").read_bytes()
    assert cli.main(["sync", "--path", str(sync_workspace["src"])]) == 1
    assert app.with_name("de-DE.json").read_bytes() == before


def test_retired_plugin_moves_translation_to_application(sync_workspace):
    app = sync_workspace["app_en"]
    game = sync_workspace["game_en"]
    game.unlink()
    sync.save_migrations(
        sync.migrations_path(app),
        sync.MigrationManifest(
            moves=(
                sync.MoveDeclaration.create(
                    "plugin:test_game", "existing", "app", "common.absent_tr"
                ),
            ),
            retired_owners=("plugin:test_game",),
        ),
    )
    game.with_name("de-DE.json").write_text(json.dumps({"existing": "Text"}))
    original = json.loads(game.with_name("de-DE.json").read_text())["existing"]
    assert cli.main(["sync", "--path", str(sync_workspace["src"])]) == 0
    assert json.loads(app.with_name("de-DE.json").read_text())["common"]["absent_tr"] == original
    assert not game.with_name("de-DE.json").exists()


def test_rename_rolls_back_manifest_failure_and_rejects_bad_paths(sync_workspace, monkeypatch):
    app = sync_workspace["app_en"]
    game = sync_workspace["game_en"]
    original = app.read_bytes(), game.read_bytes()

    def fail(*args):
        raise OSError("No space left")

    monkeypatch.setattr(sync_commands, "save_migrations", fail)
    for target in ("common..key", "common.stay.child", "common", "plugin:test_game::new"):
        assert (
            cli.main(["rename", "common.stay", target, "--path", str(sync_workspace["src"])]) == 1
        )
        assert (app.read_bytes(), game.read_bytes()) == original
    assert not sync.migrations_path(app).exists()


def test_intervening_invalid_english_stops_sync(tmp_path, monkeypatch):
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-q")
    master = tmp_path / "src/dunamodmanager/translations/en-US.json"
    master.parent.mkdir(parents=True)
    monkeypatch.setattr(catalogs, "ROOT", tmp_path)
    monkeypatch.setattr(catalogs, "DEFAULT_CATALOG", master)

    def commit(text):
        master.write_text(text)
        git("add", str(master))
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "catalog",
        )
        return git("rev-parse", "HEAD")

    start = commit('{"entry":"First"}')
    good = commit('{"entry":"Second"}')
    assert history.verify_history(start, good)
    commit('{"entry":null}')
    end = commit('{"entry":"Third"}')
    with pytest.raises(sync.SyncError, match="Invalid English"):
        history.verify_history(start, end)
    assert not history.verify_history(end, start)
    with pytest.raises(sync.SyncError):
        history.load_git_catalog("missing-ref", master)
