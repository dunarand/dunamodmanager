"""Subprocess interruption (os._exit) recovery and concurrency integration tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import zipfile
from pathlib import Path
from typing import Any

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.models.enums import DeployOrderTier, ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRule,
    DeployOrderConfig,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.staging import (
    _LIFECYCLE_JOURNAL_PREFIX,
    _LIFECYCLE_JOURNAL_VERSION,
    _iter_lifecycle_journal_paths,
    _safe_journal_game_key,
    recover_all_lifecycle_journals,
    stage_mod,
)
from dunamodmanager.core.troubleshooting.persistence import (
    has_saved_troubleshooting_session,
)
from dunamodmanager.core.troubleshooting.session import TroubleshootingSessionManager
from dunamodmanager.core.utils.atomic_io import pending_backup_journal_path
from tests.test_doubles import create_synthetic_bethesda_plugin


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    """Build subprocess environment variables pointing strictly inside tmp_path."""
    env_root = tmp_path / "env"
    home_dir = env_root / "home"
    cfg_dir = env_root / "xdg_config"
    data_dir = env_root / "xdg_data"
    cache_dir = env_root / "xdg_cache"
    for directory in (home_dir, cfg_dir, data_dir, cache_dir):
        directory.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(cfg_dir),
            "XDG_DATA_HOME": str(data_dir),
            "XDG_CACHE_HOME": str(cache_dir),
        }
    )
    return env


def _run_python(
    code: str,
    *,
    env: dict[str, str],
    args: list[str] | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    """Run Python code in a fresh isolated interpreter."""
    cmd = [sys.executable, "-c", textwrap.dedent(code), *(args or [])]
    return subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _allocate_mod_uid(db: DatabaseManager, game_domain: str, provider_id: str) -> str:
    return (
        ModIdentitiesRepository(db.conn_mgr)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


def _create_staged_mod(
    db: DatabaseManager,
    staging_root: Path,
    *,
    game_domain: str,
    provider_id: str,
    title: str,
    file_name: str,
    files: dict[str, bytes],
    status: ModStatus = ModStatus.DISABLED,
) -> tuple[str, Path]:
    uid = _allocate_mod_uid(db, game_domain, provider_id)
    mod_dir = staging_root / f"{title}_{uid}"
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / ".dmm_staged").write_text(file_name, encoding="utf-8")
    for rel, content in files.items():
        target = mod_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    db.save_local_file(game_domain, uid, file_name, status=status)
    db.save_mod_metadata(game_domain, uid, {"name": title})
    db.set_active_file(game_domain, uid, title, file_name)
    return uid, mod_dir


def test_staging_lifecycle_crash_recovery_special_domain_idempotent(tmp_path: Path) -> None:
    """Abrupt exit during enable on a mixed-case game id/domain recovers cleanly."""
    game_id = "Test Game!"
    domain = "Test_Game-1"
    normalized_domain = domain.lower()
    env = _isolated_env(tmp_path)
    data_dir = tmp_path / "data_dir"
    staging_base = tmp_path / "staging"
    staging_root = staging_base / _safe_journal_game_key(game_id)
    downloads_root = tmp_path / "downloads" / _safe_journal_game_key(game_id)
    game_dir = tmp_path / "game_dir"
    for directory in (data_dir, staging_root, downloads_root, game_dir):
        directory.mkdir(parents=True, exist_ok=True)

    original_bytes = b"original_unmanaged_payload"
    target_file = game_dir / "file.dat"
    target_file.write_bytes(original_bytes)

    db_path = data_dir / "app.db"
    db = DatabaseManager(db_path)
    try:
        db.profiles.ensure_default_profile(normalized_domain)
        uid, mod_dir = _create_staged_mod(
            db,
            staging_root,
            game_domain=normalized_domain,
            provider_id="101",
            title="CrashMod",
            file_name="crash.zip",
            files={"file.dat": b"mod_replacement_payload"},
        )
    finally:
        db.close()

    crash_script = """
    import os
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.plugins.strategies import CopyStrategy

    game_id, domain, uid = sys.argv[1], sys.argv[2], sys.argv[3]
    data_dir, game_dir, staging_root, downloads_root = (Path(p) for p in sys.argv[4:8])

    config.data_dir = data_dir
    config.staging_root = staging_root.parent
    config.downloads_dir = downloads_root.parent
    config.get_game_staging_dir = lambda _g, create=True: staging_root
    config.get_game_download_dir = lambda _g, create=True: downloads_root

    plugin_registry.register(BaseGamePlugin(
        game_id=game_id,
        domain_name=domain,
        display_name=game_id,
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
    ))

    orig_deploy = CopyStrategy.deploy
    def exit_after_deploy(self, *args, **kwargs):
        orig_deploy(self, *args, **kwargs)
        os._exit(99)
    CopyStrategy.deploy = exit_after_deploy

    db = DatabaseManager(data_dir / "app.db")
    manager = ModManager(db=db)
    manager.enable_mod(game_id, uid, "CrashMod", "crash.zip")
    """
    crash_proc = _run_python(
        crash_script,
        env=env,
        args=[
            game_id,
            domain,
            uid,
            str(data_dir),
            str(game_dir),
            str(staging_root),
            str(downloads_root),
        ],
    )
    assert crash_proc.returncode == 99, crash_proc.stderr

    journal_base = data_dir / "lifecycle_journals"
    assert journal_base.is_dir()
    journal_dirs = [p for p in journal_base.iterdir() if p.is_dir()]
    assert len(journal_dirs) == 1
    journal_dir = journal_dirs[0]
    assert _iter_lifecycle_journal_paths(journal_dir)

    recover_script = """
    import json
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.staging import recover_all_lifecycle_journals

    game_id, domain = sys.argv[1], sys.argv[2]
    data_dir, game_dir, staging_root, downloads_root = (Path(p) for p in sys.argv[3:7])
    config.data_dir = data_dir
    config.staging_root = staging_root.parent
    config.downloads_dir = downloads_root.parent
    config.get_game_staging_dir = lambda _g, create=True: staging_root
    config.get_game_download_dir = lambda _g, create=True: downloads_root

    plugin_registry.register(BaseGamePlugin(
        game_id=game_id,
        domain_name=domain,
        display_name=game_id,
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
    ))

    db = DatabaseManager(data_dir / "app.db")
    try:
        first = recover_all_lifecycle_journals(db)
        second = recover_all_lifecycle_journals(db)
        status = db.get_local_file_status(domain.lower(), "crash.zip")
        print(json.dumps({"first": first, "second": second, "status": str(status)}))
    finally:
        db.close()
    """
    rec_proc = _run_python(
        recover_script,
        env=env,
        args=[
            game_id,
            domain,
            str(data_dir),
            str(game_dir),
            str(staging_root),
            str(downloads_root),
        ],
    )
    assert rec_proc.returncode == 0, rec_proc.stderr
    result = json.loads(rec_proc.stdout.strip().splitlines()[-1])

    assert result["first"] == 1
    assert result["second"] == 0
    assert target_file.read_bytes() == original_bytes
    assert not (mod_dir / ".dmm_manifest.json").exists()
    assert list(game_dir.rglob(".dmm_rollback_*")) == []
    assert list(mod_dir.rglob(".dmm_rollback_*")) == []
    assert _iter_lifecycle_journal_paths(journal_dir) == []
    assert result["status"] == ModStatus.DISABLED.value


def test_staging_lifecycle_recovery_serializes_concurrent_deployment_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker acquiring the per-game deployment lock waits for journal recovery to finish."""
    game_id = "Test Game!"
    domain = "Test_Game-1"
    data_dir = tmp_path / "data_dir"
    journal_dir = data_dir / "lifecycle_journals" / _safe_journal_game_key(game_id)
    journal_dir.mkdir(parents=True, exist_ok=True)
    (journal_dir / f"{_LIFECYCLE_JOURNAL_PREFIX}lock_check.json").write_text(
        json.dumps(
            {
                "version": _LIFECYCLE_JOURNAL_VERSION,
                "game_domain": game_id,
                "op_id": "sync-lock-check",
            }
        ),
        encoding="utf-8",
    )

    plugin = BaseGamePlugin(
        game_id=game_id,
        domain_name=domain,
        display_name=game_id,
        deployment_root=tmp_path / "game_dir",
    )
    prior_plugin = plugin_registry.find_plugin(domain)
    plugin_registry.register(plugin)
    monkeypatch.setattr(config, "data_dir", data_dir)
    db = DatabaseManager(data_dir / "app.db")
    try:
        events: list[str] = []
        recovery_entered = threading.Event()
        worker_waiting = threading.Event()
        release_recovery = threading.Event()
        worker_acquired = threading.Event()
        errors: list[BaseException] = []

        import dunamodmanager.core.staging as staging_mod

        orig_recover = staging_mod.recover_interrupted_lifecycle_journals

        def gated_recover(
            game_domain: str, *, db: Any | None = None, journal_dir: Path | None = None
        ) -> int:
            events.append("recovery_entered")
            recovery_entered.set()
            assert release_recovery.wait(timeout=10), "Timed out waiting to release recovery"
            result = orig_recover(game_domain, db=db, journal_dir=journal_dir)
            events.append("recovery_exiting")
            return result

        monkeypatch.setattr(staging_mod, "recover_interrupted_lifecycle_journals", gated_recover)

        def run_recovery() -> None:
            try:
                recover_all_lifecycle_journals(db)
            except Exception as err:
                errors.append(err)

        def run_worker() -> None:
            try:
                assert recovery_entered.wait(timeout=10), "Recovery did not enter lock"
                worker_waiting.set()
                with hold_deployment_lock(game_id, db=db):
                    events.append("worker_acquired")
                    worker_acquired.set()
            except Exception as err:
                errors.append(err)

        t_recovery = threading.Thread(target=run_recovery)
        t_worker = threading.Thread(target=run_worker)
        t_recovery.start()
        t_worker.start()

        assert worker_waiting.wait(timeout=10)
        assert not worker_acquired.is_set()
        release_recovery.set()

        t_recovery.join(timeout=10)
        t_worker.join(timeout=10)
        assert not t_recovery.is_alive()
        assert not t_worker.is_alive()
        assert errors == []
        assert events == ["recovery_entered", "recovery_exiting", "worker_acquired"]
    finally:
        db.close()
        if prior_plugin is not None:
            plugin_registry.register(prior_plugin)
        else:
            plugin_registry._plugins.pop(domain.lower(), None)


