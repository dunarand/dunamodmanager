import errno
import hashlib
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord, DeploymentRule
from dunamodmanager.core.plugins.strategies import HardlinkStrategy, SymlinkStrategy
from dunamodmanager.core.staging import stage_mod


def _plugin() -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="**", strategy="hardlink", fallback="copy")],
    )


def test_hardlink_failure_uses_copy_and_records_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "staging" / "mod_00000000-0000-4000-8000-000000000001"
    game = tmp_path / "game"
    source.mkdir(parents=True)
    game.mkdir()
    payload = source / "asset.bin"
    payload.write_bytes(b"payload")
    real_link = os.link
    failed_link = False

    def reject_payload_link(src: Path, dst: Path) -> None:
        nonlocal failed_link
        if Path(src) == payload and Path(dst).parent == game:
            failed_link = True
            raise OSError(errno.EMLINK, "link limit")
        real_link(src, dst)

    monkeypatch.setattr(os, "link", reject_payload_link)
    stage_mod(source, game, plugin=_plugin())

    assert failed_link
    manifest = DeploymentManifest.load(source / ".dmm_manifest.json")
    assert manifest is not None
    record = manifest.deployed_files[0]
    assert record.strategy == "copy"
    assert record.sha256 == hashlib.sha256(b"payload").hexdigest()
    destination = game / "asset.bin"
    assert set(game.iterdir()) == {destination}
    assert destination.read_bytes() == b"payload"
    assert not destination.samefile(payload)


def test_case_alias_is_not_undeployed(tmp_path: Path) -> None:
    source = tmp_path / "staging" / "mod_00000000-0000-4000-8000-000000000001"
    game = tmp_path / "game"
    source.mkdir(parents=True)
    game.mkdir()
    (source / "asset.bin").write_bytes(b"new")
    DeploymentManifest(
        "00000000-0000-4000-8000-000000000001", "test.zip", [DeploymentRecord("ASSET.bin", "copy")]
    ).save(source / ".dmm_manifest.json")
    with (
        patch("dunamodmanager.core.staging.os.path.samefile", return_value=True),
        patch("dunamodmanager.core.staging._undeploy_record") as undeploy,
    ):
        stage_mod(source, game, plugin=_plugin())
    undeploy.assert_not_called()
    assert (game / "asset.bin").read_bytes() == b"new"


def test_symlinked_parent_cannot_be_cleaned_or_used(tmp_path: Path) -> None:
    root = tmp_path / "game"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "empty").mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    strategy = SymlinkStrategy()
    strategy._cleanup_empty_parents(root / "link" / "empty", root)
    assert (outside / "empty").is_dir()
    source = tmp_path / "source"
    source.write_text("content")
    with pytest.raises(ValueError):
        strategy.deploy(source, root / "link" / "new" / "file", root)
    assert not (outside / "new").exists()
    (outside / "file").write_text("keep")
    with pytest.raises(ValueError):
        strategy.undeploy(root / "link" / "file", root)
    assert (outside / "file").read_text() == "keep"


