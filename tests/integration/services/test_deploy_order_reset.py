"""Public manager order resets, collision refusal, and transaction recovery."""

import errno
import json
import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.plugins import BaseGamePlugin, DeployOrderConfig, plugin_registry
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
from dunamodmanager.core.services import relink_transaction
from dunamodmanager.core.services.deploy_order_service import DeployOrderCollisionError
from dunamodmanager.core.staging import stage_mod

GAME = "test_game"
ASSETS = Path("archive/pc/mod")


@dataclass
class ResetEnvironment:
    manager: ModManager
    root: Path
    stages: list[Path]
    uids: list[str]
    profile: str

    def apply(self, shared_tiers: tuple[str, str]) -> None:
        tiers = (DeployOrderTier.HEAD, *shared_tiers)
        self.manager.apply_deploy_orders(
            GAME,
            [
                (uid, tier, i + 1, None if tier == DeployOrderTier.UNORDERED else 100 + i * 10)
                for i, (uid, tier) in enumerate(zip(self.uids, tiers, strict=True))
            ],
            profile_id=self.profile,
        )

    def snapshot(self) -> tuple:
        return (
            {
                p.relative_to(self.root).as_posix(): (
                    os.readlink(p) if p.is_symlink() else None,
                    p.read_bytes(),
                )
                for p in self.root.rglob("*")
                if p.is_symlink() or p.is_file()
            },
            [(s / ".dmm_manifest.json").read_bytes() for s in self.stages],
            self.manager.db.deploy_order.snapshot_profile_orders(GAME, self.profile),
        )


@pytest.fixture
def reset_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    staging = tmp_path / "staging"
    staging.mkdir()
    root = tmp_path / "game"
    root.mkdir()
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging)
    alternate = staging
    if getattr(request, "param", None) == "two_roots":
        monkeypatch.setattr(config, "staging_root", tmp_path / "staging_roots")
        alternate = config.staging_root / "Test Game"
    plugin = BaseGamePlugin(
        game_id=GAME,
        domain_name=GAME,
        display_name="Test Game",
        deployment_root=root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=[f"{ASSETS}/*.archive"],
            prefix_format="{index:04d}_",
        ),
    )
    plugin_registry.register(plugin)
    db = DatabaseManager(tmp_path / "test.sqlite")
    request.addfinalizer(db.close)
    profile = str(db.profiles.ensure_default_profile(GAME)["profile_id"])
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    stages, uids = [], []
    for i in range(3):
        uid = db.identities.get_or_create(
            ProviderModReference(GAME, ModSourceType.NEXUS, str(i + 1))
        ).mod_uid
        directory = (alternate if i == 2 else staging) / f"Provider_{i}_{uid}"
        source = directory / ASSETS / ("unique.archive" if i == 0 else "shared.archive")
        source.parent.mkdir(parents=True)
        source.write_text(f"payload-{i}")
        (directory / ".dmm_staged").write_text(f"provider-{i}.zip")
        db.save_local_file(GAME, uid, f"provider-{i}.zip", status=ModStatus.ENABLED)
        stage_mod(
            directory,
            root,
            plugin=plugin,
            order_index=100 + i * 10,
            tier=DeployOrderTier.HEAD,
        )
        stages.append(directory)
        uids.append(uid)
    env = ResetEnvironment(manager, root, stages, uids, profile)
    env.apply((DeployOrderTier.HEAD, DeployOrderTier.HEAD))
    return env


