"""Recipe benchmark outcomes through production extraction and deployment."""

import errno
from unittest.mock import patch

import pytest

from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.recipe_inspector import RecipeInspector
from docker.scenarios.scenario_lib.suites.recipes_engine import run_recipes_benchmark
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def mapping_spec(index, rng):
    return (
        "folder_map",
        None,
        {"Chosen": "assets"},
        ["Other/**"],
        ["Chosen/shared.bin", f"Chosen/item_{index}.bin", "Other/pruned.bin"],
    )


@pytest.mark.parametrize("mode,size", [("mock", 0), ("real", 128)])
def test_workload_reaches_engine_and_verifies_selection_and_collision(monkeypatch, mode, size):
    from dunamodmanager.core import staging

    monkeypatch.setattr(
        RecipeInspector, "_generate_calibrated_mod_spec", staticmethod(mapping_spec)
    )
    with benchmark_environment("test_game") as env:
        inspector = RecipeInspector(env.manager, env.game_id)
        with (
            patch.object(staging, "extract_archive", wraps=staging.extract_archive) as extract,
            patch(
                "dunamodmanager.core.services.mod_service.staging_enable_mod",
                wraps=staging.stage_mod,
            ) as deploy,
        ):
            result = inspector.run_stress_profile(2, mode, env)
        assert extract.call_count == deploy.call_count == 2
        assert result["real_raw_files"] == 6
        assert result["real_discarded_files"] == 2
        assert result["multi_file_resolution_hits"] == 10
        assert result["drift_applicable_count"] == result["drift_rejected_count"] == 5
        assert result["requested_payload_mode"] == mode
        for mod_id, directory in env.staged_dirs.items():
            assert (directory / "assets/shared.bin").stat().st_size == size
            assert (directory / f"assets/item_{mod_id - 1}.bin").exists()
            assert not (directory / "Other").exists()
            manifest = DeploymentManifest.load(directory / ".dmm_manifest.json")
            assert manifest.mod_uid == env.identities[mod_id]
            assert {r.rel_path for r in manifest.deployed_files} == {
                "assets/shared.bin",
                f"assets/item_{mod_id - 1}.bin",
            }
        link = env.plugin.deployment_root / "assets/shared.bin"
        assert link.is_symlink()
        assert link.resolve() == env.staged_dirs[2] / "assets/shared.bin"
        inspector.close()


def test_bulk_public_saves_share_one_transaction_and_roll_back(monkeypatch):
    monkeypatch.setattr(
        RecipeInspector, "_generate_calibrated_mod_spec", staticmethod(mapping_spec)
    )
    with benchmark_environment("test_game") as env:
        calls = []
        statements = []
        real_save = StagingRecipeService.save_recipe

        def save(service, recipe):
            with env.db.get_connection() as conn:
                conn.set_trace_callback(statements.append)
                calls.append((recipe, conn.in_transaction))
            real_save(service, recipe)

        monkeypatch.setattr(StagingRecipeService, "save_recipe", save)
        with RecipeInspector(env.manager, env.game_id) as inspector:
            inspector.run_stress_profile(3, "mock", env)
        # Mapping inputs, individual saves, bulk saves, then multi-file fixtures.
        bulk = calls[6:9]
        assert len(bulk) == 3
        assert [active for _, active in bulk] == [False, True, True]
        bulk_ids = [r.mod_uid for r, _ in bulk]
        inserts = [
            i
            for i, sql in enumerate(statements)
            if "INSERT INTO mod_staging_recipes" in sql and any(uid in sql for uid in bulk_ids)
        ]
        assert len(inserts) == 3
        assert not any(sql == "COMMIT" for sql in statements[inserts[0] : inserts[-1]])
        assert statements[inserts[-1] + 1] == "COMMIT"
        for recipe, _ in bulk:
            assert env.db.resolve_staging_recipe(env.game_id, recipe.mod_uid) is not None
        recipe = StagingRecipe(game_id=env.game_id, mod_uid=bulk_ids[0])
        with pytest.raises(OSError):
            with env.db.get_connection():
                real_save(StagingRecipeService(env.db), recipe)
                raise OSError(errno.ENOSPC, "disk full")
        assert (
            env.db.resolve_staging_recipe(env.game_id, recipe.mod_uid).recipe_type
            == bulk[0][0].recipe_type
        )


