"""Standardized benchmark result contract, common envelope, and provenance helpers.

Defines the common telemetry envelope for standalone and all-suite benchmark runs,
accurate byte and entity accounting, and robust JSON extraction tolerant of Docker
runner and container entrypoint preambles.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import zipfile
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from docker.scenarios.scenario_lib.benchmark_phases import phase
from docker.scenarios.scenario_lib.benchmark_text import TextReport
from docker.scenarios.scenario_lib.benchmark_trials import (
    CONTAINMENT_DEV_FLAGS,
    DEV_FLAG_NAMES,
    MEASUREMENT_AFFECTING_DEV_FLAGS,
    SCHEMA_VERSION,
    IncompatibleBenchmarkError,
    check_benchmark_compatibility,
    compare_benchmark_results,
    compute_trial_statistics,
    print_comparison_report,
    require_benchmark_compatibility,
    result_validation_errors,
    run_repeated_benchmark,
    summarize_trials,
)
from dunamodmanager.core.utils.timing import TIMING_CONTRACT


def operation_volume(operation: dict[str, Any]) -> str:
    """Display varying work and non-completed phase reasons without invented counts."""
    counts = operation.get("counts_per_trial", [])
    count = operation.get("count")
    volume = str(count) if count is not None else f"{counts} per trial" if counts else "unavailable"
    status = operation.get("status", "completed")
    suffix = f" [{status}: {operation.get('reason', '')}]" if status != "completed" else ""
    return f"{volume} {operation.get('unit', '')}{suffix}"


def operation_throughput(count: int, elapsed_s: float | None) -> float | None:
    """Use the measured duration without a fictitious minimum elapsed time."""
    return count / elapsed_s if elapsed_s is not None and elapsed_s > 0 else None


def print_workload_disclosure(result: dict[str, Any]) -> None:
    """Expose effective fixtures in the text report as well as JSON."""
    report = TextReport()
    for name, workload in result.get("suites", {}).items():
        report.text(
            f"[workload] {name}: {workload.get('scope')}; "
            f"payload={workload.get('effective_payload_mode')}; "
            f"dimensions={workload.get('dimensions')}"
        )


def finalize_result(result: dict[str, Any]) -> dict[str, Any]:
    """A completed driver result requires valid operations, not only a root status."""
    errors = result_validation_errors(result)
    result["validation_errors"] = errors
    if errors and result.get("status") == "completed":
        result["status"] = "failed"
    return result


@contextmanager
def measure_environment(context: Any, timing: dict[str, Any]):
    """Time environment entry and successful cleanup around its existing ownership."""
    started = time.perf_counter()
    with context as env:
        timing["environment_setup_wall_s"] = time.perf_counter() - started
        try:
            yield env
        finally:
            cleanup_started = time.perf_counter()
    timing["environment_cleanup_wall_s"] = time.perf_counter() - cleanup_started


def stable_fingerprint(value: Any) -> str:
    """Hash explicit stable workload inputs, never runtime identities or paths."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def catalog_topology(catalog: Any) -> list[dict[str, Any]]:
    """Record member paths/content declarations and edges using catalog identities."""
    return [
        {
            "id": mod.mod_id,
            "title": mod.name,
            "author": mod.author,
            "requirements": [req.to_dict() for req in mod.get_revision("installed").requirements],
            "files": [
                {"id": f.file_id, "size": f.size_in_bytes, "layout": f.layout}
                for f in mod.get_revision("installed").files
            ],
        }
        for mod in catalog.mods
    ]


