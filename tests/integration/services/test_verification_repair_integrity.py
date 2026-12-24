"""Integration tests for deployment verification, selective repair, and cleanup safety."""

from __future__ import annotations

import errno
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.staging import get_mod_staging_dir
from dunamodmanager.core.verifier import repair_mod_deployment
from tests.integration.identity_helpers import mod_identity


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()


def _make_archive(path: Path, files: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
    return path


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    *,
    strategy: str = "copy",
) -> dict[str, Any]:
    game_domain = "test_game"
    game_dir = tmp_path / "game"
    downloads_root = tmp_path / "downloads"
    staging_root = tmp_path / "staging"
    game_dir.mkdir(parents=True)
    (downloads_root / game_domain).mkdir(parents=True)
    (staging_root / game_domain).mkdir(parents=True)
    db_path = tmp_path / "library.sqlite"

    monkeypatch.setattr(config, "db_path", db_path)
    monkeypatch.setattr(config, "downloads_dir", downloads_root)
    monkeypatch.setattr(config, "staging_root", staging_root)

    plugin = BaseGamePlugin(
        game_id=game_domain,
        domain_name=game_domain,
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="*", strategy=strategy)],
    )
    plugin_registry.register(plugin)

    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile(game_domain)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    return {
        "tmp_path": tmp_path,
        "db": db,
        "db_path": db_path,
        "manager": manager,
        "game_domain": game_domain,
        "game_dir": game_dir,
        "downloads_dir": downloads_root / game_domain,
        "staging_root": staging_root,
        "plugin": plugin,
    }


def _install_sample_mod(
    env: dict[str, Any],
    *,
    provider_id: str = "101",
    title: str = "Sample",
    file_name: str = "sample.zip",
    files: dict[str, str] | None = None,
    record_archive: bool = True,
) -> tuple[str, Path, Path]:
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    payload = files if files is not None else {"a.bin": "AAA", "b.bin": "BBB", "user.ini": "stock"}
    archive = _make_archive(env["downloads_dir"] / file_name, payload)
    uid = mod_identity(db, game, provider_id)
    db.save_mod_metadata(game, uid, {"name": title, "version": "1.0"})
    db.save_local_file(game, uid, file_name, ModStatus.DOWNLOADED)
    db.set_active_file(game, uid, title, file_name)
    if record_archive:
        db.save_downloaded_archive(
            game, uid, provider_id, file_name, archive.stat().st_size, _md5(archive)
        )
    manager.stage_mod(game, uid, title, file_name)
    manager.enable_mod(game, uid, title, file_name)
    staging_dir = get_mod_staging_dir(game, uid, title, file_name=file_name)
    return uid, staging_dir, archive


def _reopen_status_subprocess(db_path: Path, game: str, file_name: str) -> tuple[str, str | None]:
    code = (
        "import json, sqlite3, sys;"
        "conn = sqlite3.connect(sys.argv[1]);"
        "lr = conn.execute('SELECT status FROM local_files WHERE game_id=? AND file_name=?',"
        " (sys.argv[2], sys.argv[3])).fetchone();"
        "pr = conn.execute('SELECT status FROM mod_profile_states WHERE game_id=? AND file_name=?',"
        " (sys.argv[2], sys.argv[3])).fetchone();"
        "print(json.dumps([lr[0] if lr else None, pr[0] if pr else None]))"
    )
    out = subprocess.check_output(
        [sys.executable, "-c", code, str(db_path), game, file_name], text=True
    )
    local_status, prof_status = json.loads(out)
    return local_status, prof_status


# ── Selective repair scope, late edits, and unreadable files ──────────────────