def test_lower_provider_uses_copy_after_hardlink_failure(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from dunamodmanager.core.staging import _undeploy_record, deployment_transaction

    provider = tmp_path / "provider"
    game = tmp_path / "game"
    provider.mkdir()
    game.mkdir()
    (provider / "asset.bin").write_bytes(b"lower provider")
    provider_manifest = provider / ".dmm_manifest.json"
    DeploymentManifest(
        "00000000-0000-4000-8000-000000000001",
        "test.zip",
        [DeploymentRecord("asset.bin", "superseded", overridden_by="upper")],
    ).save(provider_manifest)
    (game / "asset.bin").write_bytes(b"upper provider")
    conflicts = MagicMock()
    conflicts.get_manifest.side_effect = DeploymentManifest.load
    conflicts.get_active_providers_for_path.return_value = [
        {"id": "provider", "staging_dir": provider, "source_rel_path": "asset.bin"}
    ]
    conflicts.resolve_winner.return_value = "provider"
    with (
        deployment_transaction(),
        patch.object(HardlinkStrategy, "deploy", side_effect=OSError(errno.EMLINK, "link limit")),
    ):
        _undeploy_record(
            DeploymentRecord("asset.bin", "copy"),
            "test",
            "upper",
            {"game_root": game},
            plugin=_plugin(),
            conflict_service=conflicts,
            game_id="test_game",
        )
    assert (game / "asset.bin").read_bytes() == b"lower provider"
    saved = DeploymentManifest.load(provider_manifest)
    assert saved is not None
    assert saved.deployed_files[0].strategy == "copy"
    assert saved.deployed_files[0].sha256 == hashlib.sha256(b"lower provider").hexdigest()
    assert saved.deployed_files[0].overridden_by is None
    conflicts.invalidate_manifest.assert_called_once_with(provider_manifest)


def test_symlinked_root_is_rejected(tmp_path: Path) -> None:
    actual = tmp_path / "actual"
    actual.mkdir()
    root = tmp_path / "root"
    root.symlink_to(actual, target_is_directory=True)
    source = tmp_path / "source"
    source.write_text("content")
    with pytest.raises(ValueError):
        SymlinkStrategy().deploy(source, root / "file", root)
    assert not (actual / "file").exists()


def test_provider_manifest_and_file_roll_back_together(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from dunamodmanager.core.staging import _undeploy_record, deployment_transaction

    provider = tmp_path / "provider"
    game = tmp_path / "game"
    provider.mkdir()
    game.mkdir()
    (provider / "asset.bin").write_bytes(b"lower")
    (game / "asset.bin").write_bytes(b"upper")
    path = provider / ".dmm_manifest.json"
    DeploymentManifest(
        "00000000-0000-4000-8000-000000000001",
        "test.zip",
        [DeploymentRecord("asset.bin", "superseded", overridden_by="upper")],
    ).save(path)
    original = path.read_bytes()
    conflicts = MagicMock()
    conflicts.get_manifest.side_effect = DeploymentManifest.load
    conflicts.get_active_providers_for_path.return_value = [
        {"id": "provider", "staging_dir": provider, "source_rel_path": "asset.bin"}
    ]
    conflicts.resolve_winner.return_value = "provider"
    with pytest.raises(RuntimeError, match="later failure"), deployment_transaction():
        with patch.object(HardlinkStrategy, "deploy", side_effect=OSError(errno.EMLINK, "limit")):
            _undeploy_record(
                DeploymentRecord("asset.bin", "copy"),
                "test",
                "upper",
                {"game_root": game},
                plugin=_plugin(),
                conflict_service=conflicts,
                game_id="test_game",
            )
        raise RuntimeError("later failure")
    assert path.read_bytes() == original
    assert (game / "asset.bin").read_bytes() == b"upper"
    conflicts.clear_cache.assert_called_with(clear_manifests=True)


@pytest.mark.parametrize("old_rel", ["DATA/asset.bin", "data/ASSET.bin"])
def test_case_distinct_hardlink_is_removed(tmp_path: Path, old_rel: str) -> None:
    source = tmp_path / "staging" / "mod_00000000-0000-4000-8000-000000000001"
    game = tmp_path / "game"
    (source / "data").mkdir(parents=True)
    old = game / old_rel
    old.parent.mkdir(parents=True)
    payload = source / "data" / "asset.bin"
    payload.write_bytes(b"payload")
    old.hardlink_to(payload)
    DeploymentManifest(
        "00000000-0000-4000-8000-000000000001",
        "test.zip",
        [DeploymentRecord(old_rel, "hardlink")],
    ).save(source / ".dmm_manifest.json")
    stage_mod(source, game, plugin=_plugin())
    assert not old.exists()
    assert (game / "data" / "asset.bin").read_bytes() == b"payload"


@pytest.mark.parametrize("strategy", ["hardlink", "copy", "symlink"])
def test_unchanged_provider_manifest_is_not_rewritten(tmp_path: Path, strategy: str) -> None:
    from unittest.mock import MagicMock

    from dunamodmanager.core.staging import _undeploy_record, deployment_transaction

    provider = tmp_path / "provider"
    game = tmp_path / "game"
    provider.mkdir()
    game.mkdir()
    (provider / "asset.bin").write_bytes(b"lower")
    (game / "asset.bin").write_bytes(b"upper")
    path = provider / ".dmm_manifest.json"
    sha = hashlib.sha256(b"lower").hexdigest() if strategy == "copy" else None
    manifest = DeploymentManifest(
        "00000000-0000-4000-8000-000000000001",
        "test.zip",
        [DeploymentRecord("asset.bin", strategy, sha256=sha)],
    )
    manifest.save(path)
    before = path.stat().st_ino
    conflicts = MagicMock()
    conflicts.get_manifest.return_value = manifest
    conflicts.get_active_providers_for_path.return_value = [
        {"id": "provider", "staging_dir": provider, "source_rel_path": "asset.bin"}
    ]
    conflicts.resolve_winner.return_value = "provider"
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="**", strategy=strategy)],
    )
    with deployment_transaction():
        _undeploy_record(
            DeploymentRecord("asset.bin", "copy"),
            "test",
            "upper",
            {"game_root": game},
            plugin=plugin,
            conflict_service=conflicts,
            game_id="test_game",
        )
    if strategy == "copy":
        # Fallback copy deploys create a new destination inode, so the provider
        # manifest must be updated to bind ownership to the newly published copy.
        reloaded = DeploymentManifest.load(path)
        assert reloaded is not None
        dest_stat = (game / "asset.bin").lstat()
        rec = reloaded.deployed_files[0]
        assert rec.dest_dev == dest_stat.st_dev
        assert rec.dest_ino == dest_stat.st_ino
        assert rec.dest_size == dest_stat.st_size
        assert rec.dest_mtime_ns == dest_stat.st_mtime_ns
        conflicts.invalidate_manifest.assert_called_once()
    else:
        assert path.stat().st_ino == before
        conflicts.invalidate_manifest.assert_not_called()
    assert (game / "asset.bin").read_bytes() == b"lower"