@phase("fixture.validation_and_description")
def describe_workload(env: Any, mode: str, scope: str, seed: Any = 42) -> dict[str, Any]:
    """Snapshot this environment's actual inputs/output before cleanup."""
    dimensions = compute_workload_dimensions(catalog=env.catalog, staged_dirs=env.staged_dirs)
    members = []
    for archive in env.archives.values():
        with zipfile.ZipFile(archive) as zf:
            members.extend(info for info in zf.infolist() if not info.is_dir())
    dimensions.update(
        archive_input_files=len(members),
        archive_input_member_bytes=sum(info.file_size for info in members),
        archive_file_bytes=sum(path.stat().st_size for path in env.archives.values()),
        archive_marker_files=sum(info.filename == "DMM_SCENARIO.txt" for info in members),
        archive_marker_member_bytes=sum(
            info.file_size for info in members if info.filename == "DMM_SCENARIO.txt"
        ),
    )
    return {
        "scope": scope,
        "effective_payload_mode": mode,
        "seed": seed,
        "setup_scope": "fixture preparation not separately timed here",
        "dimensions": dimensions,
        "topology_fingerprint": stable_fingerprint(
            {
                "catalog": catalog_topology(env.catalog),
                "staged_outputs": [
                    sorted(
                        (p.relative_to(directory).as_posix(), p.stat().st_size)
                        for p in directory.rglob("*")
                        if p.is_file() and not p.name.startswith(".dmm")
                    )
                    for directory in env.staged_dirs.values()
                ],
            }
        ),
    }


def combine_workloads(contexts: list[dict[str, Any]], scope: str) -> dict[str, Any]:
    """Retain context snapshots and sum additive dimensions without runtime identities."""
    keys = set().union(*(context["dimensions"] for context in contexts))
    dimensions = {}
    for key in keys:
        values = [context["dimensions"].get(key) for context in contexts]
        dimensions[key] = (
            sum(values)
            if all(isinstance(v, (int, float)) for v in values)
            else values[0]
            if all(v == values[0] for v in values)
            else None
        )
    return {
        "scope": scope,
        "effective_payload_mode": contexts[0]["effective_payload_mode"],
        "seed": [context["seed"] for context in contexts],
        "dimensions": dimensions,
        "contexts": contexts,
        "setup_wall_s": sum(context.get("setup_wall_s", 0.0) for context in contexts),
        "setup_scope": "sum of context preparation only; mounting excluded",
        "topology_fingerprint": stable_fingerprint(
            [context["topology_fingerprint"] for context in contexts]
        ),
    }


__all__ = [
    "CONTAINMENT_DEV_FLAGS",
    "DEV_FLAG_NAMES",
    "MEASUREMENT_AFFECTING_DEV_FLAGS",
    "SCHEMA_VERSION",
    "IncompatibleBenchmarkError",
    "build_benchmark_envelope",
    "check_benchmark_compatibility",
    "compare_benchmark_results",
    "compute_trial_statistics",
    "compute_workload_dimensions",
    "extract_benchmark_json",
    "format_benchmark_json",
    "get_benchmark_provenance",
    "get_dependency_lock_identity",
    "get_dev_flags",
    "get_git_provenance",
    "get_image_identity",
    "get_machine_provenance",
    "normalize_dev_flag",
    "parse_layout_member_size",
    "print_comparison_report",
    "require_benchmark_compatibility",
    "run_repeated_benchmark",
    "summarize_trials",
]


def get_git_provenance() -> tuple[str | None, bool | None]:
    """Retrieve current git revision and dirty status, or (None, None) if unavailable."""
    try:
        commit_res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
        if commit_res.returncode != 0:
            return None, None
        commit = commit_res.stdout.strip() or None

        dirty_res = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
        dirty = bool(dirty_res.stdout.strip()) if dirty_res.returncode == 0 else None
        return commit, dirty
    except Exception:
        return None, None