def test_repair_preserves_mutable_edits_late_edits_and_unreadable_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]
    uid, _staging, _archive = _install_sample_mod(env)

    # 1. Mutable edit in user.ini must survive repairing missing a.bin.
    (game_dir / "user.ini").write_text("MY EDITS", encoding="utf-8")
    (game_dir / "a.bin").unlink()
    report = manager.verify_game_deployment(game)
    assert [i.rel_path for i in report.issues_by_mod[uid]] == ["a.bin"]
    assert manager.repair_service.repair_mod(
        game, uid, "Sample", file_name="sample.zip", issues=report.issues_by_mod[uid]
    )
    assert (game_dir / "a.bin").read_text(encoding="utf-8") == "AAA"
    assert (game_dir / "user.ini").read_text(encoding="utf-8") == "MY EDITS"

    # 2. A file edited after the scan must not be overwritten during repair.
    (game_dir / "b.bin").write_text("SCAN_TIME", encoding="utf-8")
    scan2 = manager.verify_game_deployment(game)
    assert [i.issue_type for i in scan2.issues_by_mod[uid]] == ["checksum_mismatch"]
    (game_dir / "b.bin").write_text("LATE_USER_EDIT", encoding="utf-8")
    assert not manager.repair_service.repair_mod(
        game, uid, "Sample", file_name="sample.zip", issues=scan2.issues_by_mod[uid]
    )
    assert (game_dir / "b.bin").read_text(encoding="utf-8") == "LATE_USER_EDIT"

    # 3. An unreadable file (checksum_error) must be preserved and reported unresolved.
    (game_dir / "b.bin").write_text("UNREADABLE_EDIT", encoding="utf-8")
    from dunamodmanager.core import verifier

    real_sha = verifier.compute_file_sha256

    def fail_on_b(path: Path) -> str:
        if path == game_dir / "b.bin":
            raise PermissionError(errno.EACCES, "denied")
        return real_sha(path)

    with monkeypatch.context() as mp:
        mp.setattr(verifier, "compute_file_sha256", fail_on_b)
        scan3 = manager.verify_game_deployment(game)
        assert [i.issue_type for i in scan3.issues_by_mod[uid]] == ["checksum_error"]
        assert not manager.repair_service.repair_mod(
            game, uid, "Sample", file_name="sample.zip", issues=scan3.issues_by_mod[uid]
        )
    assert (game_dir / "b.bin").read_text(encoding="utf-8") == "UNREADABLE_EDIT"


# ── Partial staging and inventory preservation ────────────────────────────────


@pytest.mark.parametrize("strategy", ["copy", "hardlink", "symlink"])
def test_repair_refuses_incomplete_sources_without_shrinking_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, strategy: str
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy=strategy)
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]
    uid, staging_dir, archive = _install_sample_mod(env)
    manifest_path = staging_dir / ".dmm_manifest.json"
    original_manifest = manifest_path.read_text(encoding="utf-8")

    # Remove archive so incomplete staging cannot be reconstructed from verified input.
    archive.unlink()
    (staging_dir / "b.bin").unlink()
    (game_dir / "a.bin").unlink()
    if strategy == "copy":
        (game_dir / "b.bin").write_text("USER_SURVIVOR", encoding="utf-8")

    assert not manager.repair_mod(game, uid, "Sample")
    assert manifest_path.read_text(encoding="utf-8") == original_manifest
    if strategy == "copy":
        assert (game_dir / "b.bin").read_text(encoding="utf-8") == "USER_SURVIVOR"

    # Custom-only staging tree must also be refused without wiping game files.
    for child in list(staging_dir.iterdir()):
        if child.name not in (".dmm_staged", ".dmm_manifest.json"):
            child.unlink()
    (staging_dir / "personal.ini").write_text("mine", encoding="utf-8")
    assert not manager.repair_mod(game, uid, "Sample")
    assert manifest_path.read_text(encoding="utf-8") == original_manifest
    assert (staging_dir / "personal.ini").read_text(encoding="utf-8") == "mine"