@pytest.mark.parametrize("rule", ["first_wins", "last_wins"])
@pytest.mark.parametrize("saved_winner", [False, True])
def test_three_provider_reset_requires_distinct_destinations(reset_env, rule, saved_winner):
    env = reset_env
    plugin_registry.get_plugin(GAME).deploy_order.rule = rule
    cs = env.manager.conflict_service
    if saved_winner:
        env.manager.db.overwrites.set_mod_overwrite(GAME, env.profile, env.uids[1], env.uids[2])
        assert cs.resolve_winner(env.uids[1:], GAME, env.profile) == env.uids[1]
    before = env.snapshot()
    assert (
        cs.resolve_order_winner(env.uids[1:], GAME, env.profile)
        == env.uids[1 if rule == "first_wins" else 2]
    )
    assert sorted(before[0]) == [
        f"{ASSETS}/0100_unique.archive",
        f"{ASSETS}/0110_shared.archive",
        f"{ASSETS}/0120_shared.archive",
    ]
    with pytest.raises(DeployOrderCollisionError) as caught:
        env.apply((DeployOrderTier.UNORDERED, DeployOrderTier.UNORDERED))
    assert caught.value.destination == env.root / ASSETS / "shared.archive"
    assert set(caught.value.competing_mod_uids) == set(env.uids[1:])
    assert env.snapshot() == before
    assert not list(env.stages[0].parent.rglob(".dmm_relink_*"))

    # The application can retry the same edits with one provider pinned. This keeps
    # both payloads deployed rather than silently selecting a physical overwrite.
    env.apply((DeployOrderTier.HEAD, DeployOrderTier.UNORDERED))
    paths = sorted(p.name for p in (env.root / ASSETS).iterdir())
    assert paths == ["0100_unique.archive", "0110_shared.archive", "shared.archive"]
    assert (env.root / ASSETS / "shared.archive").read_text() == "payload-2"
    assert cs.resolve_order_winner(env.uids[1:], GAME, env.profile) is None
    env.manager.relink_all_deploy_orders(GAME, profile_id=env.profile)
    assert sorted(p.name for p in (env.root / ASSETS).iterdir()) == paths
    if saved_winner:
        assert cs.resolve_winner(env.uids[1:], GAME, env.profile) == env.uids[1]


@pytest.mark.parametrize("entry", ["unmanaged", "unrelated_provider", "non_vacating_provider"])
def test_reset_refuses_existing_non_vacating_destination(reset_env, entry):
    env = reset_env
    destination = env.root / ASSETS / "shared.archive"
    if entry == "unmanaged":
        destination.write_text("preserve unmanaged data")
    elif entry == "unrelated_provider":
        destination.symlink_to(env.stages[0] / ASSETS / "unique.archive")
    else:
        env.apply((DeployOrderTier.UNORDERED, DeployOrderTier.HEAD))
    before = env.snapshot()
    first_tier = (
        DeployOrderTier.UNORDERED if entry == "non_vacating_provider" else DeployOrderTier.HEAD
    )
    with pytest.raises(FileExistsError):
        env.apply((first_tier, DeployOrderTier.UNORDERED))
    assert env.snapshot() == before