def get_image_identity(meta_dir_path: Path | None = None) -> str | None:
    """Retrieve actual container image identity or build identity if available.

    Checks DMM_IMAGE_ID environment variable or metadata files (image_id, build_id)
    in the metadata directory (/etc/dmm-docker or DMM_METADATA_DIR).

    Does NOT return dependency lockfile hashes, representing unavailable image
    identity honestly as None.
    """
    image_env = os.environ.get("DMM_IMAGE_ID")
    if image_env and image_env.strip():
        return image_env.strip()

    meta_dir = meta_dir_path or Path(os.environ.get("DMM_METADATA_DIR", "/etc/dmm-docker"))
    if meta_dir.is_dir():
        for filename in ("image_id", "build_id"):
            fpath = meta_dir / filename
            if fpath.is_file():
                try:
                    content = fpath.read_text(encoding="utf-8").strip()
                    if content:
                        return content.split()[0]
                except Exception:
                    pass
    return None


def get_dependency_lock_identity(meta_dir_path: Path | None = None) -> str | None:
    """Retrieve dependency lockfile hash (uv.lock.sha256) if available.

    Reads from the metadata directory (/etc/dmm-docker or DMM_METADATA_DIR).
    Represents dependency lock provenance distinct from image build identity.
    """
    meta_dir = meta_dir_path or Path(os.environ.get("DMM_METADATA_DIR", "/etc/dmm-docker"))
    if meta_dir.is_dir():
        fpath = meta_dir / "uv.lock.sha256"
        if fpath.is_file():
            try:
                content = fpath.read_text(encoding="utf-8").strip()
                if content:
                    return content.split()[0]
            except Exception:
                pass
    return None


def normalize_dev_flag(name: str, raw_value: Any) -> Any:
    """Normalize raw environment or override flag into canonical typed representation.

    Measurement-affecting numeric thresholds (such as DMM_DEV_SLOW_IO_MS and
    DMM_DEV_STRESS_MODS) are normalized to integer counts >= 0 (default 0 when
    unset, empty, or non-numeric).

    Boolean simulation and containment flags are normalized to "1" or "0".
    Non-measurement network bindings (such as BROADWAY_HOST_IP) and unrelated
    environment secrets are excluded from captured measurement settings.
    """
    if name in ("DMM_DEV_SLOW_IO_MS", "DMM_DEV_STRESS_MODS"):
        if raw_value is None:
            return 0
        if isinstance(raw_value, int):
            return max(0, raw_value)
        try:
            return max(0, int(str(raw_value).strip()))
        except ValueError, TypeError:
            return 0

    if name in (
        "DMM_DEV_CONTAINER",
        "DMM_DEV_ALLOW_HOST",
        "DMM_DEV_PLAINTEXT_KEYRING",
        "DMM_DISABLE_WEBKIT_SANDBOX",
        "DMM_DEV_FAKE_API",
        "DMM_DEV_FAKE_ARCHIVES",
        "DMM_DEV_FAKE_CONFLICTS",
        "DMM_DEV_MOCK_PROTON",
        "DMM_DEV_FAKE_TROUBLESHOOT",
    ):
        if raw_value is None:
            return "0"
        if isinstance(raw_value, bool):
            return "1" if raw_value else "0"
        s = str(raw_value).strip().lower()
        return "1" if s in ("1", "true", "yes", "on") else "0"

    return raw_value