def test_repair_rejects_drifted_staging_bytes_and_changed_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]
    uid, staging_dir, archive = _install_sample_mod(env)
    manifest_before = (staging_dir / ".dmm_manifest.json").read_text(encoding="utf-8")

    # Changed staged bytes must be rejected instead of becoming the new baseline.
    (staging_dir / "b.bin").write_text("BAD", encoding="utf-8")
    (game_dir / "a.bin").unlink()
    assert not manager.repair_mod(game, uid, "Sample")
    assert (game_dir / "b.bin").read_text(encoding="utf-8") == "BBB"
    assert not (game_dir / "a.bin").exists()
    assert (staging_dir / ".dmm_manifest.json").read_text(encoding="utf-8") == manifest_before

    # Replacing the archive with different contents must refuse recovery with no leftovers.
    for name in ("a.bin", "b.bin", "user.ini"):
        (staging_dir / name).unlink()
    _make_archive(archive, {"other.bin": "OTHER"})
    assert not manager.repair_mod(game, uid, "Sample")
    assert not (game_dir / "other.bin").exists()
    assert (game_dir / "b.bin").read_text(encoding="utf-8") == "BBB"
    assert (game_dir / "user.ini").read_text(encoding="utf-8") == "stock"
    assert (staging_dir / ".dmm_manifest.json").read_text(encoding="utf-8") == manifest_before


# ── Stale requests and conflict winners ───────────────────────────────────────


def test_stale_repair_after_disable_makes_no_writes_or_reenable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]
    uid, _staging, _archive = _install_sample_mod(env)

    (game_dir / "a.bin").unlink()
    report = manager.verify_game_deployment(game)
    assert uid in report.issues_by_mod

    manager.disable_mod(game, uid, "Sample", "sample.zip")
    repaired = manager.repair_service.repair_mods_batch(
        game, list(report.issues_by_mod.keys()), report=report
    )
    assert repaired == []
    assert not (game_dir / "a.bin").exists()

    local_status, prof_status = _reopen_status_subprocess(env["db_path"], game, "sample.zip")
    assert local_status == ModStatus.DISABLED
    assert prof_status == ModStatus.DISABLED


def test_repair_protects_conflict_winner_on_lookup_error_and_missing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]

    uid_sub, sub_dir, _ = _install_sample_mod(
        env, provider_id="101", title="Sub", file_name="sub.zip"
    )
    uid_win, win_dir, _ = _install_sample_mod(
        env,
        provider_id="102",
        title="Winner",
        file_name="win.zip",
        files={"b.bin": "WIN"},
    )
    db.overwrites.set_mod_overwrite(
        game, "default", dominant_mod_uid=uid_win, subordinate_mod_uid=uid_sub
    )
    # Reconcile loser manifest via scan.
    manager.verify_game_deployment(game)

    # 1. Lookup failure (EIO) must abort repair without replacing WIN.
    (game_dir / "a.bin").unlink()
    with monkeypatch.context() as mp:
        mp.setattr(
            manager.conflict_service,
            "get_path_superseded_by",
            lambda *a, **kw: (_ for _ in ()).throw(OSError(errno.EIO, "io failure")),
        )
        assert not manager.repair_mod(game, uid_sub, "Sub")
    assert (game_dir / "b.bin").read_text(encoding="utf-8") == "WIN"

    # 2. Both files missing: repairing loser must not install BBB over the winner's path.
    (game_dir / "b.bin").unlink()
    assert manager.repair_mod(game, uid_sub, "Sub")
    assert (game_dir / "a.bin").read_text(encoding="utf-8") == "AAA"
    assert not (game_dir / "b.bin").exists()
    sub_manifest = DeploymentManifest.load(sub_dir / ".dmm_manifest.json")
    assert sub_manifest is not None
    b_rec = next(r for r in sub_manifest.deployed_files if r.rel_path == "b.bin")
    assert b_rec.strategy == "superseded"
    win_manifest = DeploymentManifest.load(win_dir / ".dmm_manifest.json")
    assert win_manifest is not None


# ── Missing sources, manifest fallback, completeness, and strategy checks ─────