@pytest.mark.parametrize("reset_env", ["two_roots"], indirect=True)
@pytest.mark.parametrize("outcome", ["success", "refusal", "manifest_failure"])
def test_relink_across_staging_roots_preserves_transaction_outcomes(
    reset_env, monkeypatch, outcome
):
    env = reset_env
    assert env.stages[0].parent == env.stages[1].parent != env.stages[2].parent
    before = env.snapshot()
    if outcome == "refusal":
        with pytest.raises(DeployOrderCollisionError) as caught:
            env.manager.apply_deploy_orders(
                GAME,
                [
                    (uid, DeployOrderTier.HEAD, i + 1, 100 if i == 0 else 120)
                    for i, uid in enumerate(env.uids)
                ],
                profile_id=env.profile,
            )
        assert caught.value.destination == env.root / ASSETS / "0120_shared.archive"
        assert set(caught.value.competing_mod_uids) == set(env.uids[1:])
        assert env.snapshot() == before
    elif outcome == "manifest_failure":
        original = DeploymentManifest.save
        saves = 0

        def fail_second_save(manifest, path):
            nonlocal saves
            saves += 1
            if saves == 2:
                raise OSError(errno.ENOSPC, "injected manifest commit failure")
            return original(manifest, path)

        with monkeypatch.context() as injected:
            injected.setattr(DeploymentManifest, "save", fail_second_save)
            with pytest.raises(OSError) as caught:
                env.manager.apply_deploy_orders(
                    GAME,
                    [
                        (env.uids[0], DeployOrderTier.HEAD, 1, 105),
                        (env.uids[1], DeployOrderTier.HEAD, 2, 110),
                        (env.uids[2], DeployOrderTier.UNORDERED, 3, None),
                    ],
                    profile_id=env.profile,
                )
        assert caught.value.errno == errno.ENOSPC
        assert saves >= 2
        assert env.snapshot() == before
    else:
        env.apply((DeployOrderTier.HEAD, DeployOrderTier.UNORDERED))
        after = env.snapshot()
        expected = ["0100_unique.archive", "0110_shared.archive", "shared.archive"]
        assert set(after[0]) == {f"{ASSETS}/{name}" for name in expected}
        for i, (directory, name) in enumerate(zip(env.stages, expected, strict=True)):
            source_name = "unique.archive" if i == 0 else "shared.archive"
            destination = env.root / ASSETS / name
            assert destination.is_symlink()
            assert destination.resolve() == directory / ASSETS / source_name
            assert destination.read_text() == f"payload-{i}"
            manifest = DeploymentManifest.load(directory / ".dmm_manifest.json")
            assert manifest is not None
            assert [
                (r.rel_path, r.source_rel_path, r.strategy) for r in manifest.deployed_files
            ] == [(f"{ASSETS}/{name}", f"{ASSETS}/{source_name}", "symlink")]
            info = env.manager.db.deploy_order.get_mod_tier_info(GAME, env.profile, env.uids[i])
            if i == 2:
                assert info is None
            else:
                assert info["tier"] == DeployOrderTier.HEAD
                assert info["order_index"] == 100 + i * 10
        env.manager.relink_all_deploy_orders(GAME, profile_id=env.profile)
        assert env.snapshot() == after
    assert not list(env.stages[0].parent.rglob(".dmm_relink_*"))
    assert not list(env.stages[2].parent.rglob(".dmm_relink_*"))


@pytest.mark.parametrize("boundary", ["prepare", "place", "unlink", "manifest", "database_restore"])
def test_reset_failure_restores_prior_links_manifests_and_orders(reset_env, monkeypatch, boundary):
    env = reset_env
    before = env.snapshot()
    service = env.manager.deploy_order_service
    original_replace = os.replace
    original_unlink = Path.unlink

    def fail(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "injected reset failure")

    def replace(src, dst):
        if str(src).endswith(".dmm_new"):
            fail()
        return original_replace(src, dst)

    def unlink(path, *args, **kwargs):
        if path == env.root / ASSETS / "0120_shared.archive":
            fail()
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as injected:
        if boundary == "prepare":
            injected.setattr(service.relink_service, "_deploy_single_file", fail)
        elif boundary == "place":
            injected.setattr(os, "replace", replace)
        elif boundary == "unlink":
            injected.setattr(Path, "unlink", unlink)
        elif boundary == "manifest":
            injected.setattr(DeploymentManifest, "save", fail)
        else:
            injected.setattr(env.manager.db.deploy_order, "restore_profile_orders", fail)
        expected = DeployOrderCollisionError if boundary == "database_restore" else OSError
        with pytest.raises(expected) as caught:
            tiers = (
                (DeployOrderTier.UNORDERED, DeployOrderTier.UNORDERED)
                if boundary == "database_restore"
                else (DeployOrderTier.HEAD, DeployOrderTier.UNORDERED)
            )
            env.apply(tiers)
    if boundary == "database_restore":
        assert any("Database order rollback failed" in n for n in caught.value.__notes__)
        assert list(env.stages[0].parent.rglob(".dmm_relink_txn_*.json"))
        service.recover_game_interrupted_relinks(GAME)
    else:
        assert caught.value.errno == errno.ENOSPC
    assert env.snapshot() == before
    assert not list(env.stages[0].parent.rglob(".dmm_relink_*"))