def get_dev_flags(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Capture normalized effective measurement-affecting settings and active containment flags.

    Captures:
    1. DMM_DEV_SLOW_IO_MS: Always captured with normalized integer threshold (0 when disabled).
    2. Other measurement-affecting behavior flags (DMM_DEV_FAKE_API, DMM_DEV_FAKE_ARCHIVES,
       DMM_DEV_STRESS_MODS, DMM_DEV_FAKE_CONFLICTS, DMM_DEV_MOCK_PROTON, DMM_DEV_FAKE_TROUBLESHOOT).
    3. Active containment environment flags (DMM_DEV_CONTAINER, DMM_DEV_ALLOW_HOST,
       DMM_DEV_PLAINTEXT_KEYRING, DMM_DISABLE_WEBKIT_SANDBOX).

    Excludes non-measurement host configuration (such as BROADWAY_HOST_IP) and avoids
    sweeping unrelated environment secrets.
    """
    source_env = os.environ if env is None else env
    flags: dict[str, Any] = {}

    for name in DEV_FLAG_NAMES:
        raw_val = source_env.get(name)
        if name in MEASUREMENT_AFFECTING_DEV_FLAGS or raw_val is not None:
            flags[name] = normalize_dev_flag(name, raw_val)

    return flags


def _detect_cpu_model(cpuinfo_path: Path | str = "/proc/cpuinfo") -> str | None:
    """Read CPU model name from /proc/cpuinfo if available."""
    try:
        path = Path(cpuinfo_path)
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if ":" in line:
                    key, val = line.split(":", 1)
                    key = key.strip()
                    if key in ("model name", "Hardware", "Processor", "cpu"):
                        model = val.strip()
                        if model:
                            return model
    except Exception:
        pass
    proc = platform.processor() or platform.machine()
    return proc if proc else None


def _detect_cores_available() -> int:
    """Return available CPU cores for current process taking affinity into account."""
    if hasattr(os, "sched_getaffinity"):
        try:
            return len(os.sched_getaffinity(0))
        except Exception:
            pass
    return os.cpu_count() or 1


def _detect_cfs_quota(
    cgroup_cpu_max: Path | str = "/sys/fs/cgroup/cpu.max",
    cgroup_v1_quota: Path | str = "/sys/fs/cgroup/cpu/cpu.cfs_quota_us",
    cgroup_v1_period: Path | str = "/sys/fs/cgroup/cpu/cpu.cfs_period_us",
) -> tuple[int | str | None, int | None]:
    """Extract CFS quota and period from cgroups v2 or v1."""
    # cgroup v2
    try:
        max_path = Path(cgroup_cpu_max)
        if max_path.exists():
            parts = max_path.read_text(encoding="utf-8").strip().split()
            if parts:
                quota: int | str | None
                if parts[0] == "max":
                    quota = "max"
                elif parts[0].isdigit():
                    quota = int(parts[0])
                else:
                    quota = None
                period = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
                return quota, period
    except Exception:
        pass

    # cgroup v1 fallback
    try:
        q_path = Path(cgroup_v1_quota)
        p_path = Path(cgroup_v1_period)
        if q_path.exists() and p_path.exists():
            q_str = q_path.read_text(encoding="utf-8").strip()
            p_str = p_path.read_text(encoding="utf-8").strip()
            quota_v1 = int(q_str) if q_str.isdigit() else ("max" if q_str == "-1" else None)
            period_v1 = int(p_str) if p_str.isdigit() else None
            return quota_v1, period_v1
    except Exception:
        pass

    return None, None


def _detect_cpu_governor(
    governor_path: Path | str = "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor",
) -> str | None:
    """Read CPU scaling governor if exposed by sysfs."""
    try:
        path = Path(governor_path)
        if path.exists():
            val = path.read_text(encoding="utf-8").strip()
            if val:
                return val
    except Exception:
        pass
    return None


def _detect_scratch_volume_type(path: str = "/tmp") -> str:
    """Determine filesystem type of scratch directory (e.g. tmpfs vs overlayfs)."""
    # Exercise statvfs on target path
    try:
        os.statvfs(path)
    except Exception:
        pass

    # Check via ctypes statfs for direct filesystem magic type
    try:
        import ctypes
        import ctypes.util

        libc_name = ctypes.util.find_library("c")
        if libc_name:
            libc = ctypes.CDLL(libc_name)

            class _Statfs(ctypes.Structure):
                _fields_ = [
                    ("f_type", ctypes.c_long),
                    ("f_bsize", ctypes.c_long),
                    ("f_blocks", ctypes.c_ulong),
                    ("f_bfree", ctypes.c_ulong),
                    ("f_bavail", ctypes.c_ulong),
                    ("f_files", ctypes.c_ulong),
                    ("f_ffree", ctypes.c_ulong),
                    ("f_fsid", ctypes.c_int * 2),
                    ("f_namelen", ctypes.c_long),
                    ("f_frsize", ctypes.c_long),
                    ("f_flags", ctypes.c_long),
                    ("f_spare", ctypes.c_long * 4),
                ]

            buf = _Statfs()
            if libc.statfs(path.encode("utf-8"), ctypes.byref(buf)) == 0:
                magic_map = {
                    0x01021994: "tmpfs",
                    0x794C7630: "overlayfs",
                    0xEF53: "ext4",
                    0x58465342: "xfs",
                    0x9123683E: "btrfs",
                    0x6969: "nfs",
                }
                if buf.f_type in magic_map:
                    return magic_map[buf.f_type]
    except Exception:
        pass

    # Fallback: inspect /proc/mounts
    try:
        target = Path(path).resolve()
        mounts = Path("/proc/mounts")
        if mounts.exists():
            best_len = -1
            best_fstype = "unknown"
            for line in mounts.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 3:
                    mp = parts[1]
                    fstype = parts[2]
                    try:
                        mp_path = Path(mp).resolve()
                        if target == mp_path or target.is_relative_to(mp_path):
                            if len(mp) > best_len:
                                best_len = len(mp)
                                best_fstype = fstype
                    except Exception:
                        pass
            if best_len != -1:
                return best_fstype
    except Exception:
        pass

    return "unknown"


def get_machine_provenance(
    scratch_dir: str | None = None,
    cpuinfo_path: Path | str = "/proc/cpuinfo",
    cgroup_cpu_max: Path | str = "/sys/fs/cgroup/cpu.max",
    governor_path: Path | str = "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor",
) -> dict[str, Any]:
    """Capture host / container machine and hardware provenance metrics."""
    import tempfile

    scratch_dir = scratch_dir or tempfile.gettempdir()
    quota, period = _detect_cfs_quota(cgroup_cpu_max=cgroup_cpu_max)
    load_avg = None
    if hasattr(os, "getloadavg"):
        try:
            load_avg = os.getloadavg()[0]
        except Exception:
            pass

    return {
        "cpu_model": _detect_cpu_model(cpuinfo_path=cpuinfo_path),
        "cores_available": _detect_cores_available(),
        "cfs_quota_us": quota,
        "cfs_period_us": period,
        "cpu_governor": _detect_cpu_governor(governor_path=governor_path),
        "scratch_volume_type": _detect_scratch_volume_type(scratch_dir),
        "scratch_directory": scratch_dir,
        "scratch_capacity_bytes": os.statvfs(scratch_dir).f_blocks
        * os.statvfs(scratch_dir).f_frsize,
        "kernel_release": platform.release(),
        "load_average_1m": load_avg,
    }


@phase("provenance")
def get_benchmark_provenance(
    driver: str,
    backend: str = "engine",
    toolkit: str = "core",
    renderer: str | None = None,
    toolkit_version: str | None = None,
    dev_flags: dict[str, Any] | None = None,
    seed: int | list[int] | dict[str, Any] | None = None,
    topology_fingerprint: str | None = None,
    topology: str | None = None,
    machine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct benchmark runtime provenance, stating unavailable fields honestly."""
    git_commit, git_dirty = get_git_provenance()
    image_id = get_image_identity()
    dependency_lock_hash = get_dependency_lock_identity()
    flags = dict(get_dev_flags())
    if dev_flags:
        for k, v in dev_flags.items():
            flags[k] = normalize_dev_flag(k, v)

    machine_prov = dict(get_machine_provenance())
    if machine:
        machine_prov.update(machine)

    topo = topology_fingerprint or topology
    return {
        "driver": driver,
        "backend": backend,
        "subsystem_timing": TIMING_CONTRACT if driver == "benchmark_stress" else "unmeasured",
        "toolkit": toolkit,
        "renderer": renderer if toolkit != "core" else "not-applicable",
        "toolkit_version": toolkit_version if toolkit != "core" else "not-applicable",
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "git": {
            "revision": git_commit,
            "dirty": git_dirty,
            "error": None if git_commit is not None else "git not available",
        },
        "python_version": platform.python_version(),
        "python": {
            "version": platform.python_version(),
        },
        "platform": sys.platform,
        "environment": {
            "platform": sys.platform,
            "machine": machine_prov,
        },
        "image_id": image_id,
        "dependency_lock_hash": dependency_lock_hash,
        "container": {
            "image_id": image_id,
            "dependency_lock_hash": dependency_lock_hash,
        },
        "machine": machine_prov,
        "cpu_model": machine_prov["cpu_model"],
        "cores_available": machine_prov["cores_available"],
        "cfs_quota_us": machine_prov["cfs_quota_us"],
        "cfs_period_us": machine_prov["cfs_period_us"],
        "cpu_governor": machine_prov["cpu_governor"],
        "scratch_volume_type": machine_prov["scratch_volume_type"],
        "dev_flags": flags,
        "seed": seed,
        "topology": topo,
        "topology_fingerprint": topo,
    }


def parse_layout_member_size(spec: Any) -> int:
    """Extract declared uncompressed member size from a layout specifier."""
    if not isinstance(spec, str):
        if isinstance(spec, (bytes, bytearray)):
            return len(spec)
        return 0

    if spec.startswith("<bytes:") and spec.endswith(">"):
        try:
            return int(spec[7:-1].strip())
        except ValueError:
            return 1024
    if (spec.startswith("<sparse_bytes:") or spec.startswith("<mock_bytes:")) and spec.endswith(
        ">"
    ):
        prefix_len = 14 if spec.startswith("<sparse_bytes:") else 12
        try:
            return int(spec[prefix_len:-1].strip())
        except ValueError:
            return 1024

    return len(spec.encode("utf-8"))


def compute_workload_dimensions(
    catalog: Any | None = None,
    test_mods: Sequence[Any] | None = None,
    staged_dirs: dict[int, Path] | None = None,
    actual_staged_bytes: int | None = None,
    actual_staged_files: int | None = None,
    extra_counts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Separate declared archive size, declared member size, and actual staged file sizes.

    Archive size is derived from ScenarioFile.size_in_bytes. Member sizes are derived
    from member layout specifications without adding archive metadata. Staged file
    size is measured via stat().st_size on disk.
    """
    mods = test_mods if test_mods is not None else (catalog.mods if catalog else [])
    measured_catalog = catalog is not None or test_mods is not None
    num_mods = len(mods) if measured_catalog else None

    total_files = 0
    total_edges = 0
    total_declared_archive_bytes = 0
    total_declared_member_bytes = 0

    for m in mods:
        rev = m.get_revision("installed") if hasattr(m, "get_revision") else None
        if rev:
            if hasattr(rev, "requirements") and rev.requirements:
                total_edges += len(rev.requirements)
            for f in getattr(rev, "files", []):
                total_declared_archive_bytes += getattr(f, "size_in_bytes", 0)
                layout = getattr(f, "layout", {})
                total_files += len(layout)
                for spec in layout.values():
                    total_declared_member_bytes += parse_layout_member_size(spec)

    if actual_staged_bytes is not None and actual_staged_files is not None:
        staged_files_count = actual_staged_files
        staged_bytes = actual_staged_bytes
    elif staged_dirs is not None:
        payloads = [
            p
            for directory in staged_dirs.values()
            for p in directory.rglob("*")
            if p.is_file() and not p.name.startswith(".dmm")
        ]
        staged_files_count = len(payloads)
        staged_bytes = sum(p.stat().st_size for p in payloads)
    else:
        staged_files_count = None
        staged_bytes = None

    markers = (
        [
            p
            for directory in staged_dirs.values()
            for p in directory.rglob("DMM_SCENARIO.txt")
            if p.is_file()
        ]
        if staged_dirs is not None
        else None
    )
    marker_bytes = sum(p.stat().st_size for p in markers) if markers is not None else None

    dims: dict[str, Any] = {
        "mods": num_mods,
        "files": total_files if measured_catalog else None,
        "edges": total_edges if measured_catalog else None,
        "staged_files": staged_files_count,
        "staged_file_policy": "includes DMM_SCENARIO.txt; excludes .dmm* bookkeeping",
        "declared_layout_files": total_files if measured_catalog else None,
        "staged_marker_files": len(markers) if markers is not None else None,
        "staged_marker_bytes": marker_bytes,
        "transformed_payload_files": staged_files_count - len(markers)
        if staged_files_count is not None and markers is not None
        else None,
        "transformed_payload_bytes": staged_bytes - marker_bytes
        if staged_bytes is not None and marker_bytes is not None
        else None,
        "bookkeeping_files": (
            sum(
                p.is_file() and p.name.startswith(".dmm")
                for directory in staged_dirs.values()
                for p in directory.rglob("*")
            )
            if staged_dirs is not None
            else None
        ),
        "declared_archive_bytes": total_declared_archive_bytes if measured_catalog else None,
        "declared_member_bytes": total_declared_member_bytes if measured_catalog else None,
        "actual_staged_bytes": staged_bytes,
        # Backward-compatibility aliases
        "actual_bytes": staged_bytes,
        "logical_bytes": total_declared_archive_bytes if measured_catalog else None,
    }
    if extra_counts:
        dims.update(extra_counts)

    return dims


def build_benchmark_envelope(
    driver: str,
    suite: str,
    requested_count: int,
    requested_mode: str,
    effective_mode: str,
    provenance: dict[str, Any],
    workload_dimensions: dict[str, Any],
    operations: dict[str, dict[str, Any]],
    session_wall_s: float | None = None,
    setup_wall_s: float | None = None,
    operations_wall_s: float | None = None,
    settle_sampling_wall_s: float | None = None,
    sub_suites: dict[str, Any] | None = None,
    summary: dict[str, Any] | None = None,
    status: str = "completed",
    meta_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct standardized result envelope for standalone and combined benchmark runs."""
    timing: dict[str, float | None] = {
        "session_wall_s": session_wall_s,
        "setup_wall_s": setup_wall_s,
        "operations_wall_s": operations_wall_s,
        "settle_sampling_wall_s": settle_sampling_wall_s,
        "cleanup_wall_s": None,
    }
    for name, operation in operations.items():
        operation.setdefault("status", "completed")
        operation.setdefault("phase", "setup" if name == "Catalog Generation" else "operation")
        if operation.get("count") is not None:
            operation.setdefault("count_semantics", "constant")

    # Common _meta dictionary ensuring backward compatibility
    meta: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "driver": driver,
        "suite": suite,
        "count": requested_count,
        "requested_count": requested_count,
        "workload_count": workload_dimensions.get("mods"),
        "trials_count": 1,
        "sample_count": (
            summary.get("total_ticks")
            if summary and summary.get("total_ticks") is not None
            else None
        ),
        "mode": requested_mode,
        "requested_payload_mode": requested_mode,
        "effective_payload_mode": effective_mode,
        "toolkit": provenance.get("toolkit", "core"),
        "backend": provenance.get("backend", "engine"),
        "files": workload_dimensions.get("files"),
        "edges": workload_dimensions.get("edges"),
        "staged_files": workload_dimensions.get("staged_files"),
        "declared_archive_bytes": workload_dimensions.get("declared_archive_bytes"),
        "declared_member_bytes": workload_dimensions.get("declared_member_bytes"),
        "actual_staged_bytes": workload_dimensions.get("actual_staged_bytes"),
        "actual_bytes": workload_dimensions.get(
            "actual_bytes", workload_dimensions.get("actual_staged_bytes")
        ),
        "logical_bytes": workload_dimensions.get(
            "logical_bytes", workload_dimensions.get("declared_archive_bytes")
        ),
        "workload_dimensions": workload_dimensions,
        "provenance": provenance,
        "timing": timing,
        "timing_contract": {
            "session_wall_s": (
                "public runner including environment/worker cleanup; excludes CLI formatting"
            ),
            "setup_wall_s": (
                "primary fixture preparation only, not total setup across suites; "
                "see per-suite setup_wall_s and setup_scope where measured"
            ),
            "operations_wall_s": (
                "sum of noncomposite operation rows excluding setup, cleanup and diagnostic probes"
            ),
            "phase_ledger": (
                "disjoint observed worker intervals; nested spans use the innermost observation; "
                "unclassified time is retained; separate from accumulated subsystem spans"
            ),
            "settle_sampling_wall_s": (
                "observer priming/settle/sampling; may overlap elapsed rows; not additive"
            ),
            "subsystem_accumulated_s": (
                "exclusive within each thread, summed across owned workers; "
                "instrumented service/API elapsed time, not device time or a wall-time partition; "
                "fs_s/db_s alias fs_accumulated_s/db_accumulated_s; unobserved scopes are null"
            ),
        },
    }
    if session_wall_s is not None:
        meta["session_wall_clock_s"] = session_wall_s
    if setup_wall_s is not None:
        meta["generation_time_s"] = setup_wall_s
    if meta_extra:
        meta.update(meta_extra)

    envelope: dict[str, Any] = {
        "version": 1,
        "schema_version": SCHEMA_VERSION,
        "driver": driver,
        "suite": suite,
        "status": status,
        "parameters": {
            "requested_count": requested_count,
            "requested_mode": requested_mode,
            "effective_mode": effective_mode,
        },
        "requested_count": requested_count,
        "requested_mode": requested_mode,
        "effective_mode": effective_mode,
        "provenance": provenance,
        "dimensions": workload_dimensions,
        "workload": {
            "requested_count": requested_count,
            "requested_mode": requested_mode,
            "effective_mode": effective_mode,
            "trials": 1,
            "dimensions": workload_dimensions,
        },
        "timing": timing,
        "operations": operations,
        "required_operations": list(operations),
        "suites": sub_suites or {},
        "_meta": meta,
        "_summary": summary
        if summary is not None
        else {
            "session_wall_s": session_wall_s,
            "operations_wall_s": operations_wall_s,
            "setup_wall_s": setup_wall_s,
            "settle_sampling_wall_s": settle_sampling_wall_s,
        },
    }

    # Include operation keys at the root for backward-compatibility with callers/tests
    for op_name, op_metrics in operations.items():
        envelope[op_name] = op_metrics

    return envelope


def extract_benchmark_json(raw: str) -> dict[str, Any]:
    """Extract and parse benchmark JSON payload from stdout, ignoring container preambles."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Empty benchmark output received")

    # Fast path: clean JSON with no preamble
    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    # Scan for outermost JSON object boundary { ... }
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace == -1 or last_brace == -1 or last_brace <= first_brace:
        raise ValueError(
            f"No JSON object found in benchmark output:\n{cleaned[:300]}"
            f"{'...' if len(cleaned) > 300 else ''}"
        )

    json_str = cleaned[first_brace : last_brace + 1]
    try:
        parsed = json.loads(json_str)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Failed to parse extracted benchmark JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError(f"Parsed JSON payload is {type(parsed).__name__}, expected object")

    return parsed


def format_benchmark_json(data: dict[str, Any], indent: int = 2) -> str:
    """Format benchmark result payload preserving raw float timing precision."""
    return json.dumps(data, indent=indent, default=str)
