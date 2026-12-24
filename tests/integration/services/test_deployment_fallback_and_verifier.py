"""Integration tests for Deployment Fallback Redeployment and Verifier Supersede Protection."""

import errno
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import SymlinkStrategy
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.staging import disable_mod, stage_mod
from dunamodmanager.core.verifier import repair_mod_deployment, verify_mod_integrity


@pytest.fixture
def fallback_env(tmp_path: Path, request):
    db_file = tmp_path / "test.db"
    db = DatabaseManager(db_file)
    request.addfinalizer(db.close)
    game_domain = "test_game"
    game_name = "Test Game"
    profile_id = "default"
    db.profiles.ensure_default_profile(game_domain)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    staging_root = tmp_path / "staging" / game_name
    staging_root.mkdir(parents=True, exist_ok=True)

    plugin = BaseGamePlugin(
        game_id=game_domain,
        domain_name=game_domain,
        display_name=game_name,
        deployment_root=game_dir,
        staging_root=staging_root,
    )

    cs = ConflictService(db)
    request.addfinalizer(cs.close)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(plugin_registry, "find_plugin", lambda d: plugin)
        mp.setattr(plugin_registry, "get_plugin", lambda d: plugin)
        mp.setattr(config, "get_game_staging_dir", lambda _, *, create=True: staging_root)
        mp.setattr(config, "db_path", db_file)
        yield {
            "db": db,
            "plugin": plugin,
            "cs": cs,
            "game_dir": game_dir,
            "staging_root": staging_root,
            "game_domain": game_domain,
            "game_name": game_name,
            "profile_id": profile_id,
        }


def _repair_component(
    env, uid, title, file_name, contents, paths=("assets/first.bin", "assets/second.bin")
):
    directory = env["staging_root"] / f"{title}_{uid}"
    directory.mkdir()
    (directory / ".dmm_staged").write_text(file_name)
    for path in paths:
        source = directory / path
        source.parent.mkdir(exist_ok=True, parents=True)
        source.write_text(contents)
    env["db"].save_local_file(env["game_domain"], uid, file_name, status=ModStatus.ENABLED)
    env["db"].save_mod_metadata(env["game_domain"], uid, {"name": title})
    stage_mod(
        directory,
        env["game_dir"],
        plugin=env["plugin"],
        conflict_service=env["cs"],
        game_id=env["game_domain"],
    )
    return directory


def _repair(env, uid, title="Subordinate", file_name="subordinate.zip"):
    return repair_mod_deployment(
        env["game_name"], uid, title, file_name, conflict_service=env["cs"]
    )


@pytest.mark.parametrize(
    "rule_kind", ["none", "transitive", "component", "disabled", "changed_identity"]
)
def test_repair_snapshot_keeps_provider_and_ownership_checks(fallback_env, rule_kind):
    env = fallback_env
    db, cs = env["db"], env["cs"]
    game, profile = env["game_domain"], env["profile_id"]
    subordinate = _mod_identity(db, game, "201")
    dominant = _mod_identity(db, game, "202")
    sub_dir = _repair_component(env, subordinate, "Subordinate", "subordinate.zip", "subordinate")
    dom_dir = _repair_component(env, dominant, "Dominant", "dominant.zip", "dominant")
    winner = dominant
    if rule_kind == "transitive":
        middle = _mod_identity(db, game, "203")
        db.overwrites.set_mod_overwrite(game, profile, dominant, middle)
        db.overwrites.set_mod_overwrite(game, profile, middle, subordinate)
    elif rule_kind != "none":
        kwargs = {}
        if rule_kind == "component":
            kwargs = {"dominant_component": dom_dir.name, "subordinate_component": sub_dir.name}
            winner = f"{dominant}::{dom_dir.name}"
        db.overwrites.set_mod_overwrite(game, profile, dominant, subordinate, **kwargs)
    if rule_kind == "disabled":
        db.update_local_file_status(game, "dominant.zip", ModStatus.DISABLED)
    if rule_kind == "changed_identity":
        for path in ("assets/first.bin", "assets/second.bin"):
            destination = env["game_dir"] / path
            destination.unlink()
            destination.write_text("unrelated replacement")

    preserved = rule_kind in ("transitive", "component")
    with cs.repair_scope(game, profile, subordinate, sub_dir.name) as ancestry:
        for path in ("assets/first.bin", "assets/second.bin"):
            assert cs.get_path_superseded_by(
                game,
                profile,
                subordinate,
                path,
                env["game_dir"] / path,
                sub_dir.name,
                overwrite_ancestry=ancestry,
            ) == (winner if preserved else None)
    assert _repair(env, subordinate)
    manifest = DeploymentManifest.load(sub_dir / ".dmm_manifest.json")
    assert manifest is not None and len(manifest.deployed_files) == 2
    for record in manifest.deployed_files:
        assert record.strategy == ("superseded" if preserved else "symlink")
        assert record.overridden_by == (winner if preserved else None)
        assert record.source_rel_path == record.rel_path
        destination = env["game_dir"] / record.rel_path
        assert destination.read_text() == ("dominant" if preserved else "subordinate")
        assert destination.resolve() == (dom_dir if preserved else sub_dir) / record.rel_path