def test_deploy_failure_restores_existing_provider_and_can_retry(monkeypatch):
    from dunamodmanager.core.plugins.strategies import SymlinkStrategy

    monkeypatch.setattr(
        RecipeInspector, "_generate_calibrated_mod_spec", staticmethod(mapping_spec)
    )
    with benchmark_environment("test_game") as env:
        original = SymlinkStrategy.deploy
        failed = False

        def fail_second(self, source, destination, *args, **kwargs):
            nonlocal failed
            if "Recipe_1" in str(source) and destination.name == "item_1.bin":
                failed = True
                raise OSError(errno.ENOSPC, "disk full")
            return original(self, source, destination, *args, **kwargs)

        with RecipeInspector(env.manager, env.game_id) as inspector:
            with monkeypatch.context() as scoped:
                scoped.setattr(SymlinkStrategy, "deploy", fail_second)
                with pytest.raises(RuntimeError):
                    inspector.run_stress_profile(2, "real", env)
            assert failed
            game = env.plugin.deployment_root
            assert (game / "assets/shared.bin").resolve() == env.staged_dirs[
                1
            ] / "assets/shared.bin"
            assert not (game / "assets/item_1.bin").exists()
            assert not (env.staged_dirs[2] / ".dmm_manifest.json").exists()
            from docker.scenarios.scenario_lib.benchmark_environment import require_complete

            require_complete(
                env.manager.enable_mods_batch(
                    env.game_id, env.items, profile_id=env.profile_id, max_workers=1
                ),
                2,
            )
            assert (game / "assets/shared.bin").resolve() == env.staged_dirs[
                2
            ] / "assets/shared.bin"


def test_adapter_retains_modes_and_resolution():
    metrics = run_recipes_benchmark(2, "test_game", "real")
    assert metrics["_meta"]["effective_payload_mode"] == "bounded-synthetic-zip"
    assert metrics["Recipe Multi-File Resolution"]["resolved_hits"] == 10


def test_corrupt_archive_preserves_staging_and_environment_recovers(monkeypatch):
    from dunamodmanager.core import staging

    monkeypatch.setattr(
        RecipeInspector, "_generate_calibrated_mod_spec", staticmethod(mapping_spec)
    )
    with benchmark_environment("test_game") as env:
        with RecipeInspector(env.manager, env.game_id) as inspector:
            inspector._benchmark_realistic_deployment(1, env, "real")
        directory = env.staged_dirs[1]
        original = (directory / "assets/shared.bin").read_bytes()
        archive = env.archives[1, 1]
        archive.write_bytes(b"invalid zip archive")
        uid, title, _ = env.items[0]
        with pytest.raises(ValueError):
            staging.extract_mod_to_staging(archive, env.game_id, uid, title)
        # Extraction must fail through its archive boundary, retaining prior state.
        assert (directory / "assets/shared.bin").read_bytes() == original
        assert (directory / ".dmm_manifest.json").is_file()
        assert not list(directory.parent.glob("*.extract.*"))
        root = env.root
    assert not root.exists()


def test_calibrated_mapping_workload_covers_recipe_shapes():
    metrics = run_recipes_benchmark(100, "test_game", "real")
    assert metrics["Recipe Transformation"]["count"] == 100
    assert metrics["Recipe Multi-File Setup"]["count"] == 75
    assert metrics["Recipe Multi-File Resolution"]["resolved_hits"] == 500
    assert metrics["_meta"]["drift_applicable_count"] == 250


def test_bulk_save_failure_rolls_back_all_public_saves(monkeypatch):
    monkeypatch.setattr(
        RecipeInspector, "_generate_calibrated_mod_spec", staticmethod(mapping_spec)
    )
    with benchmark_environment("test_game") as env:
        original = StagingRecipeService.save_recipe
        calls = []

        def fail_bulk(service, recipe):
            calls.append(recipe)
            if len(calls) == 9:
                raise OSError(errno.ENOSPC, "disk full")
            original(service, recipe)

        monkeypatch.setattr(StagingRecipeService, "save_recipe", fail_bulk)
        with RecipeInspector(env.manager, env.game_id) as inspector:
            with pytest.raises(OSError) as failure:
                inspector.run_stress_profile(3, "mock", env)
        assert failure.value.errno == errno.ENOSPC
        assert len(calls[6:]) == 3
        assert all(env.db.resolve_staging_recipe(env.game_id, r.mod_uid) is None for r in calls[6:])
        assert all(
            env.db.resolve_staging_recipe(env.game_id, r.mod_uid) is not None for r in calls[:6]
        )


def test_engine_driver_dispatch_retains_recipe_mode():
    from docker.scenarios.benchmark_stress import run_benchmarks

    metrics = run_benchmarks(count=2, suite="recipes", extract_mode="mock")
    assert metrics["_meta"]["requested_payload_mode"] == "mock"
    assert metrics["_meta"]["effective_payload_mode"] == "empty-payload-zip"