def test_verification_keeps_missing_sources_visible_without_downgrading_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]
    uid, staging_dir, archive = _install_sample_mod(env)
    (game_dir / "a.bin").unlink()

    # Missing archive with staging intact must still report missing a.bin.
    backup_archive = tmp_path / "sample.zip.bak"
    archive.rename(backup_archive)
    rep1 = manager.verify_game_deployment(game)
    assert rep1.total_enabled == 1
    assert uid in rep1.issues_by_mod
    assert db.get_local_file_status(game, "sample.zip") == ModStatus.ENABLED

    # Restore archive, move staging aside: verification must report missing_staging
    # and must NOT downgrade local_files.status to Downloaded.
    backup_archive.rename(archive)
    backup_staging = tmp_path / "staging_bak"
    staging_dir.rename(backup_staging)
    rep2 = manager.verify_game_deployment(game)
    assert rep2.total_enabled == 1
    assert [i.issue_type for i in rep2.issues_by_mod[uid]] == ["missing_staging"]
    assert db.get_local_file_status(game, "sample.zip") == ModStatus.ENABLED


def test_manifest_fallback_incomplete_and_unsupported_strategy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]
    uid, staging_dir, _archive = _install_sample_mod(env)
    manifest_path = staging_dir / ".dmm_manifest.json"
    valid_json = manifest_path.read_text(encoding="utf-8")

    # 1. Corrupt copy with valid manifest omitted for a.bin reports both issues.
    (game_dir / "a.bin").write_text("BAD", encoding="utf-8")
    parsed = json.loads(valid_json)
    parsed["deployed_files"] = [r for r in parsed["deployed_files"] if r["rel_path"] != "a.bin"]
    manifest_path.write_text(json.dumps(parsed), encoding="utf-8")
    rep_inc = manager.verify_game_deployment(game)
    issue_types_inc = {i.issue_type for i in rep_inc.issues_by_mod[uid]}
    assert "manifest_incomplete" in issue_types_inc
    assert "checksum_mismatch" in issue_types_inc

    # 2. Unsupported strategy string -> unsupported_strategy.
    parsed_bad_strat = json.loads(valid_json)
    for rec in parsed_bad_strat["deployed_files"]:
        rec["strategy"] = "unknown"
    manifest_path.write_text(json.dumps(parsed_bad_strat), encoding="utf-8")
    rep_strat = manager.verify_game_deployment(game)
    assert all(i.issue_type == "unsupported_strategy" for i in rep_strat.issues_by_mod[uid])

    # 3. Malformed manifest JSON -> manifest_unreadable + checksum_mismatch.
    manifest_path.write_text("{not-json", encoding="utf-8")
    rep_mal = manager.verify_game_deployment(game)
    types_mal = {i.issue_type for i in rep_mal.issues_by_mod[uid]}
    assert "manifest_unreadable" in types_mal
    assert "checksum_mismatch" in types_mal

    # 4. Removed manifest with differing copy bytes -> checksum_mismatch and degraded_keys.
    manifest_path.unlink()
    rep_missing = manager.verify_game_deployment(game)
    assert [i.issue_type for i in rep_missing.issues_by_mod[uid]] == ["checksum_mismatch"]
    assert uid in rep_missing.degraded_keys


# ── Symlink target ownership and copy entry type validation ───────────────────


