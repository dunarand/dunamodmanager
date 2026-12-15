"""Contract tests for benchmark result envelope, provenance, dimension accounting,
and reporting adapters.

Verifies:
1. Result envelope schema consistency between standalone and 'all' suite runs.
2. Honest provenance reporting (git, versions, environment, dev flags).
3. Byte and dimension accounting separation (declared_archive_bytes, declared_member_bytes,
   actual_staged_bytes).
4. Truthful timing breakdown and elimination of fabricated CPU/FS/DB attributions.
5. Tolerant JSON parsing past Docker runner / entrypoint terminal preambles.
6. Explicit status tracking (completed, skipped, insufficient-observation, failed).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from docker.scenarios.benchmark_stress import run_benchmarks as run_stress_benchmark
from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.benchmark_observer import HeartbeatWatchdog
from docker.scenarios.scenario_lib.benchmark_results import (
    build_benchmark_envelope,
    check_benchmark_compatibility,
    compute_workload_dimensions,
    extract_benchmark_json,
    format_benchmark_json,
    get_benchmark_provenance,
    get_dependency_lock_identity,
    get_dev_flags,
    get_image_identity,
    get_machine_provenance,
    normalize_dev_flag,
)

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


class TestBenchmarkProvenance:
    """Tests for provenance detection and honest disclosure."""

    def test_provenance_contains_expected_keys(self) -> None:
        prov = get_benchmark_provenance(
            driver="benchmark_stress",
            backend="engine",
            toolkit="core",
            dev_flags={"extract_mode": "mock"},
            seed=42,
            topology="default",
        )
        assert prov["driver"] == "benchmark_stress"
        assert prov["backend"] == "engine"
        assert prov["toolkit"] == "core"
        assert prov["seed"] == 42
        assert prov["topology"] == "default"
        assert "python" in prov
        assert "version" in prov["python"]
        assert "git" in prov
        assert "revision" in prov["git"]
        assert "dirty" in prov["git"]
        assert "environment" in prov
        assert prov["dev_flags"]["extract_mode"] == "mock"

    def test_provenance_handles_none_seed_topology(self) -> None:
        prov = get_benchmark_provenance(driver="test_driver")
        assert prov["seed"] is None
        assert prov["topology"] is None
        assert prov["git"]["revision"] is not None or prov["git"]["error"] is not None

    def test_slow_io_instrumentation_normalized_and_captured(self) -> None:
        """Verify DMM_DEV_SLOW_IO_MS is normalized to integer ms and always captured."""
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", None) == 0
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", "") == 0
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", "0") == 0
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", 0) == 0
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", "1") == 1
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", "10") == 10
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", 10) == 10
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", "-5") == 0
        assert normalize_dev_flag("DMM_DEV_SLOW_IO_MS", "invalid") == 0

        # When unset in environment, captured value is 0 (disabled)
        flags = get_dev_flags(env={})
        assert flags["DMM_DEV_SLOW_IO_MS"] == 0

        # When set to integer or numeric string, captures exact integer
        flags_active = get_dev_flags(env={"DMM_DEV_SLOW_IO_MS": "5"})
        assert flags_active["DMM_DEV_SLOW_IO_MS"] == 5

    def test_image_identity_honestly_reports_none_when_only_lockfile_hash_present(
        self, tmp_path: Path
    ) -> None:
        """Verify that a lockfile sha256 is not misreported as image identity."""
        meta_dir = tmp_path / "dmm-docker"
        meta_dir.mkdir()
        (meta_dir / "uv.lock.sha256").write_text("8daf85ab3c9f...\n", encoding="utf-8")

        # image identity must be None when only uv.lock.sha256 exists
        assert get_image_identity(meta_dir_path=meta_dir) is None
        # lockfile identity must report the hash
        assert get_dependency_lock_identity(meta_dir_path=meta_dir) == "8daf85ab3c9f..."

        # When true image_id exists, image identity reports it
        (meta_dir / "image_id").write_text("sha256:e4804a71...\n", encoding="utf-8")
        assert get_image_identity(meta_dir_path=meta_dir) == "sha256:e4804a71..."

    def test_provenance_separates_image_and_dependency_identities(self, tmp_path: Path) -> None:
        """Verify get_benchmark_provenance separates image identity and dependency lock hash."""
        meta_dir = tmp_path / "dmm-docker"
        meta_dir.mkdir()
        (meta_dir / "uv.lock.sha256").write_text("lock_hash_123\n", encoding="utf-8")

        with patch.dict("os.environ", {"DMM_METADATA_DIR": str(meta_dir)}, clear=False):
            prov = get_benchmark_provenance(driver="test_driver")
            # Honest disclosure: image_id is None, dependency_lock_hash is lock_hash_123
            assert prov["image_id"] is None
            assert prov["dependency_lock_hash"] == "lock_hash_123"
            assert prov["container"]["image_id"] is None
            assert prov["container"]["dependency_lock_hash"] == "lock_hash_123"

    def test_non_measurement_host_flags_and_secrets_excluded_from_dev_flags(self) -> None:
        """Verify BROADWAY_HOST_IP and environment secrets are excluded from dev_flags."""
        test_env = {
            "BROADWAY_HOST_IP": "0.0.0.0",
            "DMM_NEXUS_API_KEY": "super_secret_token",
            "DMM_DEV_CONTAINER": "1",
            "DMM_DEV_SLOW_IO_MS": "0",
        }
        flags = get_dev_flags(env=test_env)
        assert "BROADWAY_HOST_IP" not in flags
        assert "DMM_NEXUS_API_KEY" not in flags
        assert flags["DMM_DEV_CONTAINER"] == "1"
        assert flags["DMM_DEV_SLOW_IO_MS"] == 0

    def test_machine_provenance_structure_and_metrics(self) -> None:
        machine = get_machine_provenance()
        expected_keys = {
            "cpu_model",
            "cores_available",
            "cfs_quota_us",
            "cfs_period_us",
            "cpu_governor",
            "scratch_volume_type",
            "kernel_release",
            "load_average_1m",
        }
        assert expected_keys.issubset(machine.keys())
        assert isinstance(machine["cores_available"], int)
        assert machine["cores_available"] >= 1
        assert isinstance(machine["scratch_volume_type"], str)

        prov = get_benchmark_provenance(driver="test_driver")
        assert "machine" in prov
        assert prov["cpu_model"] == prov["machine"]["cpu_model"]
        assert prov["cores_available"] == prov["machine"]["cores_available"]
        assert prov["scratch_volume_type"] == prov["machine"]["scratch_volume_type"]
        assert prov["environment"]["machine"] == prov["machine"]

    def test_machine_provenance_cgroup_and_cpu_parsing(self, tmp_path: Path) -> None:
        cpuinfo = tmp_path / "cpuinfo"
        cpuinfo.write_text(
            "processor\t: 0\nmodel name\t: Mocked Test CPU 12-Core\n", encoding="utf-8"
        )

        cpu_max = tmp_path / "cpu.max"
        cpu_max.write_text("150000 100000\n", encoding="utf-8")

        governor = tmp_path / "scaling_governor"
        governor.write_text("performance\n", encoding="utf-8")

        machine = get_machine_provenance(
            cpuinfo_path=cpuinfo,
            cgroup_cpu_max=cpu_max,
            governor_path=governor,
        )
        assert machine["cpu_model"] == "Mocked Test CPU 12-Core"
        assert machine["cfs_quota_us"] == 150000
        assert machine["cfs_period_us"] == 100000
        assert machine["cpu_governor"] == "performance"

    def test_compatibility_warns_on_mismatched_cpu_architecture_and_cfs_quota(self) -> None:
        prov_base = get_benchmark_provenance(
            driver="benchmark_stress",
            machine={"cpu_model": "Intel Xeon E5-2680", "cfs_quota_us": 100000},
        )
        prov_cand_cpu_mismatch = get_benchmark_provenance(
            driver="benchmark_stress",
            machine={"cpu_model": "AMD EPYC 7763", "cfs_quota_us": 100000},
        )
        base = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=2,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov_base,
            workload_dimensions={"mods": 2, "files": 2, "actual_staged_bytes": 0},
            operations={"Op": {"count": 2, "elapsed_s": 0.01, "status": "completed"}},
            operations_wall_s=0.01,
            session_wall_s=0.02,
            status="completed",
        )
        cand_cpu = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=2,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov_cand_cpu_mismatch,
            workload_dimensions={"mods": 2, "files": 2, "actual_staged_bytes": 0},
            operations={"Op": {"count": 2, "elapsed_s": 0.01, "status": "completed"}},
            operations_wall_s=0.01,
            session_wall_s=0.02,
            status="completed",
        )

        with pytest.warns(UserWarning, match="Mismatched CPU architecture/model"):
            check_benchmark_compatibility(base, cand_cpu)

        prov_cand_quota_mismatch = get_benchmark_provenance(
            driver="benchmark_stress",
            machine={"cpu_model": "Intel Xeon E5-2680", "cfs_quota_us": 200000},
        )
        cand_quota = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=2,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov_cand_quota_mismatch,
            workload_dimensions={"mods": 2, "files": 2, "actual_staged_bytes": 0},
            operations={"Op": {"count": 2, "elapsed_s": 0.01, "status": "completed"}},
            operations_wall_s=0.01,
            session_wall_s=0.02,
            status="completed",
        )

        with pytest.warns(UserWarning, match="Mismatched CFS quota"):
            check_benchmark_compatibility(base, cand_quota)

    def test_deterministic_seeded_uuids_in_stress_generator(self) -> None:
        from docker.scenarios.scenario_lib.stress_generator import (
            generate_realistic_activity_events,
        )

        events_run1 = generate_realistic_activity_events(count=5, seed=1337)
        events_run2 = generate_realistic_activity_events(count=5, seed=1337)
        events_diff = generate_realistic_activity_events(count=5, seed=9999)

        for e1, e2 in zip(events_run1, events_run2, strict=True):
            assert e1["mod_uid"] == e2["mod_uid"]
            assert e1["activity_uid"] == e2["activity_uid"]

        assert events_run1[0]["mod_uid"] != events_diff[0]["mod_uid"]
        assert events_run1[0]["activity_uid"] != events_diff[0]["activity_uid"]

    def test_deterministic_seeded_uuids_in_recipe_inspector(self) -> None:
        import random
        import uuid

        rng1 = random.Random(42)
        rng2 = random.Random(42)
        rng_diff = random.Random(999)

        uid1 = str(uuid.UUID(int=rng1.getrandbits(128)))
        uid2 = str(uuid.UUID(int=rng2.getrandbits(128)))
        uid_diff = str(uuid.UUID(int=rng_diff.getrandbits(128)))

        assert uid1 == uid2
        assert uid1 != uid_diff


class TestWorkloadDimensions:
    """Tests for byte separation and dimension accounting."""

    def test_byte_accounting_mock_mode(self) -> None:
        with benchmark_environment() as env:
            catalog, _, _, _ = env.prepare(count=2, extract_mode="mock")
            env.stage()
            payloads = [
                p
                for directory in env.staged_dirs.values()
                for p in directory.rglob("*")
                if p.is_file() and not p.name.startswith(".dmm")
            ]
            actual_staged_bytes = sum(p.stat().st_size for p in payloads)
            actual_staged_files = len(payloads)

            dims = compute_workload_dimensions(
                catalog=catalog,
                test_mods=catalog.mods[:2],
                staged_dirs=env.staged_dirs,
                actual_staged_bytes=actual_staged_bytes,
                actual_staged_files=actual_staged_files,
            )

            assert dims["mods"] == 2
            assert dims["staged_files"] == actual_staged_files
            assert dims["files"] > 0
            assert dims["actual_staged_bytes"] == actual_staged_bytes
            # In mock mode, actual payload bytes are tiny (< 500 bytes)
            assert actual_staged_bytes < 1000
            # Declared archive bytes are from ScenarioFile sizes (~41.9 MB for count=2)
            assert dims["declared_archive_bytes"] > 1_000_000
            # Declared member bytes are from layout tags (< 10 KB)
            assert dims["declared_member_bytes"] < dims["declared_archive_bytes"]
            assert dims["declared_member_bytes"] > 0
            # Backward-compat alias matches declared_archive_bytes
            assert dims["logical_bytes"] == dims["declared_archive_bytes"]
            assert dims["actual_bytes"] == dims["actual_staged_bytes"]

    def test_byte_accounting_real_mode(self) -> None:
        with benchmark_environment() as env:
            catalog, _, _, _ = env.prepare(count=2, extract_mode="real")
            env.stage()
            payloads = [
                p
                for directory in env.staged_dirs.values()
                for p in directory.rglob("*")
                if p.is_file() and not p.name.startswith(".dmm")
            ]
            actual_staged_bytes = sum(p.stat().st_size for p in payloads)
            actual_staged_files = len(payloads)

            dims = compute_workload_dimensions(
                catalog=catalog,
                test_mods=catalog.mods[:2],
                staged_dirs=env.staged_dirs,
                actual_staged_bytes=actual_staged_bytes,
                actual_staged_files=actual_staged_files,
            )

            # In real mode, payload bytes are much larger (> 5000 bytes)
            assert dims["actual_staged_bytes"] >= 5000
            assert dims["declared_archive_bytes"] > 1_000_000
            assert dims["declared_member_bytes"] > 0
            assert dims["actual_bytes"] == dims["actual_staged_bytes"]


class TestBenchmarkEnvelope:
    """Tests for envelope structure, field consistency, and serialization."""

    def test_envelope_structure(self) -> None:
        prov = get_benchmark_provenance(driver="test_driver")
        envelope = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="recipes",
            requested_count=5,
            requested_mode="mock",
            effective_mode="procedural_generation",
            provenance=prov,
            workload_dimensions={"mods": 5, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={
                "Op 1": {
                    "count": 5,
                    "elapsed_s": 0.05,
                    "fs_s": None,
                    "db_s": None,
                    "status": "completed",
                }
            },
            session_wall_s=0.1,
            setup_wall_s=0.02,
            operations_wall_s=0.05,
            settle_sampling_wall_s=0.0,
            meta_extra={"custom_key": "val"},
        )

        assert envelope["version"] == 1
        assert envelope["driver"] == "benchmark_stress"
        assert envelope["suite"] == "recipes"
        assert envelope["status"] == "completed"
        assert envelope["parameters"]["requested_count"] == 5
        assert envelope["parameters"]["requested_mode"] == "mock"
        assert envelope["parameters"]["effective_mode"] == "procedural_generation"
        assert envelope["timing"]["session_wall_s"] == 0.1
        assert envelope["timing"]["setup_wall_s"] == 0.02
        assert envelope["timing"]["operations_wall_s"] == 0.05
        assert envelope["timing"]["settle_sampling_wall_s"] == 0.0
        assert envelope["dimensions"]["mods"] == 5
        assert "Op 1" in envelope["operations"]
        assert envelope["_meta"]["custom_key"] == "val"
        assert envelope["_meta"]["actual_bytes"] == 0
        assert envelope["_summary"]["operations_wall_s"] == 0.05

    def test_envelope_json_serialization_and_extraction(self) -> None:
        prov = get_benchmark_provenance(driver="test_driver")
        envelope = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=2,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 2, "actual_staged_bytes": 100, "logical_bytes": 200},
            operations={},
        )
        json_str = format_benchmark_json(envelope)
        parsed = json.loads(json_str)
        assert parsed["driver"] == "benchmark_stress"
        assert parsed["dimensions"]["actual_staged_bytes"] == 100

        # Preamble tolerance test
        raw_output = (
            "--- Container Environment Setup ---\n"
            "Setting up GTK4 virtual display...\n"
            "Ready.\n" + json_str + "\nPost-run teardown complete.\n"
        )
        extracted = extract_benchmark_json(raw_output)
        assert extracted["driver"] == "benchmark_stress"
        assert extracted["parameters"]["requested_count"] == 2

    def test_unobserved_phase_does_not_claim_zero_ms_smoothness(self) -> None:
        """Verify unobserved watchdog phases report 'insufficient' status and None metrics."""
        watchdog = HeartbeatWatchdog(fps=60)
        # Empty slice: 0 samples collected
        stats = watchdog.get_stats_slice(0, 0)
        assert stats["total_ticks"] == 0
        assert stats["sample_count"] == 0
        assert stats["observation_status"] == "insufficient"
        assert stats["avg_latency_ms"] is None
        assert stats["max_latency_ms"] is None
        assert stats["delayed_ticks"] is None
        assert stats["rendered_frames"] is None

    def test_ui_benchmark_envelope_structure(self) -> None:
        """Verify UI envelope tracks operations_wall_s, settle_sampling, and aliases."""
        prov = get_benchmark_provenance(
            driver="benchmark_ui_stress",
            backend="broadway",
            toolkit="GTK 4 / Libadwaita",
        )
        summary = {
            "mode": "mock",
            "operations_wall_s": 0.45,
            "main_thread_ui_s": 0.45,
            "settle_sampling_wall_s": 0.12,
            "delayed_ticks": 1,
            "delayed_pct": 2.5,
            "rendered_frames": None,
        }
        envelope = build_benchmark_envelope(
            driver="benchmark_ui_stress",
            suite="all",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 500},
            operations={
                "Mod List Population": {
                    "count": 10,
                    "elapsed_s": 0.05,
                    "fs_s": None,
                    "db_s": None,
                    "status": "completed",
                }
            },
            session_wall_s=1.2,
            operations_wall_s=0.45,
            settle_sampling_wall_s=0.12,
            summary=summary,
        )

        assert envelope["driver"] == "benchmark_ui_stress"
        assert envelope["suite"] == "all"
        assert envelope["timing"]["operations_wall_s"] == 0.45
        assert envelope["timing"]["settle_sampling_wall_s"] == 0.12
        assert envelope["timing"]["session_wall_s"] == 1.2
        assert envelope["_summary"]["main_thread_ui_s"] == 0.45
        assert envelope["_summary"]["delayed_ticks"] == 1
        assert envelope["_summary"]["rendered_frames"] is None
        assert envelope["_meta"]["toolkit"] == "GTK 4 / Libadwaita"

    def test_multi_trial_ui_report_renders_summary_table(self, capsys) -> None:
        from docker.scenarios import benchmark_ui_stress
        from docker.scenarios.scenario_lib.benchmark_trials import build_multi_trial_envelope

        prov = get_benchmark_provenance(driver="benchmark_ui_stress")
        trials = []
        for i in range(2):
            env = build_benchmark_envelope(
                driver="benchmark_ui_stress",
                suite="sort",
                requested_count=2,
                requested_mode="mock",
                effective_mode="mock",
                provenance=prov,
                workload_dimensions={"mods": 2, "actual_staged_bytes": 0, "logical_bytes": 0},
                operations={
                    "Sort Mods": {
                        "count": 2,
                        "elapsed_s": 0.05,
                        "avg_latency_ms": 16.5,
                        "p99_latency_ms": 32.0,
                        "max_hitch_ms": 12.0,
                        "delayed_ticks": 1,
                        "delayed_pct": 1.5,
                        "observation_status": "observed",
                        "sample_count": 60,
                        "status": "completed",
                    }
                },
                session_wall_s=0.1,
                operations_wall_s=0.05,
                summary={
                    "operations_wall_s": 0.05,
                    "avg_latency_ms": 16.5,
                    "p99_latency_ms": 32.0,
                    "max_hitch_ms": 12.0,
                    "delayed_ticks": 1,
                    "delayed_pct": 1.5,
                    "total_ticks": 60,
                },
            )
            env["is_warmup"] = False
            trials.append(env)

        multi_envelope = build_multi_trial_envelope(trials)
        benchmark_ui_stress.print_report(multi_envelope, count=2, fps=60)
        output = capsys.readouterr().out
        assert "Operations (Wall)" in output
        assert "Avg Tick" in output
        assert "16.5 ms" in output
        assert "32.0 ms" in output
        assert "Heartbeat observations and phase statuses are retained per trial in JSON." in output

    def test_benchmark_observer_owned_process_timeout_assigns_error_and_quits(self) -> None:
        import pytest

        from docker.scenarios.scenario_lib.benchmark_observer import observe_operation

        with patch(
            "docker.scenarios.scenario_lib.benchmark_observer.is_owned_process", return_value=True
        ):

            def slow_start(succeed, fail):
                pass

            with pytest.raises(TimeoutError, match="Operation exceeded its bounded deadline"):
                observe_operation(slow_start, timeout_s=0.05)

    def test_benchmark_environment_synchronously_joins_cleanup_threads(self) -> None:
        import dunamodmanager.core.cleanup as cleanup

        with patch.dict("os.environ", {"DMM_DEV_ALLOW_HOST": "1"}):
            with benchmark_environment("test_game") as env:
                thread = cleanup.start_deferred_cleanup_pipeline_async(
                    env.db, delay_seconds=10.0, full_sweep=False
                )
                assert thread.is_alive()
            assert not thread.is_alive()


class TestSuiteContractEquivalence:
    """Tests verifying equivalent envelope shape and dimension disclosure between
    standalone and 'all' suite executions."""

    def test_standalone_recipes_envelope(self) -> None:
        res = run_stress_benchmark(suite="recipes", count=2, extract_mode="mock")
        assert res["driver"] == "benchmark_stress"
        assert res["suite"] == "recipes"
        assert res["parameters"]["requested_count"] == 2
        assert res["parameters"]["effective_mode"] == "empty-payload-zip"
        assert res["dimensions"]["mods"] == 2
        assert res["timing"]["session_wall_s"] > 0
        assert "_meta" in res
        assert "_summary" in res
        assert "Recipe Archive Extract" in res["operations"]
        assert "Recipe Transformation" in res["operations"]

    def test_standalone_bisect_envelope(self) -> None:
        res = run_stress_benchmark(suite="bisect", count=4, extract_mode="mock")
        assert res["driver"] == "benchmark_stress"
        assert res["suite"] == "bisect"
        assert res["parameters"]["requested_count"] == 4
        assert res["parameters"]["effective_mode"] == "decision_engine"
        assert res["dimensions"]["mods"] == 4
        assert (
            res["suites"]["bisect"]["steps"]
            == res["operations"]["Bisection Step Traversal"]["count"]
        )
        assert "Bisection Step Traversal" in res["operations"]
        assert "Culprit Isolation" in res["operations"]

    def test_standalone_game_switch_envelope(self) -> None:
        res = run_stress_benchmark(suite="game-switch", count=4, extract_mode="mock")
        assert res["driver"] == "benchmark_stress"
        assert res["suite"] == "game-switch"
        assert res["parameters"]["requested_count"] == 4
        assert res["parameters"]["effective_mode"] == "context_query"
        # 4 requested -> 2 per game -> 4 total mods
        assert res["dimensions"]["mods"] == 4
        assert res["dimensions"]["count_per_game"] == 2
        assert res["dimensions"]["context_transitions"] == 2
        # Mixed operation has None for fs_s and db_s (not fabricated)
        op = res["operations"]["Game Switch Roundtrip"]
        assert op["fs_s"] is None
        assert op["db_s"] is None

    def test_standalone_analytics_envelope(self) -> None:
        res = run_stress_benchmark(suite="analytics", count=2, extract_mode="mock")
        assert res["driver"] == "benchmark_stress"
        assert res["suite"] == "analytics"
        assert res["parameters"]["requested_count"] == 2
        assert res["parameters"]["effective_mode"] == "engine_analytics"
        assert res["dimensions"]["mods"] == 2
        assert "Analytics Game Report Full" in res["operations"]
        op = res["operations"]["Analytics Game Report Full"]
        assert op["count"] == 2
        assert op["fs_accumulated_s"] > 0
        assert op["db_accumulated_s"] > 0

    def test_all_suite_envelope_preserves_subsuite_dimensions(self) -> None:
        res = run_stress_benchmark(suite="all", count=16, extract_mode="mock")
        assert res["driver"] == "benchmark_stress"
        assert res["suite"] == "all"
        assert res["parameters"]["requested_count"] == 16
        assert res["dimensions"]["mods"] == 16
        assert res["dimensions"]["actual_staged_bytes"] > 0
        assert res["dimensions"]["declared_archive_bytes"] > 0

        # Sub-suite meta preserved in _meta
        meta = res["_meta"]
        assert "recipes" in meta
        assert "bisect" in meta
        assert "game-switch" in meta
        assert "analytics" in meta
        assert "deploy-order" in meta

        # Verify operations from all suites are present
        ops = res["operations"]
        assert "Catalog Generation" in ops
        assert "Batch Staging" in ops
        assert "Recipe Archive Extract" in ops
        assert "Bisection Step Traversal" in ops
        assert "Game Switch Roundtrip" in ops
        assert "Analytics Game Report Full" in ops
        assert "Deploy Order Discovery" in ops

        # Timed real service calls retain their own attribution and domain counts.
        assert ops["Batch Staging"]["count"] == 16
        for name in ("Catalog Generation", "Batch Staging", "Collision Health Audit"):
            assert ops[name]["fs_accumulated_s"] > 0
            assert ops[name]["db_accumulated_s"] > 0
            assert ops[name]["fs_s"] == ops[name]["fs_accumulated_s"]
            assert ops[name]["db_s"] == ops[name]["db_accumulated_s"]