def test_repair_snapshot_distinguishes_same_parent_components(fallback_env):
    env = fallback_env
    db, game, profile = env["db"], env["game_domain"], env["profile_id"]
    parent = _mod_identity(db, game, "204")
    first = _repair_component(env, parent, "First", "first.zip", "first")
    second = _repair_component(env, parent, "Second", "second.zip", "second")
    db.overwrites.set_mod_overwrite(
        game,
        profile,
        parent,
        parent,
        dominant_component=second.name,
        subordinate_component=first.name,
    )
    assert _repair(env, parent, "First", "first.zip")
    first_manifest = DeploymentManifest.load(first / ".dmm_manifest.json")
    assert first_manifest is not None and len(first_manifest.deployed_files) == 2
    assert {r.overridden_by for r in first_manifest.deployed_files} == {f"{parent}::{second.name}"}
    assert _repair(env, parent, "Second", "second.zip")
    second_manifest = DeploymentManifest.load(second / ".dmm_manifest.json")
    assert second_manifest is not None and len(second_manifest.deployed_files) == 2
    assert {r.strategy for r in second_manifest.deployed_files} == {"symlink"}
    for record in second_manifest.deployed_files:
        assert (env["game_dir"] / record.rel_path).resolve() == second / record.rel_path
        assert (env["game_dir"] / record.rel_path).read_text() == "second"


def test_repair_rechecks_destination_identity_for_each_file(fallback_env, monkeypatch):
    env = fallback_env
    db, cs, game, profile = env["db"], env["cs"], env["game_domain"], env["profile_id"]
    subordinate = _mod_identity(db, game, "205")
    dominant = _mod_identity(db, game, "206")
    sub_dir = _repair_component(env, subordinate, "Subordinate", "subordinate.zip", "subordinate")
    dom_dir = _repair_component(env, dominant, "Dominant", "dominant.zip", "dominant")
    db.overwrites.set_mod_overwrite(game, profile, dominant, subordinate)
    original_lookup = cs.get_path_superseded_by
    results = {}

    def lookup(*args, **kwargs):
        destination = kwargs["actual_deployed_path"]
        if results:
            destination.unlink()
            destination.write_text("replacement after ancestry capture")
        result = original_lookup(*args, **kwargs)
        results[kwargs["rel_path"]] = result
        return result

    monkeypatch.setattr(cs, "get_path_superseded_by", lookup)
    # When the first file is replaced after scan-time inspection, repair preserves it
    # and reports an unresolved result while still honoring the dominant winner on the second file.
    assert not _repair(env, subordinate)
    assert list(results.values()) == [dominant, None]
    manifest = DeploymentManifest.load(sub_dir / ".dmm_manifest.json")
    assert manifest is not None and len(manifest.deployed_files) == 2
    first_dest = env["game_dir"] / "assets/first.bin"
    assert first_dest.read_text() == "replacement after ancestry capture"
    second_dest = env["game_dir"] / "assets/second.bin"
    assert second_dest.resolve() == dom_dir / "assets/second.bin"
    assert second_dest.read_text() == "dominant"