def test_relink_journal_crash_recovery_and_idempotency(tmp_path: Path) -> None:
    """Abrupt exit during relink commit replays journal on startup and repeats as a no-op."""
    env = _isolated_env(tmp_path)
    data_dir = tmp_path / "data_dir"
    staging_base = tmp_path / "staging"
    staging_root = staging_base / "test_game"
    game_dir = tmp_path / "game_dir"
    for directory in (data_dir, staging_root, game_dir):
        directory.mkdir(parents=True, exist_ok=True)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )

    db_path = data_dir / "app.db"
    db = DatabaseManager(db_path)
    try:
        db.profiles.ensure_default_profile("test_game")
        uid_a, mod_a = _create_staged_mod(
            db,
            staging_root,
            game_domain="test_game",
            provider_id="201",
            title="ModA",
            file_name="mod_a.zip",
            files={"archive/pc/mod/shared.archive": b"PAYLOAD_A"},
            status=ModStatus.ENABLED,
        )
        uid_b, mod_b = _create_staged_mod(
            db,
            staging_root,
            game_domain="test_game",
            provider_id="202",
            title="ModB",
            file_name="mod_b.zip",
            files={"archive/pc/mod/shared.archive": b"PAYLOAD_B"},
            status=ModStatus.ENABLED,
        )
        stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
        stage_mod(mod_b, game_dir, plugin=plugin, order_index=200, tier=DeployOrderTier.HEAD)
        db.deploy_order.set_mod_order(
            "test_game", "default", uid_b, 100, tier=DeployOrderTier.HEAD, tier_index=1
        )
        db.deploy_order.set_mod_order(
            "test_game", "default", uid_a, 200, tier=DeployOrderTier.HEAD, tier_index=2
        )
    finally:
        db.close()

    crash_script = """
    import os
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import (
        DeploymentManifest,
        DeploymentRule,
        DeployOrderConfig,
    )
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService

    data_dir, staging_root, game_dir = (Path(p) for p in sys.argv[1:4])
    config.data_dir = data_dir
    config.staging_root = staging_root.parent
    config.get_game_staging_dir = lambda _g, create=True: staging_root

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    plugin_registry.register(plugin)

    orig_save = DeploymentManifest.save
    state = {"saves": 0}
    def exit_after_first_manifest(self, path, *args, **kwargs):
        state["saves"] += 1
        orig_save(self, path, *args, **kwargs)
        if state["saves"] == 1:
            os._exit(99)
    DeploymentManifest.save = exit_after_first_manifest

    db = DatabaseManager(data_dir / "app.db")
    service = DeployOrderService(db)
    service.relink_all_orders("test_game", profile_id="default", plugin=plugin)
    """
    crash_proc = _run_python(
        crash_script,
        env=env,
        args=[str(data_dir), str(staging_root), str(game_dir)],
    )
    assert crash_proc.returncode == 99, crash_proc.stderr
    assert list(mod_a.glob(".dmm_relink_txn_*.json")) + list(mod_b.glob(".dmm_relink_txn_*.json"))

    recover_script = """
    import json
    import sys
    from pathlib import Path
    from dunamodmanager.core.cleanup import recover_interrupted_relink_journals
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule, DeployOrderConfig
    from dunamodmanager.core.plugins.registry import plugin_registry

    data_dir, staging_root, game_dir = (Path(p) for p in sys.argv[1:4])
    config.data_dir = data_dir
    config.staging_root = staging_root.parent
    config.get_game_staging_dir = lambda _g, create=True: staging_root

    plugin_registry.register(BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    ))

    db = DatabaseManager(data_dir / "app.db")
    try:
        first = recover_interrupted_relink_journals(db, staging_root=staging_root.parent)
        second = recover_interrupted_relink_journals(db, staging_root=staging_root.parent)
        print(json.dumps({"first": first, "second": second}))
    finally:
        db.close()
    """
    rec_proc = _run_python(
        recover_script,
        env=env,
        args=[str(data_dir), str(staging_root), str(game_dir)],
    )
    assert rec_proc.returncode == 0, rec_proc.stderr
    rec = json.loads(rec_proc.stdout.strip().splitlines()[-1])

    assert rec["first"] == 1
    assert rec["second"] == 0
    mod_out = game_dir / "archive" / "pc" / "mod"
    src_a = mod_a / "archive" / "pc" / "mod" / "shared.archive"
    src_b = mod_b / "archive" / "pc" / "mod" / "shared.archive"
    assert (mod_out / "0100_shared.archive").resolve() == src_a.resolve()
    assert (mod_out / "0200_shared.archive").resolve() == src_b.resolve()
    assert list(mod_a.glob(".dmm_relink_*")) == []
    assert list(mod_b.glob(".dmm_relink_*")) == []