def test_symlink_target_ownership_and_copy_entry_type_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    # Symlink misdirection checks (including mutable INI and missing expected source).
    sym_dir = tmp_path / "sym_env"
    sym_env = _setup_env(sym_dir, monkeypatch, request, strategy="symlink")
    uid_s, stg_s, _ = _install_sample_mod(sym_env)
    g_sym: Path = sym_env["game_dir"]

    # Ordinary mutable edit in place passes.
    (g_sym / "user.ini").write_text("edited=1", encoding="utf-8")
    assert sym_env["manager"].verify_game_deployment(sym_env["game_domain"]).is_cleanly_verified

    # Redirecting user.ini to b.bin must be flagged.
    (g_sym / "user.ini").unlink()
    (g_sym / "user.ini").symlink_to(stg_s / "b.bin")
    rep_s1 = sym_env["manager"].verify_game_deployment(sym_env["game_domain"])
    assert [(i.rel_path, i.issue_type) for i in rep_s1.issues_by_mod[uid_s]] == [
        ("user.ini", "overwritten_symlink")
    ]

    # Redirecting a.bin to b.bin with staged a.bin removed must also be flagged.
    (g_sym / "user.ini").unlink()
    (g_sym / "user.ini").symlink_to(stg_s / "user.ini")
    (stg_s / "a.bin").unlink()
    (g_sym / "a.bin").unlink()
    (g_sym / "a.bin").symlink_to(stg_s / "b.bin")
    rep_s2 = sym_env["manager"].verify_game_deployment(sym_env["game_domain"])
    assert [(i.rel_path, i.issue_type) for i in rep_s2.issues_by_mod[uid_s]] == [
        ("a.bin", "overwritten_symlink")
    ]

    # Copy entry-type checks (directory and unexpected symlink).
    cpy_dir = tmp_path / "cpy_env"
    cpy_env = _setup_env(cpy_dir, monkeypatch, request, strategy="copy")
    uid_c, stg_c, _ = _install_sample_mod(cpy_env)
    g_cpy: Path = cpy_env["game_dir"]

    (g_cpy / "user.ini").unlink()
    (g_cpy / "user.ini").mkdir()
    (g_cpy / "a.bin").unlink()
    (g_cpy / "a.bin").symlink_to(stg_c / "a.bin")
    rep_c = cpy_env["manager"].verify_game_deployment(cpy_env["game_domain"])
    assert sorted((i.rel_path, i.issue_type) for i in rep_c.issues_by_mod[uid_c]) == [
        ("a.bin", "invalid_file_type"),
        ("user.ini", "invalid_file_type"),
    ]


# ── Multi-component verification and repair ───────────────────────────────────


def test_multi_component_verification_and_targeted_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]

    uid = mod_identity(db, game, "501")
    db.save_mod_metadata(game, uid, {"name": "Sample", "version": "1.0"})
    for title, fn, payload in (
        ("Sample", "sample.zip", {"a.bin": "AAA"}),
        ("Addon", "addon.zip", {"c.bin": "CCC"}),
    ):
        arc = _make_archive(env["downloads_dir"] / fn, payload)
        db.save_local_file(game, uid, fn, ModStatus.DOWNLOADED)
        db.set_active_file(game, uid, title, fn)
        db.save_downloaded_archive(game, uid, title.lower(), fn, arc.stat().st_size, _md5(arc))
        manager.stage_mod(game, uid, title, fn)
        manager.enable_mod(game, uid, title, fn)

    (game_dir / "a.bin").unlink()
    (game_dir / "c.bin").unlink()

    full = manager.verify_game_deployment(game)
    selected = manager.verify_mods_integrity(game, [uid])
    assert full.total_enabled == 2
    assert selected.total_enabled == 2
    assert len(full.issues_by_mod) == 2
    assert len(selected.issues_by_mod) == 2

    # Repair only the Addon component.
    addon_key = next(k for k, fn in full.mod_files.items() if fn == "addon.zip")
    repaired_one = manager.repair_service.repair_mods_batch(game, [addon_key], report=full)
    assert repaired_one == [addon_key]
    assert (game_dir / "c.bin").read_text(encoding="utf-8") == "CCC"
    assert not (game_dir / "a.bin").exists()

    # Repair remaining component via batch repair and confirm clean rescan.
    after_one = manager.verify_game_deployment(game)
    assert len(after_one.issues_by_mod) == 1
    repaired_all = manager.repair_service.repair_mods_batch(
        game, list(after_one.issues_by_mod.keys()), report=after_one
    )
    assert repaired_all == list(after_one.issues_by_mod.keys())
    assert manager.verify_game_deployment(game).is_cleanly_verified


# ── Path-specific ignores and cleanup protections ─────────────────────────────