def test_repair_uses_one_rule_snapshot_during_concurrent_commit(fallback_env, monkeypatch):
    env = fallback_env
    db, cs, game, profile = env["db"], env["cs"], env["game_domain"], env["profile_id"]
    subordinate = _mod_identity(db, game, "207")
    dominant = _mod_identity(db, game, "208")
    sub_dir = _repair_component(env, subordinate, "Subordinate", "subordinate.zip", "subordinate")
    dom_dir = _repair_component(env, dominant, "Dominant", "dominant.zip", "dominant")
    db.overwrites.set_mod_overwrite(game, profile, dominant, subordinate)
    original_lookup = cs.get_path_superseded_by
    results = []

    def change_rules():
        # A separate connection can commit without acquiring the deployment lock.
        writer = DatabaseManager(db.db_path)
        try:
            assert writer.overwrites.remove_mod_overwrite(game, profile, dominant, subordinate)
        finally:
            writer.close()

    with ThreadPoolExecutor(max_workers=1) as executor:

        def lookup(*args, **kwargs):
            if not results:
                assert not executor.submit(db.get_deployment_lock(game).acquire, False).result(
                    timeout=10
                )
                executor.submit(change_rules).result(timeout=10)
            result = original_lookup(*args, **kwargs)
            results.append(result)
            return result

        with monkeypatch.context() as mp:
            mp.setattr(cs, "get_path_superseded_by", lookup)
            assert _repair(env, subordinate)
    assert results == [dominant, dominant]
    manifest = DeploymentManifest.load(sub_dir / ".dmm_manifest.json")
    assert manifest is not None and {r.overridden_by for r in manifest.deployed_files} == {dominant}
    assert all(
        (env["game_dir"] / r.rel_path).resolve() == dom_dir / r.rel_path
        for r in manifest.deployed_files
    )
    assert not db.overwrites.get_mod_overwrites(game, profile)
    assert _repair(env, subordinate)
    manifest = DeploymentManifest.load(sub_dir / ".dmm_manifest.json")
    assert manifest is not None and {r.strategy for r in manifest.deployed_files} == {"symlink"}
    assert all(
        (env["game_dir"] / r.rel_path).resolve() == sub_dir / r.rel_path
        for r in manifest.deployed_files
    )