def test_concurrent_relink_operations_serialize_under_deployment_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two threads running relink operations concurrently serialize without clobbering winners."""
    staging_root = tmp_path / "staging" / "test_game"
    game_dir = tmp_path / "game_dir"
    staging_root.mkdir(parents=True)
    game_dir.mkdir(parents=True)
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g, create=True: staging_root)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )
    prior_plugin = plugin_registry.find_plugin("test_game")
    plugin_registry.register(plugin)
    db = DatabaseManager(tmp_path / "concurrent_relink.db")
    try:
        db.profiles.ensure_default_profile("test_game")
        uid_a, mod_a = _create_staged_mod(
            db,
            staging_root,
            game_domain="test_game",
            provider_id="301",
            title="ModA",
            file_name="mod_a.zip",
            files={"archive/pc/mod/shared.archive": b"WINNER_A"},
            status=ModStatus.ENABLED,
        )
        uid_b, mod_b = _create_staged_mod(
            db,
            staging_root,
            game_domain="test_game",
            provider_id="302",
            title="ModB",
            file_name="mod_b.zip",
            files={"archive/pc/mod/shared.archive": b"WINNER_B"},
            status=ModStatus.ENABLED,
        )
        stage_mod(mod_a, game_dir, plugin=plugin, order_index=100, tier=DeployOrderTier.HEAD)
        stage_mod(mod_b, game_dir, plugin=plugin, order_index=200, tier=DeployOrderTier.HEAD)
        db.deploy_order.set_mod_order(
            "test_game", "default", uid_a, 100, tier=DeployOrderTier.HEAD, tier_index=1
        )
        db.deploy_order.set_mod_order(
            "test_game", "default", uid_b, 200, tier=DeployOrderTier.HEAD, tier_index=2
        )

        start_barrier = threading.Barrier(2, timeout=10)
        counter_lock = threading.Lock()
        active = 0
        max_active = 0
        errors: list[BaseException] = []

        orig_save = DeploymentManifest.save

        def tracked_save(self_m: DeploymentManifest, path: Path, *args: Any, **kwargs: Any) -> None:
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
            try:
                orig_save(self_m, path, *args, **kwargs)
            finally:
                with counter_lock:
                    active -= 1

        monkeypatch.setattr(DeploymentManifest, "save", tracked_save)

        def run_reorder(first_uid: str, second_uid: str) -> None:
            try:
                svc = DeployOrderService(db)
                start_barrier.wait()
                svc.reorder_mods(
                    "test_game",
                    [first_uid, second_uid],
                    profile_id="default",
                    auto_relink=True,
                )
            except Exception as err:
                errors.append(err)

        t1 = threading.Thread(target=run_reorder, args=(uid_a, uid_b))
        t2 = threading.Thread(target=run_reorder, args=(uid_b, uid_a))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []
        assert max_active == 1

        mod_out = game_dir / "archive" / "pc" / "mod"
        expected_src = {
            uid_a: mod_a / "archive" / "pc" / "mod" / "shared.archive",
            uid_b: mod_b / "archive" / "pc" / "mod" / "shared.archive",
        }
        rows = sorted(
            db.deploy_order.get_ordered_mods("test_game", "default"),
            key=lambda row: int(row["order_index"]),
        )
        assert len(rows) == 2
        assert sorted(p.name for p in mod_out.iterdir()) == [
            f"{int(rows[0]['order_index']):04d}_shared.archive",
            f"{int(rows[1]['order_index']):04d}_shared.archive",
        ]
        for row in rows:
            link_path = mod_out / f"{int(row['order_index']):04d}_shared.archive"
            assert link_path.is_symlink()
            assert link_path.resolve() == expected_src[str(row["mod_uid"])].resolve()
        assert list(mod_a.glob(".dmm_relink_*")) == []
        assert list(mod_b.glob(".dmm_relink_*")) == []
    finally:
        db.close()
        if prior_plugin is not None:
            plugin_registry.register(prior_plugin)
        else:
            plugin_registry._plugins.pop("test_game", None)


@pytest.mark.parametrize("retention", [1, 2])
@pytest.mark.parametrize(
    "interrupt_point",
    ["after_plugins_publish", "after_first_backup_rotation"],
)
def test_bethesda_sync_crash_recovery_preserves_backup_generations(
    tmp_path: Path,
    retention: int,
    interrupt_point: str,
) -> None:
    """Interrupted plugins.txt/loadorder.txt sync preserves backup generations and recovers."""
    env = _isolated_env(tmp_path)
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    staging_root = tmp_path / "staging"
    downloads_root = tmp_path / "downloads"
    dmm_data = tmp_path / "dmm_data"
    for directory in (data_dir, staging_root, downloads_root, dmm_data):
        directory.mkdir(parents=True, exist_ok=True)
    for fname in ("A.esp", "B.esp", "C.esp"):
        (data_dir / fname).write_bytes(b"synthetic")

    db_path = tmp_path / "state.db"
    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"

    # Seed baseline cleanly in-process before setting pre-publication backup history.
    db = DatabaseManager(db_path)
    try:
        plugin = create_synthetic_bethesda_plugin(
            game_dir,
            staging_root,
            domain_name="test_game",
            prefix_active_asterisk=True,
            sync_file_timestamps=False,
            hardcoded_masters=[],
            backup_retention=retention,
        )
        plugin.deploy_order.strategy = "plugins_txt"
        plugin.deploy_order.plugins_txt_path = str(plugins_txt)
        plugin.deploy_order.loadorder_txt_path = str(loadorder_txt)
        plugin.deploy_order.ccc_file_path = str(game_dir / "test_game.ccc")
        plugins_txt.write_text("*A.esp\r\nB.esp\r\n*C.esp\r\n", encoding="utf-8")

        from dunamodmanager.core.services.bethesda.models import BethesdaPluginHeader
        from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService

        class _Parser:
            def parse_header_with_error(
                self, path: Path, header_format: str | None = None
            ) -> tuple[BethesdaPluginHeader | None, str | None]:
                if not path.is_file():
                    return None, f"Missing: {path}"
                return (
                    BethesdaPluginHeader(
                        filename=path.name,
                        is_master=path.name.lower().endswith((".esm", ".esl")),
                        is_light=path.name.lower().endswith(".esl"),
                        is_medium=False,
                        header_flags=0,
                        masters=(),
                    ),
                    None,
                )

        svc = PluginsTxtSyncService(db=db, header_parser=_Parser())
        svc.import_from_plugins_txt(plugin)
        svc.sync_plugins_txt(plugin)
    finally:
        db.close()

    # Record old target bytes and write explicit pre-publication backup slots.
    old_plugins = plugins_txt.read_text(encoding="utf-8")
    old_loadorder = loadorder_txt.read_text(encoding="utf-8")
    for target in (plugins_txt, loadorder_txt):
        for path in list(target.parent.glob(f"{target.name}.dmm.bak*")):
            path.unlink()
    expected_pre_backups: dict[str, dict[str, str]] = {}
    for target in (plugins_txt, loadorder_txt):
        slots = {f"{target.name}.dmm.bak": f"prev_0_{target.name}\n"}
        if retention == 2:
            slots[f"{target.name}.dmm.bak.1"] = f"prev_1_{target.name}\n"
        for name, content in slots.items():
            (target.parent / name).write_text(content, encoding="utf-8")
        expected_pre_backups[target.name] = slots

    # Add a new loose plugin E.esp so sync modifies both target files.
    (data_dir / "E.esp").write_bytes(b"synthetic")

    crash_script = """
    import os
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services.bethesda import plugins_txt_service as pts_mod
    from dunamodmanager.core.services.bethesda.models import BethesdaPluginHeader
    from tests.test_doubles import create_synthetic_bethesda_plugin

    db_path = Path(sys.argv[1])
    game_dir = Path(sys.argv[2])
    staging_root = Path(sys.argv[3])
    downloads_root = Path(sys.argv[4])
    dmm_data = Path(sys.argv[5])
    retention = int(sys.argv[6])
    point = sys.argv[7]

    config.data_dir = dmm_data
    config.get_game_staging_dir = lambda _g, create=True: staging_root
    config.get_game_download_dir = lambda _g, create=True: downloads_root

    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    plugin = create_synthetic_bethesda_plugin(
        game_dir,
        staging_root,
        domain_name="test_game",
        prefix_active_asterisk=True,
        sync_file_timestamps=False,
        hardcoded_masters=[],
        backup_retention=retention,
    )
    plugin.deploy_order.strategy = "plugins_txt"
    plugin.deploy_order.plugins_txt_path = str(plugins_txt)
    plugin.deploy_order.loadorder_txt_path = str(loadorder_txt)
    plugin.deploy_order.ccc_file_path = str(game_dir / "test_game.ccc")
    plugin_registry.register(plugin)

    class _Parser:
        def parse_header_with_error(self, path, header_format=None):
            if not path.is_file():
                return None, f"Missing: {path}"
            return (
                BethesdaPluginHeader(
                    filename=path.name,
                    is_master=path.name.lower().endswith((".esm", ".esl")),
                    is_light=path.name.lower().endswith(".esl"),
                    is_medium=False,
                    header_flags=0,
                    masters=(),
                ),
                None,
            )

    if point == "after_plugins_publish":
        real_replace = os.replace
        def exit_after_plugins(src, dst):
            real_replace(src, dst)
            if Path(dst) == plugins_txt:
                os._exit(99)
        pts_mod.os.replace = exit_after_plugins
    elif point == "after_first_backup_rotation":
        real_commit = pts_mod.commit_backup_rotation
        state = {"commits": 0}
        def exit_after_first_commit(plan):
            real_commit(plan)
            state["commits"] += 1
            if state["commits"] == 1:
                os._exit(99)
        pts_mod.commit_backup_rotation = exit_after_first_commit

    db = DatabaseManager(db_path)
    svc = pts_mod.PluginsTxtSyncService(db=db, header_parser=_Parser())
    svc.sync_plugins_txt(plugin)
    """
    crash_proc = _run_python(
        crash_script,
        env=env,
        args=[
            str(db_path),
            str(game_dir),
            str(staging_root),
            str(downloads_root),
            str(dmm_data),
            str(retention),
            interrupt_point,
        ],
    )
    assert crash_proc.returncode == 99, crash_proc.stderr
    journal_path = game_dir / ".dmm_bethesda_publication_journal.json"
    assert journal_path.is_file()

    recover_script = """
    import json
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services.bethesda.models import BethesdaPluginHeader
    from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
    from dunamodmanager.core.utils.atomic_io import reconcile_file_backups
    from tests.test_doubles import create_synthetic_bethesda_plugin

    db_path = Path(sys.argv[1])
    game_dir = Path(sys.argv[2])
    staging_root = Path(sys.argv[3])
    downloads_root = Path(sys.argv[4])
    dmm_data = Path(sys.argv[5])
    retention = int(sys.argv[6])

    config.data_dir = dmm_data
    config.get_game_staging_dir = lambda _g, create=True: staging_root
    config.get_game_download_dir = lambda _g, create=True: downloads_root

    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    plugin = create_synthetic_bethesda_plugin(
        game_dir,
        staging_root,
        domain_name="test_game",
        prefix_active_asterisk=True,
        sync_file_timestamps=False,
        hardcoded_masters=[],
        backup_retention=retention,
    )
    plugin.deploy_order.strategy = "plugins_txt"
    plugin.deploy_order.plugins_txt_path = str(plugins_txt)
    plugin.deploy_order.loadorder_txt_path = str(loadorder_txt)
    plugin.deploy_order.ccc_file_path = str(game_dir / "test_game.ccc")
    plugin_registry.register(plugin)

    class _Parser:
        def parse_header_with_error(self, path, header_format=None):
            if not path.is_file():
                return None, f"Missing: {path}"
            return (
                BethesdaPluginHeader(
                    filename=path.name,
                    is_master=path.name.lower().endswith((".esm", ".esl")),
                    is_light=path.name.lower().endswith(".esl"),
                    is_medium=False,
                    header_flags=0,
                    masters=(),
                ),
                None,
            )

    db = DatabaseManager(db_path)
    try:
        svc = PluginsTxtSyncService(db=db, header_parser=_Parser())
        first = svc.reconcile_pending_operations(plugin)
        bak_first = [reconcile_file_backups(plugins_txt), reconcile_file_backups(loadorder_txt)]
        second = svc.reconcile_pending_operations(plugin)
        bak_second = [reconcile_file_backups(plugins_txt), reconcile_file_backups(loadorder_txt)]
        print(json.dumps({
            "first": first,
            "second": second,
            "bak_first": bak_first,
            "bak_second": bak_second,
        }))
    finally:
        db.close()
    """
    rec_proc = _run_python(
        recover_script,
        env=env,
        args=[
            str(db_path),
            str(game_dir),
            str(staging_root),
            str(downloads_root),
            str(dmm_data),
            str(retention),
        ],
    )
    assert rec_proc.returncode == 0, rec_proc.stderr
    rec = json.loads(rec_proc.stdout.strip().splitlines()[-1])

    assert rec["first"] is True
    assert rec["second"] is False
    assert rec["bak_second"] == [False, False]
    assert not journal_path.exists()
    assert not pending_backup_journal_path(plugins_txt).exists()
    assert not pending_backup_journal_path(loadorder_txt).exists()

    def _backups_for(target: Path) -> dict[str, str]:
        return {
            p.name: p.read_text(encoding="utf-8")
            for p in target.parent.glob(f"{target.name}.dmm.bak*")
            if not p.name.endswith(".pending.json")
        }

    if interrupt_point == "after_plugins_publish":
        assert plugins_txt.read_text(encoding="utf-8") == old_plugins
        assert loadorder_txt.read_text(encoding="utf-8") == old_loadorder
        assert _backups_for(plugins_txt) == expected_pre_backups[plugins_txt.name]
        assert _backups_for(loadorder_txt) == expected_pre_backups[loadorder_txt.name]
    else:
        assert "E.esp" in plugins_txt.read_text(encoding="utf-8")
        assert "E.esp" in loadorder_txt.read_text(encoding="utf-8")
        for target, old_content in ((plugins_txt, old_plugins), (loadorder_txt, old_loadorder)):
            expected = {f"{target.name}.dmm.bak": old_content}
            if retention == 2:
                expected[f"{target.name}.dmm.bak.1"] = f"prev_0_{target.name}\n"
            assert _backups_for(target) == expected


def test_runtime_switch_crash_recovery_preserves_unmanaged_file(tmp_path: Path) -> None:
    """Interrupted runtime switch recovers cleanly while preserving an unmanaged user file."""
    env = _isolated_env(tmp_path)
    home = Path(env["HOME"])
    steam = home / ".local/share/Steam"
    game = steam / "steamapps/common/Test Game"
    (game / "bin").mkdir(parents=True)
    (game / "bin/play").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (game / "bin/play.exe").touch()
    prefix = steam / "steamapps/compatdata/101/pfx"
    proton_data = prefix / "drive_c/users/steamuser/AppData/Local/Test Studio/Test Game"
    proton_data.mkdir(parents=True)
    native_data = home / ".local/share/Test Studio/Test Game"
    staging_root = tmp_path / "staged"
    data_dir = tmp_path / "data_dir"
    data_dir.mkdir(parents=True)

    # Install native depot initially.
    acf = steam / "steamapps" / "appmanifest_101.acf"
    acf.write_text(
        '"AppState" { "InstalledDepots" { "103" { "manifest" "1" } } }', encoding="utf-8"
    )

    plugin = BaseGamePlugin.from_dict(
        {
            "game_id": "Test Game",
            "display_name": "Test Game",
            "domain_name": "test_game",
            "deployment_root": str(game),
            "staging_root": str(staging_root),
            "steam_app_id": "101",
            "steam_native_depot": "103",
            "exe_names": ["bin/play", "bin/play.exe"],
            "target_roots": {
                "user_mods": {
                    "label": "Mod directory",
                    "native_path": "$XDG_DATA_HOME/Test Studio/Test Game/Mods",
                    "proton_target": "proton_mods",
                },
                "proton_mods": {
                    "label": "Proton mod directory",
                    "path": "%LOCALAPPDATA%/Test Studio/Test Game/Mods",
                },
            },
            "deployment_rules": [
                {"pattern": "*.pak", "strategy": "copy", "target_root": "user_mods"},
            ],
        }
    )

    db_path = data_dir / "app.db"
    db = DatabaseManager(db_path)
    try:
        db.profiles.ensure_default_profile("test_game")
        uid = _allocate_mod_uid(db, "test_game", "401")
        stage_one = staging_root / f"First_{uid}"
        stage_one.mkdir(parents=True)
        (stage_one / ".dmm_staged").write_text("first.zip", encoding="utf-8")
        (stage_one / "first.pak").write_bytes(b"first_package_bytes")
        stage_two = staging_root / f"Second_{uid}"
        stage_two.mkdir(parents=True)
        (stage_two / ".dmm_staged").write_text("second.zip", encoding="utf-8")
        (stage_two / "second.pak").write_bytes(b"second_package_bytes")

        prior = plugin_registry.find_plugin("test_game")
        plugin_registry.register(plugin)
        try:
            old_home = os.environ.get("HOME")
            old_xdg = os.environ.get("XDG_DATA_HOME")
            os.environ["HOME"] = str(home)
            os.environ.pop("XDG_DATA_HOME", None)
            try:
                stage_mod(stage_one, game, plugin)
                stage_mod(stage_two, game, plugin)
            finally:
                if old_home is not None:
                    os.environ["HOME"] = old_home
                if old_xdg is not None:
                    os.environ["XDG_DATA_HOME"] = old_xdg
        finally:
            if prior is not None:
                plugin_registry.register(prior)
            else:
                plugin_registry._plugins.pop("test_game", None)

        db.mods.save_local_file("test_game", uid, "first.zip", ModStatus.ENABLED)
        db.mods.save_local_file("test_game", uid, "second.zip", ModStatus.ENABLED)
    finally:
        db.close()

    unmanaged_path = proton_data / "Mods" / "user_notes.txt"
    unmanaged_path.parent.mkdir(parents=True, exist_ok=True)
    unmanaged_bytes = b"keep_unmanaged_user_file"
    unmanaged_path.write_bytes(unmanaged_bytes)

    # Switch Steam compat tool to Proton so sync_runtime_deployment moves native -> proton.
    vdf = steam / "config/config.vdf"
    vdf.parent.mkdir(parents=True, exist_ok=True)
    vdf.write_text(
        '"InstallConfigStore" { "Software" { "Valve" { "Steam" {'
        ' "CompatToolMapping" { "101" { "name" "proton_experimental" } }'
        " } } } }",
        encoding="utf-8",
    )

    crash_script = """
    import os
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.plugins.strategies import CopyStrategy
    from dunamodmanager.core.services.runtime_deployment import sync_runtime_deployment

    data_dir, game, staging_root = (Path(p) for p in sys.argv[1:4])
    os.environ.pop("XDG_DATA_HOME", None)
    config.data_dir = data_dir
    config.staging_root = staging_root
    config.get_game_staging_dir = lambda _g, create=True: staging_root

    plugin = BaseGamePlugin.from_dict({
        "game_id": "Test Game",
        "display_name": "Test Game",
        "domain_name": "test_game",
        "deployment_root": str(game),
        "staging_root": str(staging_root),
        "steam_app_id": "101",
        "steam_native_depot": "103",
        "exe_names": ["bin/play", "bin/play.exe"],
        "target_roots": {
            "user_mods": {
                "label": "Mod directory",
                "native_path": "$XDG_DATA_HOME/Test Studio/Test Game/Mods",
                "proton_target": "proton_mods",
            },
            "proton_mods": {
                "label": "Proton mod directory",
                "path": "%LOCALAPPDATA%/Test Studio/Test Game/Mods",
            },
        },
        "deployment_rules": [
            {"pattern": "*.pak", "strategy": "copy", "target_root": "user_mods"},
        ],
    })
    plugin_registry.register(plugin)

    orig_deploy = CopyStrategy.deploy
    def exit_after_first_copy(self, source, destination, *args, **kwargs):
        orig_deploy(self, source, destination, *args, **kwargs)
        os._exit(99)
    CopyStrategy.deploy = exit_after_first_copy

    db = DatabaseManager(data_dir / "app.db")
    sync_runtime_deployment(plugin, db)
    """
    crash_proc = _run_python(
        crash_script,
        env=env,
        args=[str(data_dir), str(game), str(staging_root)],
    )
    assert crash_proc.returncode == 99, crash_proc.stderr
    assert unmanaged_path.read_bytes() == unmanaged_bytes

    recover_script = """
    import json
    import os
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services.runtime_deployment import sync_runtime_deployment
    from dunamodmanager.core.staging import recover_all_lifecycle_journals

    data_dir, game, staging_root = (Path(p) for p in sys.argv[1:4])
    os.environ.pop("XDG_DATA_HOME", None)
    config.data_dir = data_dir
    config.staging_root = staging_root
    config.get_game_staging_dir = lambda _g, create=True: staging_root

    plugin = BaseGamePlugin.from_dict({
        "game_id": "Test Game",
        "display_name": "Test Game",
        "domain_name": "test_game",
        "deployment_root": str(game),
        "staging_root": str(staging_root),
        "steam_app_id": "101",
        "steam_native_depot": "103",
        "exe_names": ["bin/play", "bin/play.exe"],
        "target_roots": {
            "user_mods": {
                "label": "Mod directory",
                "native_path": "$XDG_DATA_HOME/Test Studio/Test Game/Mods",
                "proton_target": "proton_mods",
            },
            "proton_mods": {
                "label": "Proton mod directory",
                "path": "%LOCALAPPDATA%/Test Studio/Test Game/Mods",
            },
        },
        "deployment_rules": [
            {"pattern": "*.pak", "strategy": "copy", "target_root": "user_mods"},
        ],
    })
    plugin_registry.register(plugin)

    native_first = (
        Path(os.environ["HOME"]) / ".local/share/Test Studio/Test Game/Mods/first.pak"
    )
    proton_first = (
        Path(os.environ["HOME"])
        / ".local/share/Steam/steamapps/compatdata/101/pfx/drive_c/users/steamuser"
        / "AppData/Local/Test Studio/Test Game/Mods/first.pak"
    )
    db = DatabaseManager(data_dir / "app.db")
    try:
        recovered = recover_all_lifecycle_journals(db)
        native_first_before = native_first.exists()
        proton_first_before = proton_first.exists()
        sync_runtime_deployment(plugin, db)
        print(json.dumps({
            "recovered": recovered,
            "native_first_before": native_first_before,
            "proton_first_before": proton_first_before,
        }))
    finally:
        db.close()
    """
    rec_proc = _run_python(
        recover_script,
        env=env,
        args=[str(data_dir), str(game), str(staging_root)],
    )
    assert rec_proc.returncode == 0, rec_proc.stderr
    rec = json.loads(rec_proc.stdout.strip().splitlines()[-1])

    assert unmanaged_path.read_bytes() == unmanaged_bytes
    assert (proton_data / "Mods" / "first.pak").read_bytes() == b"first_package_bytes"
    assert (proton_data / "Mods" / "second.pak").read_bytes() == b"second_package_bytes"
    assert not (native_data / "Mods" / "first.pak").exists()
    assert not (native_data / "Mods" / "second.pak").exists()
    assert rec["recovered"] >= 1


def test_troubleshooting_restore_crash_recovery_and_idempotency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Abrupt exit mid-troubleshooting-restore keeps checkpoint and finishes cleanly on retry."""
    env = _isolated_env(tmp_path)
    config_dir = tmp_path / "config_dir"
    data_dir = tmp_path / "data_dir"
    staging_root = tmp_path / "staging"
    downloads_root = tmp_path / "downloads"
    game_dir = tmp_path / "game_dir"
    for directory in (config_dir, data_dir, staging_root, downloads_root, game_dir):
        directory.mkdir(parents=True, exist_ok=True)

    game_dl = downloads_root / "test_game"
    game_dl.mkdir(parents=True, exist_ok=True)
    for letter in ("A", "B"):
        with zipfile.ZipFile(game_dl / f"mod_{letter.lower()}.zip", "w") as zf:
            zf.writestr(f"mods/{letter}.txt", f"CONTENT_{letter}")

    monkeypatch.setattr(config, "config_dir", config_dir)
    monkeypatch.setattr(config, "data_dir", data_dir)
    monkeypatch.setattr(config, "staging_root", staging_root)
    monkeypatch.setattr(config, "downloads_dir", downloads_root)
    monkeypatch.setattr(config, "db_path", data_dir / "app.db")
    monkeypatch.setattr(
        config, "get_game_staging_dir", lambda _g, create=True: staging_root / "test_game"
    )
    monkeypatch.setattr(config, "get_game_download_dir", lambda _g, create=True: game_dl)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        domains={"nexus": "test_game", "thunderstore": None},
        deployment_rules=[DeploymentRule("**", "copy")],
    )
    prior = plugin_registry.find_plugin("test_game")
    plugin_registry.register(plugin)
    try:
        from dunamodmanager.core.manager import ModManager
        from dunamodmanager.core.troubleshooting.bisector import BisectorEngine

        with ModManager() as manager:
            manager.db.profiles.ensure_default_profile("test_game")
            uid_a = _allocate_mod_uid(manager.db, "test_game", "501")
            uid_b = _allocate_mod_uid(manager.db, "test_game", "502")
            for uid, letter in ((uid_a, "A"), (uid_b, "B")):
                manager.db.save_mod_metadata("test_game", uid, {"name": f"Mod {letter}"})
                manager.db.save_local_file(
                    "test_game", uid, f"mod_{letter.lower()}.zip", ModStatus.DOWNLOADED
                )
            manager.enable_mod("test_game", uid_a, "Mod A", file_name="mod_a.zip")
            manager.enable_mod("test_game", uid_b, "Mod B", file_name="mod_b.zip")

            session = TroubleshootingSessionManager()
            session.start_session(
                "test_game", manager, entry_step="start_bisection", capture_snapshot=False
            )
            engine = BisectorEngine(manager=manager, auto_deploy=True)
            session.run_checkpointed_bisection(
                engine,
                manager,
                "test_game",
                lambda: engine.start_bisection("test_game"),
                starting=True,
            )
            assert not (game_dir / "mods" / "A.txt").exists()
            assert not (game_dir / "mods" / "B.txt").exists()
            assert has_saved_troubleshooting_session("test_game")
    finally:
        if prior is not None:
            plugin_registry.register(prior)
        else:
            plugin_registry._plugins.pop("test_game", None)

    crash_script = """
    import os
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.troubleshooting.persistence import load_troubleshooting_session

    data_dir, staging_root, downloads_root, game_dir, config_dir = (Path(p) for p in sys.argv[1:6])
    config.config_dir = config_dir
    config.data_dir = data_dir
    config.staging_root = staging_root
    config.downloads_dir = downloads_root
    config.db_path = data_dir / "app.db"
    config.get_game_staging_dir = lambda _g, create=True: staging_root / "test_game"
    config.get_game_download_dir = lambda _g, create=True: downloads_root / "test_game"

    plugin_registry.register(BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        domains={"nexus": "test_game", "thunderstore": None},
        deployment_rules=[DeploymentRule("**", "copy")],
    ))

    with ModManager() as manager:
        real_enable_batch = manager.enable_mods_batch
        def partial_then_exit(game_name, items, **kwargs):
            first = next((it for it in items if it[2] == "mod_a.zip"), items[0])
            real_enable_batch(game_name, [first], **kwargs)
            os._exit(99)
        manager.enable_mods_batch = partial_then_exit

        loaded = load_troubleshooting_session(manager, game_id="test_game")
        assert loaded is not None
        loaded[0].restore_checkpoint(loaded[1], manager, "test_game")
    """
    crash_proc = _run_python(
        crash_script,
        env=env,
        args=[
            str(data_dir),
            str(staging_root),
            str(downloads_root),
            str(game_dir),
            str(config_dir),
        ],
    )
    assert crash_proc.returncode == 99, crash_proc.stderr

    # Surviving checkpoint remains on disk after partial restore crash.
    assert has_saved_troubleshooting_session("test_game")
    assert (game_dir / "mods" / "A.txt").read_text(encoding="utf-8") == "CONTENT_A"
    assert not (game_dir / "mods" / "B.txt").exists()

    recover_script = """
    import json
    import sys
    from pathlib import Path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.troubleshooting.persistence import (
        has_saved_troubleshooting_session,
        load_troubleshooting_session,
    )

    data_dir, staging_root, downloads_root, game_dir, config_dir = (Path(p) for p in sys.argv[1:6])
    config.config_dir = config_dir
    config.data_dir = data_dir
    config.staging_root = staging_root
    config.downloads_dir = downloads_root
    config.db_path = data_dir / "app.db"
    config.get_game_staging_dir = lambda _g, create=True: staging_root / "test_game"
    config.get_game_download_dir = lambda _g, create=True: downloads_root / "test_game"

    plugin_registry.register(BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        domains={"nexus": "test_game", "thunderstore": None},
        deployment_rules=[DeploymentRule("**", "copy")],
    ))

    with ModManager() as manager:
        had_before = has_saved_troubleshooting_session("test_game")
        loaded = load_troubleshooting_session(manager, game_id="test_game")
        assert loaded is not None
        res = loaded[0].restore_checkpoint(loaded[1], manager, "test_game")
        had_after = has_saved_troubleshooting_session("test_game")
        repeat_loaded = load_troubleshooting_session(manager, game_id="test_game")
        status_a = str(manager.db.get_local_file_status("test_game", "mod_a.zip"))
        status_b = str(manager.db.get_local_file_status("test_game", "mod_b.zip"))
        print(json.dumps({
            "had_before": had_before,
            "error_count": res.error_count,
            "had_after": had_after,
            "repeat_is_none": repeat_loaded is None,
            "status_a": status_a,
            "status_b": status_b,
        }))
    """
    rec_proc = _run_python(
        recover_script,
        env=env,
        args=[
            str(data_dir),
            str(staging_root),
            str(downloads_root),
            str(game_dir),
            str(config_dir),
        ],
    )
    assert rec_proc.returncode == 0, rec_proc.stderr
    rec = json.loads(rec_proc.stdout.strip().splitlines()[-1])

    assert rec["had_before"] is True
    assert rec["error_count"] == 0
    assert rec["had_after"] is False
    assert rec["repeat_is_none"] is True
    assert rec["status_a"] == ModStatus.ENABLED.value
    assert rec["status_b"] == ModStatus.ENABLED.value
    assert (game_dir / "mods" / "A.txt").read_text(encoding="utf-8") == "CONTENT_A"
    assert (game_dir / "mods" / "B.txt").read_text(encoding="utf-8") == "CONTENT_B"