def test_path_specific_ignore_preserves_other_failures_and_tracks_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    manager: ModManager = env["manager"]
    game: str = env["game_domain"]
    game_dir: Path = env["game_dir"]
    uid, _staging, _archive = _install_sample_mod(env)

    (game_dir / "a.bin").unlink()
    manager.ignore_mod_repair(game, uid, ignored=True, rel_path="user.ini")
    rep = manager.verify_game_deployment(game)
    assert uid in rep.issues_by_mod
    assert [i.rel_path for i in rep.issues_by_mod[uid]] == ["a.bin"]
    assert rep.skipped_count == 0

    # Wildcard ignore suppresses the item and reports skipped separately (not cleanly verified).
    manager.ignore_mod_repair(game, uid, ignored=True, rel_path="*")
    rep_wild = manager.verify_game_deployment(game)
    assert not rep_wild.has_issues
    assert rep_wild.skipped_count == 1
    assert rep_wild.healthy_count == 0
    assert not rep_wild.is_cleanly_verified


def test_cleanup_preserves_restored_archive_title_prefix_and_prunes_orphan_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_env(tmp_path, monkeypatch, request, strategy="copy")
    db: DatabaseManager = env["db"]
    game: str = env["game_domain"]
    dl_dir: Path = env["downloads_dir"]

    # Present anchor archive keeps the game directory identified.
    anchor = _make_archive(dl_dir / "sample.zip", {"a.bin": "AAA"})
    uid_anchor = mod_identity(db, game, "701")
    db.save_mod_metadata(game, uid_anchor, {"name": "Simulated Model", "version": "1.0"})
    db.save_local_file(game, uid_anchor, "sample.zip", ModStatus.DOWNLOADED)
    db.save_downloaded_archive(
        game, uid_anchor, "701", "sample.zip", anchor.stat().st_size, _md5(anchor)
    )
    db.set_active_file(game, uid_anchor, "Simulated Model", "sample.zip")
    # Rename metadata: sole active-file selection starting with "Simulated Mod" must survive.
    db.save_mod_metadata(game, uid_anchor, {"name": "New Name", "version": "1.0"})

    # Extra archive restored right before cleanup's second connection scope must survive.
    extra = _make_archive(dl_dir / "extra.zip", {"e.bin": "EEE"})
    uid_extra = mod_identity(db, game, "702")
    db.save_mod_metadata(game, uid_extra, {"name": "Extra", "version": "1.0"})
    db.save_local_file(game, uid_extra, "extra.zip", ModStatus.DOWNLOADED)
    db.save_downloaded_archive(
        game, uid_extra, "702", "extra.zip", extra.stat().st_size, _md5(extra)
    )
    db.set_active_file(game, uid_extra, "Extra", "extra.zip")
    db.tools.save_tool(
        Tool(
            tool_id="tool_extra",
            game_id=game,
            mod_uid=uid_extra,
            name="Extra Tool",
            executable_path="e.bin",
        )
    )

    moved_extra = tmp_path / "extra.zip.moved"
    extra.rename(moved_extra)

    real_get_conn = db.mods.maintenance.conn_mgr.get_connection
    conn_calls = 0

    class RestoringConnMgr:
        def get_connection(self):
            nonlocal conn_calls
            conn_calls += 1
            if conn_calls == 2 and moved_extra.exists():
                moved_extra.rename(extra)
            return real_get_conn()

    with monkeypatch.context() as mp:
        mp.setattr(db.mods.maintenance, "conn_mgr", RestoringConnMgr())
        counts = db.mods.maintenance.cleanup_orphaned_records()

    assert counts["local_files"] == 0
    assert counts["downloaded_archives"] == 0
    assert counts["registered_tools"] == 0
    opts = db.get_mod_user_options(game)
    assert f"{uid_anchor}_Simulated Model" in opts
    assert f"{uid_extra}_Extra" in opts
    assert db.tools.get_tool(game, "tool_extra") is not None

    # When extra.zip stays absent across both probe and commit, its orphaned tool is pruned.
    extra.rename(moved_extra)
    counts_absent = db.cleanup_orphaned_records()
    assert counts_absent["local_files"] == 1
    assert counts_absent["downloaded_archives"] == 1
    assert counts_absent["registered_tools"] == 1
    assert db.tools.get_tool(game, "tool_extra") is None
    assert repair_mod_deployment(game, uid_extra, "Extra", "extra.zip") is False