def test_reset_failed_link_restoration_retains_recovery_material(reset_env, monkeypatch):
    env = reset_env
    before = env.snapshot()
    original_restore = relink_transaction.restore_backup_entry

    def fail_save(*_args):
        raise OSError(errno.ENOSPC, "manifest write failed")

    def restore(backup, destination):
        if destination == env.root / ASSETS / "0120_shared.archive":
            raise PermissionError(errno.EACCES, "restore denied")
        return original_restore(backup, destination)

    with monkeypatch.context() as injected:
        injected.setattr(DeploymentManifest, "save", fail_save)
        injected.setattr(relink_transaction, "restore_backup_entry", restore)
        with pytest.raises(OSError) as caught:
            env.apply((DeployOrderTier.HEAD, DeployOrderTier.UNORDERED))
    assert any("recovery material retained" in n for n in caught.value.__notes__)
    ledgers = list(env.stages[0].parent.rglob(".dmm_relink_recovery_*.json"))
    assert len(ledgers) == 1
    ledger = json.loads(ledgers[0].read_text())
    assert ledger["restoration_errors"]
    retained = ledger["retained_backups"]
    assert len(retained) == 1
    assert Path(retained[0]["backup_path"]).read_text() == "payload-2"
    assert os.readlink(retained[0]["backup_path"]) == before[0][f"{ASSETS}/0120_shared.archive"][0]
    assert env.manager.db.deploy_order.snapshot_profile_orders(GAME, env.profile) == before[2]
    assert [(s / ".dmm_manifest.json").read_bytes() for s in env.stages] == before[1]


@pytest.mark.gui
@pytest.mark.parametrize("response", ["edit", "discard"])
def test_pane_rejected_reset_can_be_corrected_or_discarded(reset_env, monkeypatch, response):
    from gi.repository import Adw

    from dunamodmanager.gui.views import deploy_order_view

    env = reset_env
    before = env.snapshot()
    dialogs = []
    original_present = Adw.AlertDialog.present

    def dispatch(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as error:
            if on_error:
                on_error(error)
            else:
                raise
        else:
            if on_success:
                on_success(result)

    def present(dialog, parent):
        dialogs.append(dialog)
        original_present(dialog, parent)

    monkeypatch.setattr(deploy_order_view, "run_in_background", dispatch)
    monkeypatch.setattr(Adw.AlertDialog, "present", present)
    window = Adw.Window()
    window.current_game = GAME
    pane = deploy_order_view.DeployOrderPane(window, env.manager)
    window.set_content(pane)
    try:
        pane.load_orders()
        assert len(pane._items) == 3
        pane._reset_orders_confirmed()
        pane._on_change_mod_tier(env.uids[0], DeployOrderTier.HEAD)
        pane._on_apply_changes()
        assert env.snapshot() == before
        assert pane._is_dirty and not pane._applying_in_progress
        assert pane.apply_btn.get_sensitive() and pane.discard_btn.get_sensitive()
        assert len(dialogs) == 1
        dialog = dialogs[0]
        assert "shared.archive" in dialog.get_body()
        assert not dialog.get_body_use_markup()
        assert dialog.get_default_response() == "edit"
        dialog.emit("response", response)
        dialog.close()
        if response == "discard":
            assert not pane._is_dirty
            assert {item["tier"] for item in pane._items} == {DeployOrderTier.HEAD}
            assert env.snapshot() == before
        else:
            assert pane._is_dirty
            pane._on_change_mod_tier(env.uids[1], DeployOrderTier.HEAD)
            pane._on_apply_changes()
            assert not pane._is_dirty and not pane._applying_in_progress
            assert len(dialogs) == 1
            assert (env.root / ASSETS / "shared.archive").read_text() == "payload-2"
            assert not (env.root / ASSETS / "0120_shared.archive").exists()
    finally:
        for dialog in dialogs:
            dialog.close()
        pane._on_destroy()
        window.destroy()