def test_failed_repair_restores_files_and_retry_reads_new_rules(fallback_env, monkeypatch):
    env = fallback_env
    db, game, profile = env["db"], env["game_domain"], env["profile_id"]
    subordinate = _mod_identity(db, game, "209")
    dominant = _mod_identity(db, game, "210")
    sub_dir = _repair_component(env, subordinate, "Subordinate", "subordinate.zip", "subordinate")
    dom_dir = _repair_component(env, dominant, "Dominant", "dominant.zip", "dominant")
    manifest_path = sub_dir / ".dmm_manifest.json"
    old_manifest = manifest_path.read_bytes()
    original_deploy = SymlinkStrategy.deploy
    deployed = []

    def fail_second(self, source, destination, *args, **kwargs):
        deployed.append(destination)
        if len(deployed) == 2:
            raise OSError(errno.ENOSPC, "synthetic full device")
        return original_deploy(self, source, destination, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(SymlinkStrategy, "deploy", fail_second)
        assert not _repair(env, subordinate)
    assert len(deployed) == 2
    assert manifest_path.read_bytes() == old_manifest
    assert all(path.resolve() == dom_dir / path.relative_to(env["game_dir"]) for path in deployed)
    assert all(path.read_text() == "dominant" for path in deployed)
    assert not list(env["game_dir"].rglob(".dmm_rollback_*"))
    db.overwrites.set_mod_overwrite(game, profile, dominant, subordinate)
    assert _repair(env, subordinate)
    manifest = DeploymentManifest.load(manifest_path)
    assert manifest is not None and len(manifest.deployed_files) == 2
    assert {r.strategy for r in manifest.deployed_files} == {"superseded"}
    assert {r.overridden_by for r in manifest.deployed_files} == {dominant}
    assert all(
        (env["game_dir"] / r.rel_path).resolve() == dom_dir / r.rel_path
        for r in manifest.deployed_files
    )


def test_verifier_skips_superseded_file_no_issues(fallback_env):
    """When Mod A dominates Mod B on a conflicting path, Mod B verification reports 0 issues."""
    env = fallback_env
    db: DatabaseManager = env["db"]
    parent_1 = _mod_identity(db, env["game_domain"], "102")
    parent_2 = _mod_identity(db, env["game_domain"], "101")
    cs: ConflictService = env["cs"]
    game_domain = env["game_domain"]
    game_dir = env["game_dir"]
    staging_root = env["staging_root"]
    plugin = env["plugin"]
    profile_id = env["profile_id"]

    # Set up staging for Mod B (subordinate)
    mod_b_dir = staging_root / f"ModB_{parent_1}"
    mod_b_dir.mkdir(parents=True)
    b_file = mod_b_dir / "r6" / "scripts" / "shared.reds"
    b_file.parent.mkdir(parents=True)
    b_file.write_text("print('Mod B')")
    (mod_b_dir / ".dmm_staged").write_text("mod_b.zip")

    # Set up staging for Mod A (dominant)
    mod_a_dir = staging_root / f"ModA_{parent_2}"
    mod_a_dir.mkdir(parents=True)
    a_file = mod_a_dir / "r6" / "scripts" / "shared.reds"
    a_file.parent.mkdir(parents=True)
    a_file.write_text("print('Mod A dominant')")
    (mod_a_dir / ".dmm_staged").write_text("mod_a.zip")

    # Add DB records for both mods as Enabled
    db.save_local_file(game_domain, parent_1, "mod_b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod B"})
    db.save_local_file(game_domain, parent_2, "mod_a.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_2, {"name": "Mod A"})

    # Establish overwrite rule: 101 dominates 102
    db.overwrites.set_mod_overwrite(
        game_domain, profile_id, dominant_mod_uid=parent_2, subordinate_mod_uid=parent_1
    )

    # Deploy Mod B first
    stage_mod(mod_b_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)

    # Deploy Mod A (dominates, overwrites file in game_dir)
    stage_mod(mod_a_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)

    deployed_path = game_dir / "r6" / "scripts" / "shared.reds"
    assert deployed_path.is_symlink() or deployed_path.is_file()
    assert deployed_path.read_text() == "print('Mod A dominant')"

    # Verify Mod B integrity — should detect superseded state and report 0 issues
    issues = verify_mod_integrity(
        game_name=env["game_name"],
        mod_uid=parent_1,
        title="Mod B",
        file_name="mod_b.zip",
        conflict_service=cs,
    )
    assert len(issues) == 0


def test_repair_preserves_dominant_file(fallback_env):
    """Repairing a subordinate mod preserves the dominant mod's deployed file."""
    env = fallback_env
    db: DatabaseManager = env["db"]
    parent_1 = _mod_identity(db, env["game_domain"], "102")
    parent_2 = _mod_identity(db, env["game_domain"], "101")
    cs: ConflictService = env["cs"]
    game_domain = env["game_domain"]
    game_dir = env["game_dir"]
    staging_root = env["staging_root"]
    plugin = env["plugin"]
    profile_id = env["profile_id"]

    # Mod B (subordinate)
    mod_b_dir = staging_root / f"ModB_{parent_1}"
    mod_b_dir.mkdir(parents=True)
    b_file = mod_b_dir / "r6" / "scripts" / "shared.reds"
    b_file.parent.mkdir(parents=True)
    b_file.write_text("print('Mod B subordinate')")
    (mod_b_dir / ".dmm_staged").write_text("mod_b.zip")

    # Mod A (dominant)
    mod_a_dir = staging_root / f"ModA_{parent_2}"
    mod_a_dir.mkdir(parents=True)
    a_file = mod_a_dir / "r6" / "scripts" / "shared.reds"
    a_file.parent.mkdir(parents=True)
    a_file.write_text("print('Mod A dominant')")
    (mod_a_dir / ".dmm_staged").write_text("mod_a.zip")

    db.save_local_file(game_domain, parent_1, "mod_b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod B"})
    db.save_local_file(game_domain, parent_2, "mod_a.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_2, {"name": "Mod A"})
    db.overwrites.set_mod_overwrite(
        game_domain, profile_id, dominant_mod_uid=parent_2, subordinate_mod_uid=parent_1
    )

    # Stage Mod A
    stage_mod(mod_a_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)
    dest = game_dir / "r6" / "scripts" / "shared.reds"
    assert dest.read_text() == "print('Mod A dominant')"

    # Repair Mod B — should preserve Mod A's file
    success = repair_mod_deployment(
        game_name=env["game_name"],
        mod_uid=parent_1,
        title="Mod B",
        file_name="mod_b.zip",
        conflict_service=cs,
    )
    assert success is True
    # Verify dominant file was NOT clobbered by Mod B repair
    assert dest.read_text() == "print('Mod A dominant')"


def test_bisector_elimination_fallback_relinking(fallback_env, request):
    """Bisection rounds eliminating a dominant mod trigger automatic fallback relinking."""
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.troubleshooting.deployer import BisectorDeployer

    env = fallback_env
    db: DatabaseManager = env["db"]
    parent_1 = _mod_identity(db, env["game_domain"], "102")
    parent_2 = _mod_identity(db, env["game_domain"], "101")
    cs: ConflictService = env["cs"]
    game_domain = env["game_domain"]
    game_name = env["game_name"]
    game_dir = env["game_dir"]
    staging_root = env["staging_root"]
    plugin = env["plugin"]
    profile_id = env["profile_id"]

    # Mod B (subordinate)
    mod_b_dir = staging_root / f"ModB_{parent_1}"
    mod_b_dir.mkdir(parents=True)
    b_file = mod_b_dir / "r6" / "scripts" / "shared.reds"
    b_file.parent.mkdir(parents=True)
    b_file.write_text("print('Mod B subordinate')")
    (mod_b_dir / ".dmm_staged").write_text("mod_b.zip")

    # Mod A (dominant)
    mod_a_dir = staging_root / f"ModA_{parent_2}"
    mod_a_dir.mkdir(parents=True)
    a_file = mod_a_dir / "r6" / "scripts" / "shared.reds"
    a_file.parent.mkdir(parents=True)
    a_file.write_text("print('Mod A dominant')")
    (mod_a_dir / ".dmm_staged").write_text("mod_a.zip")

    db.save_local_file(game_domain, parent_1, "mod_b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod B"})
    db.save_local_file(game_domain, parent_2, "mod_a.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_2, {"name": "Mod A"})
    db.overwrites.set_mod_overwrite(
        game_domain, profile_id, dominant_mod_uid=parent_2, subordinate_mod_uid=parent_1
    )

    # Initial state: Deploy both (Mod A dominant wins)
    stage_mod(mod_b_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)
    stage_mod(mod_a_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)
    dest = game_dir / "r6" / "scripts" / "shared.reds"
    assert dest.read_text() == "print('Mod A dominant')"

    # Create manager and deployer
    manager = ModManager(db)
    request.addfinalizer(manager.close)
    deployer = BisectorDeployer(manager=manager)

    # Bisection Step: Eliminate Mod A, keeping only Mod B deployed
    newly_deployed = deployer.apply_deployment(
        game_id=game_name,
        to_deploy_ids={parent_1},
        initial_active_ids={parent_2, parent_1},
        currently_deployed_ids={parent_2, parent_1},
        mod_metadata={
            parent_2: (parent_2, "Mod A", "mod_a.zip"),
            parent_1: (parent_1, "Mod B", "mod_b.zip"),
        },
        mod_active_items={
            parent_2: [(parent_2, "Mod A", "mod_a.zip")],
            parent_1: [(parent_1, "Mod B", "mod_b.zip")],
        },
    )

    assert newly_deployed == {parent_1}
    # Verifying fallback: Subordinate Mod B's file was automatically relinked!
    assert dest.exists()
    assert dest.read_text() == "print('Mod B subordinate')"


def test_disable_dominant_mod_triggers_fallback_relinking(fallback_env):
    """Disabling Mod A automatically and atomically falls back to redeploying Mod B."""
    env = fallback_env
    db: DatabaseManager = env["db"]
    parent_1 = _mod_identity(db, env["game_domain"], "102")
    parent_2 = _mod_identity(db, env["game_domain"], "101")
    cs: ConflictService = env["cs"]
    game_domain = env["game_domain"]
    game_dir = env["game_dir"]
    staging_root = env["staging_root"]
    plugin = env["plugin"]
    profile_id = env["profile_id"]

    # Mod B (subordinate)
    mod_b_dir = staging_root / f"ModB_{parent_1}"
    mod_b_dir.mkdir(parents=True)
    b_file = mod_b_dir / "r6" / "scripts" / "shared.reds"
    b_file.parent.mkdir(parents=True)
    b_file.write_text("print('Mod B subordinate')")
    (mod_b_dir / ".dmm_staged").write_text("mod_b.zip")

    # Mod A (dominant)
    mod_a_dir = staging_root / f"ModA_{parent_2}"
    mod_a_dir.mkdir(parents=True)
    a_file = mod_a_dir / "r6" / "scripts" / "shared.reds"
    a_file.parent.mkdir(parents=True)
    a_file.write_text("print('Mod A dominant')")
    (mod_a_dir / ".dmm_staged").write_text("mod_a.zip")

    db.save_local_file(game_domain, parent_1, "mod_b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod B"})
    db.save_local_file(game_domain, parent_2, "mod_a.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_2, {"name": "Mod A"})
    db.overwrites.set_mod_overwrite(
        game_domain, profile_id, dominant_mod_uid=parent_2, subordinate_mod_uid=parent_1
    )

    # Stage Mod B then Mod A
    stage_mod(mod_b_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)
    stage_mod(mod_a_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)

    dest = game_dir / "r6" / "scripts" / "shared.reds"
    assert dest.read_text() == "print('Mod A dominant')"

    # Disable Mod A
    disable_mod(
        mod_dir=mod_a_dir,
        deployment_root=game_dir,
        plugin=plugin,
        conflict_service=cs,
        game_id=game_domain,
    )
    db.update_local_file_status(game_domain, "mod_a.zip", ModStatus.DISABLED)

    # Deployed file should now exist and contain Mod B's contents!
    assert dest.exists()
    assert dest.read_text() == "print('Mod B subordinate')"

    # Disable Mod B
    disable_mod(
        mod_dir=mod_b_dir,
        deployment_root=game_dir,
        plugin=plugin,
        conflict_service=cs,
        game_id=game_domain,
    )
    db.update_local_file_status(game_domain, "mod_b.zip", ModStatus.DISABLED)

    # Deployed file should now be removed completely
    assert not dest.exists()


def test_fallback_redeployment_graceful_when_provider_file_missing(fallback_env):
    """When a fallback provider's file is missing on disk, disable_mod falls back to undeploying."""
    env = fallback_env
    db: DatabaseManager = env["db"]
    parent_1 = _mod_identity(db, env["game_domain"], "202")
    parent_2 = _mod_identity(db, env["game_domain"], "201")
    cs: ConflictService = env["cs"]
    game_domain = env["game_domain"]
    game_dir = env["game_dir"]
    staging_root = env["staging_root"]
    plugin = env["plugin"]
    profile_id = env["profile_id"]

    # Mod B (subordinate)
    mod_b_dir = staging_root / f"ModB_{parent_1}"
    mod_b_dir.mkdir(parents=True)
    b_file = mod_b_dir / "data" / "shared.dat"
    b_file.parent.mkdir(parents=True)
    b_file.write_text("Mod B subordinate content")
    (mod_b_dir / ".dmm_staged").write_text("mod_b.zip")

    # Mod A (dominant)
    mod_a_dir = staging_root / f"ModA_{parent_2}"
    mod_a_dir.mkdir(parents=True)
    a_file = mod_a_dir / "data" / "shared.dat"
    a_file.parent.mkdir(parents=True)
    a_file.write_text("Mod A dominant content")
    (mod_a_dir / ".dmm_staged").write_text("mod_a.zip")

    db.save_local_file(game_domain, parent_1, "mod_b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod B"})
    db.save_local_file(game_domain, parent_2, "mod_a.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_2, {"name": "Mod A"})
    db.overwrites.set_mod_overwrite(
        game_domain, profile_id, dominant_mod_uid=parent_2, subordinate_mod_uid=parent_1
    )

    stage_mod(mod_b_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)
    stage_mod(mod_a_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)

    dest = game_dir / "data" / "shared.dat"
    assert dest.exists()
    assert dest.read_text() == "Mod A dominant content"

    # Simulate Mod B's staging file being deleted / unlinked on disk
    b_file.unlink()

    # Disabling Mod A should not crash with FileNotFoundError; it should remove dest
    disable_mod(
        mod_dir=mod_a_dir,
        deployment_root=game_dir,
        plugin=plugin,
        conflict_service=cs,
        game_id=game_domain,
    )
    assert not dest.exists()


def test_disable_mod_with_redeploy_fallbacks_false(fallback_env):
    """When redeploy_fallbacks is False, disable_mod does not attempt fallback redeployment."""
    env = fallback_env
    db: DatabaseManager = env["db"]
    parent_1 = _mod_identity(db, env["game_domain"], "302")
    parent_2 = _mod_identity(db, env["game_domain"], "301")
    cs: ConflictService = env["cs"]
    game_domain = env["game_domain"]
    game_dir = env["game_dir"]
    staging_root = env["staging_root"]
    plugin = env["plugin"]
    profile_id = env["profile_id"]

    mod_b_dir = staging_root / f"ModB_{parent_1}"
    mod_b_dir.mkdir(parents=True)
    b_file = mod_b_dir / "data" / "shared.dat"
    b_file.parent.mkdir(parents=True)
    b_file.write_text("Mod B subordinate content")
    (mod_b_dir / ".dmm_staged").write_text("mod_b.zip")

    mod_a_dir = staging_root / f"ModA_{parent_2}"
    mod_a_dir.mkdir(parents=True)
    a_file = mod_a_dir / "data" / "shared.dat"
    a_file.parent.mkdir(parents=True)
    a_file.write_text("Mod A dominant content")
    (mod_a_dir / ".dmm_staged").write_text("mod_a.zip")

    db.save_local_file(game_domain, parent_1, "mod_b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod B"})
    db.save_local_file(game_domain, parent_2, "mod_a.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_2, {"name": "Mod A"})
    db.overwrites.set_mod_overwrite(
        game_domain, profile_id, dominant_mod_uid=parent_2, subordinate_mod_uid=parent_1
    )

    stage_mod(mod_b_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)
    stage_mod(mod_a_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)

    dest = game_dir / "data" / "shared.dat"
    assert dest.exists()
    assert dest.read_text() == "Mod A dominant content"

    disable_mod(
        mod_dir=mod_a_dir,
        deployment_root=game_dir,
        plugin=plugin,
        conflict_service=cs,
        game_id=game_domain,
        redeploy_fallbacks=False,
    )
    assert not dest.exists()


def test_apply_conflict_resolution_updates_manifests_and_overridden_by(fallback_env):
    """Applying conflict resolution writes overridden_by to subordinate manifest."""
    env = fallback_env
    db: DatabaseManager = env["db"]
    parent_1 = _mod_identity(db, env["game_domain"], "102")
    parent_2 = _mod_identity(db, env["game_domain"], "101")
    cs: ConflictService = env["cs"]
    game_domain = env["game_domain"]
    game_dir = env["game_dir"]
    staging_root = env["staging_root"]
    plugin = env["plugin"]
    profile_id = env["profile_id"]

    # Mod B (subordinate)
    mod_b_dir = staging_root / f"ModB_{parent_1}"
    mod_b_dir.mkdir(parents=True)
    b_file = mod_b_dir / "r6" / "scripts" / "shared.reds"
    b_file.parent.mkdir(parents=True)
    b_file.write_text("print('Mod B')")
    (mod_b_dir / ".dmm_staged").write_text("mod_b.zip")

    # Mod A (dominant)
    mod_a_dir = staging_root / f"ModA_{parent_2}"
    mod_a_dir.mkdir(parents=True)
    a_file = mod_a_dir / "r6" / "scripts" / "shared.reds"
    a_file.parent.mkdir(parents=True)
    a_file.write_text("print('Mod A dominant')")
    (mod_a_dir / ".dmm_staged").write_text("mod_a.zip")

    db.save_local_file(game_domain, parent_1, "mod_b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_1, {"name": "Mod B"})
    db.save_local_file(game_domain, parent_2, "mod_a.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata(game_domain, parent_2, {"name": "Mod A"})

    # Stage both initially
    stage_mod(mod_b_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)
    stage_mod(mod_a_dir, game_dir, plugin=plugin, conflict_service=cs, game_id=game_domain)

    # Apply conflict resolution: Mod A (101) wins over Mod B (102)
    stage_map = {parent_2: mod_a_dir, parent_1: mod_b_dir}
    cs.apply_conflict_resolution(
        game_id=game_domain,
        profile_id=profile_id,
        dominant_id=parent_2,
        competing_selectors=[parent_2, parent_1],
        stage_dir_getter=lambda mid: stage_map.get(mid),
    )

    # 1. Verify deployed file matches dominant Mod A
    dest = game_dir / "r6" / "scripts" / "shared.reds"
    assert dest.exists()
    assert dest.read_text() == "print('Mod A dominant')"

    # 2. Verify subordinate manifest has strategy='superseded' and overridden_by='101'
    manifest_b = DeploymentManifest.load(mod_b_dir / ".dmm_manifest.json")
    assert manifest_b is not None
    assert len(manifest_b.deployed_files) == 1
    rec_b = manifest_b.deployed_files[0]
    assert rec_b.strategy == "superseded"
    assert rec_b.overridden_by == parent_2

    # 3. Verify dominant manifest has standard strategy and overridden_by=None
    manifest_a = DeploymentManifest.load(mod_a_dir / ".dmm_manifest.json")
    assert manifest_a is not None
    assert len(manifest_a.deployed_files) == 1
    rec_a = manifest_a.deployed_files[0]
    assert rec_a.strategy in ("symlink", "hardlink")
    assert rec_a.overridden_by is None

    # 4. Verify verifier returns 0 issues for subordinate mod
    issues_b = verify_mod_integrity(
        game_name=env["game_name"],
        mod_uid=parent_1,
        title="Mod B",
        file_name="mod_b.zip",
        conflict_service=cs,
    )
    assert len(issues_b) == 0

    # 5. Fault injection: delete the dominant deployed file.
    # Dominant mod must be flagged with missing_file
    dest.unlink()
    issues_a = verify_mod_integrity(
        game_name=env["game_name"],
        mod_uid=parent_2,
        title="Mod A",
        file_name="mod_a.zip",
        conflict_service=cs,
    )
    assert len(issues_a) == 1
    assert issues_a[0].issue_type in ("missing_file", "missing_symlink", "missing_hardlink")


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
