"""Exercise protected-path detection and validation-before-publication wiring."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import zipfile
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "scripts/check_protected_paths.py"


@pytest.fixture
def release_workflow():
    return yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())


def test_only_release_publication_job_has_write_permissions(release_workflow):
    assert release_workflow["permissions"] == {"contents": "read"}
    jobs = release_workflow["jobs"]
    publish = jobs["build-and-release"]
    assert publish["permissions"] == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    for name, job in jobs.items():
        if name != "build-and-release":
            assert job.get("permissions", release_workflow["permissions"]) == {"contents": "read"}
    assert not any(
        step.get("uses", "").startswith("astral-sh/setup-uv@") for step in publish["steps"]
    )


@pytest.fixture
def repository(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        )

    git("init", "--initial-branch=main")
    git("config", "commit.gpgsign", "false")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (tmp_path / "file.txt").write_text("base")
    git("add", "file.txt")
    git("commit", "-m", "base")
    return tmp_path, git, git("rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize(
    "path,expected",
    [
        ("src/example.py", 0),
        ("src/dunamodmanager/translations/.metadata/sync/checkpoint.json", 1),
        ("src/dunamodmanager/configs/plugins/test_game/translations/.metadata/de-DE.json", 1),
        ("src/dunamodmanager/translations/.metadata/aliases.json", 0),
        ("src/dunamodmanager/translations/.metadata/sync/migrations.json", 0),
        ("LICENSE", 1),
        (".codex/config.toml", 1),
        (".agents/name with spaces.md", 1),
        (".agent/name\nwith-newline.md", 1),
        ("src/dunamodmanager/gui/dependency_graph/graph_assets/example.min.js", 1),
        ("src/dunamodmanager/gui/dependency_graph/graph_assets_extra/example.js", 0),
        ("src/dunamodmanager/gui/static/example.js", 0),
        (".github/workflows/example.yml", 1),
        (".github/workflows-extra/example.yml", 0),
    ],
)
def test_changed_paths_keep_whitespace_and_enforce_boundaries(repository, path, expected):
    root, git, base = repository
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("change")
    git("add", "--", path)
    git("commit", "-m", "change")
    result = subprocess.run(
        [sys.executable, str(GUARD), "--base", base], cwd=root, capture_output=True, text=True
    )
    assert result.returncode == expected, result.stderr
    if expected:
        assert repr(path) in result.stderr


def test_missing_history_is_not_a_success(repository):
    root, _, _ = repository
    result = subprocess.run(
        [sys.executable, str(GUARD), "--base", "missing-ref"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "fetch base/head history" in result.stderr


def test_release_waits_for_reusable_validation_of_event_revision():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    events = ci.get("on", ci.get(True))
    assert "workflow_call" in events
    validation = release["jobs"]["validate"]
    assert validation["uses"] == "./.github/workflows/ci.yml"
    assert set(release["jobs"]["build-and-release"]["needs"]) == {"validate", "validate-docker"}
    assert release["jobs"]["validate-docker"]["uses"] == "./.github/workflows/docker.yml"
    jobs = ci["jobs"]
    assert {
        "changes",
        "i18n",
        "wiki",
        "packaging",
        "scoped",
        "static",
        "quality",
        "ci-gate",
    } <= set(jobs)
    for history_job in ("changes", "static", "quality"):
        checkouts = [
            step
            for step in jobs[history_job]["steps"]
            if step.get("uses", "").startswith("actions/checkout@")
        ]
        assert checkouts
        assert all(step["with"]["fetch-depth"] == 0 for step in checkouts)
    for name, job in jobs.items():
        if name == "ci-gate":
            continue
        checkouts = [
            step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")
        ]
        assert checkouts, f"CI job {name!r} must check out the exact event revision"
        assert all(step["with"]["ref"] == "${{ github.sha }}" for step in checkouts)
    gate = jobs["ci-gate"]
    assert gate["if"] == "always()"
    assert set(gate["needs"]) == set(jobs) - {"ci-gate"}


def test_tooling_workflow_cancels_only_superseded_pull_requests():
    tooling = yaml.safe_load((ROOT / ".github/workflows/qa-tools.yml").read_text())
    assert tooling["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.ref || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_tooling_workflow_is_scoped_and_not_called_by_regular_ci():
    tooling = yaml.safe_load((ROOT / ".github/workflows/qa-tools.yml").read_text())
    events = tooling.get("on", tooling.get(True))
    assert "workflow_dispatch" in events
    assert "workflow_call" not in events
    for event in ("pull_request", "push"):
        patterns = events[event]["paths"]
        assert {
            "scripts/**",
            "Justfile",
            "install.sh",
            "uninstall.sh",
            "share/**",
            "packaging/**",
            "!packaging/**/*.md",
            "docs/assets/dunamodmanager.png",
            ".github/dependabot.yml",
            "src/dunamodmanager/core/services/dmm_update_service.py",
            ".github/workflows/ci.yml",
            ".github/workflows/codeql-actions.yml",
            ".github/workflows/codeql-python.yml",
            ".github/workflows/compat-matrix.yml",
            ".github/workflows/docker.yml",
            ".github/workflows/i18n-dashboard.yml",
            ".github/workflows/i18n-pr-comment.yml",
            ".github/workflows/i18n-pr-impact.yml",
            ".github/workflows/i18n-review.yml",
            ".github/workflows/i18n-sync.yml",
            ".github/workflows/issue-template.yml",
            ".github/workflows/pr-template.yml",
            ".github/workflows/pr-template-report.yml",
            ".github/workflows/qa-tools.yml",
            ".github/workflows/release.yml",
            ".github/workflows/wiki-sync.yml",
        } <= set(patterns)
        assert ".github/workflows/**" not in patterns
        assert ".github/workflows/markdown.yml" not in patterns
        assert ".github/workflows/security-audit.yml" not in patterns
        for contract in (
            "core/plugins/models.py",
            "core/models/tool_config.py",
            "core/models/enums.py",
            "core/troubleshooting/models.py",
        ):
            assert any(
                fnmatchcase(f"src/dunamodmanager/{contract}", pattern) for pattern in patterns
            )
        for implementation in (
            "core/plugins/base.py",
            "core/plugins/registry.py",
            "core/plugins/strategies.py",
            "core/plugins/overlay.py",
            "core/services/game_launcher_service.py",
        ):
            assert not any(
                fnmatchcase(f"src/dunamodmanager/{implementation}", pattern) for pattern in patterns
            )
    for path in ("ci.yml", "release.yml"):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / path).read_text())
        assert all(
            job.get("uses") != "./.github/workflows/qa-tools.yml"
            for job in workflow["jobs"].values()
        )


def apt_install_packages(steps):
    packages = set()
    for step in steps:
        for line in step.get("run", "").replace("\\\n", " ").splitlines():
            command = shlex.split(line)
            if command[:3] == ["sudo", "apt-get", "install"]:
                packages.update(arg for arg in command[3:] if not arg.startswith("-"))
    return packages


def test_tooling_workflow_provisions_just_and_runs_the_maintenance_recipe():
    workflow = yaml.safe_load((ROOT / ".github/workflows/qa-tools.yml").read_text())
    steps = workflow["jobs"]["tooling"]["steps"]
    test_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("run", "").startswith("just test-scripts ")
    )
    assert {"just", "xvfb", "libgtk-4-bin"} <= apt_install_packages(steps[:test_index])
    assert (
        steps[test_index]["run"]
        == "just test-scripts -n auto --dist worksteal --junitxml=tooling-results.xml"
    )
    upload = next(
        step
        for step in steps[test_index + 1 :]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "tooling-results.xml"


def test_docker_workflow_provisions_host_tools_for_each_qa_lane():
    workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
    jobs = workflow["jobs"]
    environment = apt_install_packages(jobs["environment"]["steps"])
    images = apt_install_packages(jobs["images"]["steps"])
    python_build = {"gcc", "pkg-config", "python3-dev", "libcairo2-dev", "libgirepository-2.0-dev"}
    assert python_build <= environment & images
    assert {
        "gir1.2-gtk-4.0",
        "gir1.2-adw-1",
        "adwaita-icon-theme",
        "hicolor-icon-theme",
        "fontconfig",
        "xvfb",
        "bubblewrap",
        "dbus-daemon",
        "shellcheck",
    } <= environment
    assert "libgtk-4-bin" in environment & images
    assert {"appstream", "desktop-file-utils"}.isdisjoint(environment | images)
    assert "shellcheck" not in images


def test_dependabot_updates_the_uv_project_at_the_repository_root():
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
    ecosystems = {
        item["package-ecosystem"] for item in config["updates"] if item["directory"] == "/"
    }
    assert "uv" in ecosystems
    assert "pip" not in ecosystems


@pytest.mark.parametrize(
    "tag,latest,heading,error",
    [
        ("v9.9.9", "1.2.3", "[1.2.3] - 2026-01-02", "does not match project version"),
        ("v1.2.3", "2.0.0", "[1.2.3] - 2026-01-02", "Latest AppStream release"),
        ("v1.2.3", "1.2.3", "[1.2.3] - Unreleased", "requires a dated section"),
        ("v1.2.3", "1.2.3", "[Unreleased]", "requires a dated section"),
        ("v1.2.3", "1.2.3", "[1.2.3] - 2026-02-30", "Invalid CHANGELOG.md release date"),
        ("v1.2.3", "1.2.3", "[1.2.3] - 2026-01-02", None),
    ],
)
def test_release_metadata_requires_aligned_versions_and_a_dated_changelog(
    tmp_path, release_workflow, tag, latest, heading, error
):
    result = extract_release_metadata(tmp_path, release_workflow, tag, latest, heading)
    output = tmp_path / "output"
    notes = tmp_path / "release_notes.md"
    if error:
        assert result.returncode != 0
        assert error in result.stderr
        assert not notes.exists()
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert notes.read_text() == "### Added\n- Release note\n"
        assert "version=1.2.3\ntag=v1.2.3\n" in output.read_text()


def extract_release_metadata(
    tmp_path,
    workflow,
    tag,
    latest,
    heading,
    classifier="5 - Production/Stable",
    release_type="stable",
):
    steps = workflow["jobs"]["build-and-release"]["steps"]
    step = next(step for step in steps if step.get("id") == "release_meta")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nversion = "1.2.3"\nclassifiers = ["Development Status :: {classifier}"]\n'
    )
    share = tmp_path / "share"
    share.mkdir()
    (share / "com.github.dunarand.dunamodmanager.metainfo.xml").write_text(
        f'<component><releases><release version="{latest}" type="{release_type}"/>'
        '<release version="1.2.3"/></releases></component>'
    )
    (tmp_path / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## {heading}\n\n### Added\n- Release note\n\n"
        "## [1.2.2] - 2025-01-01\n\n- Older note\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / step["env"]["PYTHONPATH"]),
        "GITHUB_REF_NAME": tag,
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    "classifier,release_type,stage,prerelease,latest",
    [
        ("3 - Alpha", "development", "alpha", "true", "false"),
        ("4 - Beta", "development", "beta", "true", "false"),
        ("5 - Production/Stable", "stable", "stable", "false", "true"),
    ],
)
def test_release_stage_controls_publication(
    tmp_path, release_workflow, classifier, release_type, stage, prerelease, latest
):
    result = extract_release_metadata(
        tmp_path,
        release_workflow,
        "v1.2.3",
        "1.2.3",
        "[1.2.3] - 2026-01-02",
        classifier,
        release_type,
    )
    assert result.returncode == 0, result.stderr
    metadata = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    expected_nexus_version = "1.2.3" if stage == "stable" else f"1.2.3-{stage}"
    assert metadata == {
        "version": "1.2.3",
        "tag": "v1.2.3",
        "stage": stage,
        "prerelease": prerelease,
        "latest": latest,
        "nexus_version": expected_nexus_version,
    }

    fake_gh = tmp_path / "gh"
    fake_gh.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    fake_gh.chmod(0o755)
    steps = release_workflow["jobs"]["build-and-release"]["steps"]
    publish = next(step for step in steps if step.get("name") == "Create GitHub Release")
    env = {
        **os.environ,
        "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"])),
        "GITHUB_TOKEN": "",
        "GH_TOKEN": "",
    }
    env.update(
        {
            key: metadata[value.removeprefix("${{ steps.release_meta.outputs.").removesuffix(" }}")]
            for key, value in publish["env"].items()
            if key != "GITHUB_TOKEN"
        }
    )
    result = subprocess.run(
        ["bash", "-e", "-c", publish["run"]], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    arguments = result.stdout.splitlines()
    assert arguments[:3] == ["release", "create", "v1.2.3"]
    assert "--verify-tag" in arguments
    assert f"--prerelease={prerelease}" in arguments
    assert f"--latest={latest}" in arguments
    assert f"Duna Mod Manager v1.2.3 ({stage})" in arguments
    assert "dist/appimage/release/dunamodmanager-v1.2.3-x86_64.AppImage" in arguments
    assert "dist/appimage/release/dunamodmanager-v1.2.3-x86_64.AppImage.sha256" in arguments


@pytest.mark.parametrize("failure", ["build", "checksum", None])
def test_release_appimage_build_checks_tools_and_stops_on_failure(
    tmp_path, release_workflow, failure
):
    steps = release_workflow["jobs"]["build-and-release"]["steps"]
    build_index = next(i for i, step in enumerate(steps) if "AppImage" in step.get("name", ""))
    publish_index = next(
        i for i, step in enumerate(steps) if step.get("name") == "Create GitHub Release"
    )
    assert build_index < publish_index
    tools = tmp_path / "tools"
    tools.mkdir()
    script = (
        f"#!{sys.executable}\n"
        + """
import hashlib, json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with Path('calls.jsonl').open('a') as stream:
    stream.write(json.dumps([name, *args]) + '\\n')
if name == 'curl':
    path = Path(args[args.index('-o') + 1])
    path.write_text(path.name + ('bad' if os.environ['FAILURE'] == 'checksum' else ''))
elif args[0] == 'build' or args[:2] == ['buildx', 'build']:
    if os.environ['FAILURE'] == 'build':
        raise SystemExit(19)
elif args[0] == 'run':
    image = Path('dist/appimage/release/dunamodmanager-v1.2.3-x86_64.AppImage')
    image.write_text('#!/bin/sh\\nprintf "fixture version\\\\n"\\n')
    image.chmod(0o755)
    image.with_suffix('.AppImage.sha256').write_text(
        hashlib.sha256(image.read_bytes()).hexdigest() + '  ' + image.name + '\\n'
    )
"""
    )
    for name in ("curl", "docker"):
        command = tools / name
        command.write_text(script)
        command.chmod(0o755)
    manifest = tmp_path / "packaging/appimage/tools.sha256"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        "".join(
            f"{hashlib.sha256(name.encode()).hexdigest()}  {name}\n"
            for name in ("appimagetool", "runtime")
        )
    )
    result = subprocess.run(
        ["bash", "-eu", "-c", steps[build_index]["run"]],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "FAILURE": failure or ""},
        capture_output=True,
        text=True,
        timeout=20,
    )
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    launches = [
        call
        for call in calls
        if call[:2] == ["docker", "run"] and "/src/packaging/appimage/build.sh" in call
    ]
    if failure:
        assert result.returncode != 0
        assert not launches
        assert not (
            tmp_path / "dist/appimage/release/dunamodmanager-v1.2.3-x86_64.AppImage"
        ).exists()
    else:
        assert result.returncode == 0, result.stderr
        assert len(launches) == 1
        assert launches[0][launches[0].index("--network") + 1] == "none"
        assert not any("gtk-artifact" in call for call in calls)
        appimage_builds = [
            call
            for call in calls
            if call[:2] == ["docker", "build"] and "packaging/appimage/Dockerfile" in call
        ]
        assert len(appimage_builds) == 1
        assert "DMM_DEV_IMAGE=dmm-release-dev" in appimage_builds[0]


def test_release_rejects_appstream_stage_mismatch(tmp_path, release_workflow):
    result = extract_release_metadata(
        tmp_path,
        release_workflow,
        "v1.2.3",
        "1.2.3",
        "[1.2.3] - 2026-01-02",
        classifier="3 - Alpha",
    )
    assert result.returncode != 0
    assert "AppStream release type" in result.stderr
    assert not (tmp_path / "output").exists()


@pytest.fixture
def release_tree(tmp_path):
    for name in (
        "src/example.py",
        "share/example.xml",
        "scripts/uninstall_data.py",
        "scripts/qa.py",
        "docker/Dockerfile",
        "packaging/appimage/build.sh",
        "tests/test_runtime.py",
        ".vscode/settings.json",
        ".idea/misc.xml",
        ".git/config",
        ".github/workflows/release.yml",
        "install.sh",
        "uninstall.sh",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
        "THIRD_PARTY_LICENSES.md",
        "CHANGELOG.md",
        "docs/wiki/Home.md",
        "docs/assets/dunamodmanager.png",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return tmp_path


def build_release_archive(workflow, root):
    steps = workflow["jobs"]["build-and-release"]["steps"]
    step = next(step for step in steps if step.get("name") == "Build Release Tarball")
    values = {
        "${{ steps.release_meta.outputs.version }}": "1.2.3",
        "${{ steps.release_meta.outputs.tag }}": "v1.2.3",
        "${{ steps.release_meta.outputs.stage }}": "beta",
        "${{ github.repository }}": "fixture/project",
    }
    env = {**os.environ, **{key: values[value] for key, value in step["env"].items()}}
    assert "${{" not in step["run"]
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=root, env=env, capture_output=True, text=True
    )


def test_release_archive_layout_and_update_manifest(release_workflow, release_tree):
    result = build_release_archive(release_workflow, release_tree)
    assert result.returncode == 0, result.stderr
    prefix = "dunamodmanager-v1.2.3"
    tarball = release_tree / f"{prefix}.tar.gz"
    with tarfile.open(tarball) as archive:
        members = set(archive.getnames())
        assert {name.split("/")[0] for name in members} == {prefix}
        assert archive.getmember(prefix).isdir()
        assert {
            f"{prefix}/install.sh",
            f"{prefix}/uninstall.sh",
            f"{prefix}/pyproject.toml",
            f"{prefix}/share/example.xml",
            f"{prefix}/src/example.py",
            f"{prefix}/docs/wiki/Home.md",
            f"{prefix}/docs/assets/dunamodmanager.png",
        } <= members
        assert not any(
            {"docker", "packaging", "tests", ".vscode", ".idea", ".git", ".github"}.intersection(
                name.split("/")
            )
            for name in members
        )
        assert {name for name in members if name.startswith(f"{prefix}/scripts/")} == {
            f"{prefix}/scripts/uninstall_data.py"
        }
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    assert tarball.with_suffix(".gz.sha256").read_text() == f"{digest}  {tarball.name}\n"
    manifest = json.loads((release_tree / "release-manifest.json").read_text())
    assert datetime.fromisoformat(manifest.pop("release_date")).utcoffset().total_seconds() == 0
    assert manifest == {
        "version": "1.2.3",
        "tag": "v1.2.3",
        "stage": "beta",
        "tarball_name": tarball.name,
        "tarball_url": f"https://github.com/fixture/project/releases/download/v1.2.3/{tarball.name}",
        "sha256": digest,
    }


@pytest.mark.parametrize(
    "relative_path",
    [
        ".mcp.json",
        "mcp_config.json",
        ".envrc",
        "test.docker.env",
        "benchmarks/measurement.json",
        "packaging/appimage/build.sh",
    ],
)
def test_release_archive_rejects_private_files_inside_included_trees(
    release_workflow, release_tree, relative_path
):
    private = release_tree / "src" / relative_path
    private.parent.mkdir(parents=True, exist_ok=True)
    private.touch()
    result = build_release_archive(release_workflow, release_tree)
    assert result.returncode != 0
    assert "Unsafe/private release member" in result.stderr
    assert relative_path.split("/")[0] in result.stderr
    assert not (release_tree / "release-manifest.json").exists()


def test_release_archive_rejects_linked_payload(release_workflow, release_tree):
    link = release_tree / "src/linked.py"
    link.symlink_to("example.py")

    result = build_release_archive(release_workflow, release_tree)

    assert result.returncode != 0
    assert "linked.py" in result.stderr
    assert not (release_tree / "release-manifest.json").exists()


def test_appimage_build_uses_runtime_only_venv_and_blocks_dev_packages():
    dockerfile = (ROOT / "docker/Dockerfile").read_text(encoding="utf-8")
    build_script = (ROOT / "packaging/appimage/build.sh").read_text(encoding="utf-8")
    assert "uv venv --python" in dockerfile and "/opt/runtime-venv" in dockerfile
    assert "uv export --no-dev --no-emit-project --frozen" in dockerfile
    assert "/opt/runtime-venv/lib/python3.14/site-packages" in build_script
    assert "/opt/venv/lib/python3.14/site-packages" not in build_script
    for package in ("pytest", "ruff", "pyright", "pygobject-stubs", "hatchling", "editables"):
        assert package in build_script
    for asset in ("translations", "aliases.json", "Glossary.md", "Home.md"):
        assert asset in build_script


def test_appimage_bundles_dconf_and_preserves_host_desktop_gsettings_schemas():
    appimage_dockerfile = (ROOT / "packaging/appimage/Dockerfile").read_text(encoding="utf-8")
    build_script = (ROOT / "packaging/appimage/build.sh").read_text(encoding="utf-8")
    app_run = (ROOT / "packaging/appimage/AppRun").read_text(encoding="utf-8")
    assert "dconf-gsettings-backend" in appimage_dockerfile
    assert "libdconfsettings.so" in build_script
    assert "glib-2.0/gtk-schemas" in build_script
    assert "glib-compile-schemas" in build_script
    assert 'GSETTINGS_SCHEMA_DIR="$bundle/usr/share/glib-2.0/gtk-schemas' in app_run
    assert 'GSETTINGS_SCHEMA_DIR="$bundle/usr/share/glib-2.0/schemas"' not in app_run
    assert (
        'XDG_DATA_DIRS="${XDG_DATA_DIRS:-/usr/local/share:/usr/share}:$bundle/usr/share"' in app_run
    )


def test_docker_workflow_scopes_triggers_to_docker_and_dev_harness_and_runs_full_suite():
    workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    assert {
        "workflow_call",
        "workflow_dispatch",
        "schedule",
        "push",
        "pull_request",
    } <= events.keys()
    assert events["workflow_call"] is None
    assert events["workflow_dispatch"] is None
    pr_paths = events["pull_request"]["paths"]
    push_paths = events["push"]["paths"]
    assert push_paths == pr_paths
    assert "tests/docker/**" in pr_paths
    assert ".dockerignore" in pr_paths
    assert "src/dunamodmanager/core/dev/**" in pr_paths
    assert "src/dunamodmanager/cli/commands/dev.py" in pr_paths
    assert "src/dunamodmanager/cli/desktop.py" in pr_paths
    assert "src/dunamodmanager/**" not in pr_paths
    jobs = workflow["jobs"]
    assert set(jobs) == {"environment", "images"}
    assert "needs" not in jobs["environment"]
    assert "needs" not in jobs["images"]
    assert "if" not in jobs["environment"]
    assert "if" not in jobs["images"]
    full = next(
        step
        for step in jobs["images"]["steps"]
        if step.get("name", "").startswith("Required real-image")
    )
    assert "if" not in full
    assert " -- " not in full["run"]
    assert not any(
        step.get("name") == "Application image smoke tests" for step in jobs["images"]["steps"]
    )
    # Image setup can spend 32 minutes in bounded commands and image QA another 15.
    assert jobs["images"]["timeout-minutes"] > 32 + 15
    for job in jobs.values():
        checkout = next(
            step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")
        )
        assert checkout["with"]["ref"] == "${{ github.sha }}"
    runs = [step["run"] for step in jobs["images"]["steps"] if "run" in step]
    build = next(i for i, run in enumerate(runs) if "scripts/docker_build.py" in run)
    tests = next(i for i, run in enumerate(runs) if "--profile docker-images" in run)
    assert build < tests
    assert not any("scripts/docker_integration.py" in run for run in runs)
    assert "${{ github.sha }}" in jobs["images"]["env"]["DMM_DOCKER_IMAGE"]
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    for name in ("validate", "validate-docker"):
        assert "if" not in release["jobs"][name]
    for filename in ("ci.yml", "release.yml"):
        data = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
        for job in data["jobs"].values():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("actions/checkout@"):
                    assert step["with"]["ref"] == "${{ github.sha }}"


def test_ci_workflows_use_full_qa_output_and_consistent_flat_artifact_layout():
    for filename in ("ci.yml", "docker.yml"):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                run = step.get("run", "")
                if "scripts/qa.py" in run:
                    assert "--compact" not in shlex.split(run.replace("\\\n", " "))

    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    steps = ci["jobs"]["quality"]["steps"]
    qa_step = next(step for step in steps if "scripts/qa.py" in step.get("run", ""))
    assert "--cov-report=xml:.pytest_cache/qa/ci/coverage.xml" in qa_step["run"]
    upload = next(
        step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert upload["with"]["path"].strip() == ".pytest_cache/qa/ci/"


def test_ci_workflow_enables_bwrap_apparmor_and_splits_static_checks_in_parallel():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    events = ci.get("on", ci.get(True))
    assert events["pull_request"]["types"] == ["opened", "reopened", "synchronize"]

    static_job = ci["jobs"]["static"]
    assert static_job["needs"] == "changes"
    assert static_job["if"] == "needs.changes.outputs.full == 'true'"
    static_qa_step = next(
        step for step in static_job["steps"] if "scripts/qa.py" in step.get("run", "")
    )
    assert "--profile static" in static_qa_step["run"]
    assert "--profile packaging" in static_qa_step["run"]

    job = ci["jobs"]["quality"]
    assert (
        ci["jobs"]["changes"]["outputs"]["python_matrix"]
        == "${{ steps.classify.outputs.python_matrix }}"
    )
    assert (
        job["strategy"]["matrix"]["include"]
        == "${{ fromJSON(needs.changes.outputs.python_matrix) }}"
    )

    steps = job["steps"]
    apparmor_step = next(
        step
        for step in steps
        if "AppArmor" in step.get("name", "") or "/etc/apparmor.d/bwrap" in step.get("run", "")
    )
    qa_index = next(i for i, step in enumerate(steps) if "scripts/qa.py" in step.get("run", ""))
    apparmor_index = steps.index(apparmor_step)
    assert apparmor_index < qa_index
    assert "/etc/apparmor.d/bwrap" in apparmor_step["run"]
    assert "apparmor_parser -r /etc/apparmor.d/bwrap" in apparmor_step["run"]
    assert "bwrap --unshare-user --unshare-net" in apparmor_step["run"]
    assert "-n auto --dist worksteal" in steps[qa_index]["run"]
    assert {
        "gir1.2-gtk-4.0",
        "gir1.2-adw-1",
        "adwaita-icon-theme",
        "hicolor-icon-theme",
        "fontconfig",
        "xvfb",
        "bubblewrap",
    } <= apt_install_packages(steps[:qa_index])

    changes_steps = ci["jobs"]["changes"]["steps"]
    assert not any(step.get("name") == "PR template guard" for step in changes_steps)
    guard_step = next(step for step in changes_steps if step.get("name") == "Protected files guard")
    assert guard_step["if"] == "github.event_name == 'pull_request'"
    classify_step = next(step for step in changes_steps if step.get("id") == "classify")
    assert "scripts/ci_changes.py" in classify_step["run"]
    assert changes_steps.index(guard_step) < changes_steps.index(classify_step)
    assert job["needs"] == "changes"
    assert job["if"] == "needs.changes.outputs.full == 'true'"


@pytest.mark.parametrize(
    "filename,language,expected_paths",
    [
        (
            "codeql-python.yml",
            "python",
            {
                "src/**/*.py",
                "scripts/**/*.py",
                "pyproject.toml",
                "uv.lock",
                ".github/workflows/codeql-python.yml",
            },
        ),
        (
            "codeql-actions.yml",
            "actions",
            {".github/workflows/**"},
        ),
    ],
)
def test_codeql_workflows_are_isolated_path_filtered_and_sha_pinned(
    filename, language, expected_paths
):
    codeql = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
    events = codeql.get("on", codeql.get(True))
    assert {"push", "pull_request", "schedule", "workflow_dispatch"} <= set(events)
    assert set(events["push"]["paths"]) == expected_paths
    assert set(events["pull_request"]["paths"]) == expected_paths
    assert codeql["permissions"] == {"contents": "read"}
    analyze = codeql["jobs"]["analyze"]
    assert analyze["permissions"] == {
        "actions": "read",
        "contents": "read",
        "security-events": "write",
    }
    steps = analyze["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    init = next(
        step for step in steps if step.get("uses", "").startswith("github/codeql-action/init@")
    )
    assert init["with"]["languages"] == language
    assert init["with"]["build-mode"] == "none"
    run_analyze = next(
        step for step in steps if step.get("uses", "").startswith("github/codeql-action/analyze@")
    )
    assert run_analyze["with"]["category"] == f"/language:{language}"
    for step in steps:
        if uses := step.get("uses"):
            sha = uses.split("@", 1)[1]
            assert re.fullmatch(r"[0-9a-f]{40}", sha), f"Action must be SHA-pinned: {step}"
        assert "run" not in step


def test_docker_workflow_parallelizes_environment_tests_and_scopes_pr_workflows():
    workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    pr_paths = events["pull_request"]["paths"]
    assert ".github/workflows/**" not in pr_paths
    assert {".github/workflows/docker.yml", ".github/workflows/release.yml"} <= set(pr_paths)

    env_job = workflow["jobs"]["environment"]
    env_steps = env_job["steps"]
    qa_step = next(step for step in env_steps if "scripts/qa.py" in step.get("run", ""))
    assert "--xvfb" in qa_step["run"]
    assert "-n auto --dist worksteal" in qa_step["run"]
    assert "${{ matrix.pytest-args }}" in qa_step["run"]
    assert '--profile "$QA_PROFILE"' in qa_step["run"]
    assert qa_step["env"]["QA_PROFILE"] == "${{ matrix.qa-profile }}"
    assert env_job["strategy"]["fail-fast"] is False
    assert {
        entry["lane"]: entry["qa-profile"] for entry in env_job["strategy"]["matrix"]["include"]
    } == {"core": "docker", "benchmarks-ui": "docker-tests"}
    lanes = {
        entry["lane"]: shlex.split(entry["pytest-args"])
        for entry in env_job["strategy"]["matrix"]["include"]
    }
    assert set(lanes) == {"core", "benchmarks-ui"}
    selected = lanes["benchmarks-ui"]
    assert selected and all((ROOT / path).is_file() for path in selected)
    assert lanes["core"] == [f"--ignore={path}" for path in selected]
    upload_step = next(
        step for step in env_steps if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert "${{ matrix.lane }}" in upload_step["with"]["name"]
    apparmor_step = next(
        step for step in env_steps if "/etc/apparmor.d/bwrap" in step.get("run", "")
    )
    assert env_steps.index(apparmor_step) < env_steps.index(qa_step)

    image_steps = workflow["jobs"]["images"]["steps"]
    assert any(
        step.get("uses", "").startswith("crazy-max/ghaction-github-runtime@")
        for step in image_steps
    )
    assert any(
        step.get("uses", "").startswith("docker/setup-buildx-action@") for step in image_steps
    )
    build_step = next(
        step for step in image_steps if "scripts/docker_build.py" in step.get("run", "")
    )
    assert "--cache-from type=gha,scope=dmm-dev-image" in build_step["run"]
    assert "--cache-to type=gha,mode=max,scope=dmm-dev-image,compression=zstd" in build_step["run"]
    assert "--build-arg APT_MIRROR=http://azure.archive.ubuntu.com/ubuntu" in build_step["run"]

    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    release_steps = release["jobs"]["build-and-release"]["steps"]
    assert any(
        step.get("uses", "").startswith("crazy-max/ghaction-github-runtime@")
        for step in release_steps
    )
    assert any(
        step.get("uses", "").startswith("docker/setup-buildx-action@") for step in release_steps
    )
    appimage_step = next(step for step in release_steps if "AppImage" in step.get("name", ""))
    assert "--cache-from type=gha,scope=dmm-dev-image" in appimage_step["run"]
    assert "--target gtk-artifact" not in appimage_step["run"]
    assert "dmm-appimage-gtk" not in appimage_step["run"]
    assert "--build-arg DMM_DEV_IMAGE=dmm-release-dev" in appimage_step["run"]
    assert "--build-arg APT_MIRROR=http://azure.archive.ubuntu.com/ubuntu" in appimage_step["run"]


@pytest.mark.parametrize(
    "missing_var",
    [
        "NEXUSMODS_API_KEY",
        "NEXUSMODS_MOD_ID",
        "NEXUSMODS_TARBALL_FILE_ID",
        "NEXUSMODS_APPIMAGE_FILE_ID",
        None,
    ],
)
def test_nexus_publish_job_fails_loudly_when_configuration_is_missing(
    release_workflow, missing_var
):
    job = release_workflow["jobs"]["publish-nexus"]
    assert job["needs"] == ["build-and-release"]
    assert job["permissions"] == {"contents": "read"}
    validate_step = next(
        step for step in job["steps"] if step.get("name") == "Validate Nexus Mods Configuration"
    )
    env = {
        **os.environ,
        "NEXUSMODS_API_KEY": "secret-key",
        "NEXUSMODS_MOD_ID": "2474",
        "NEXUSMODS_TARBALL_FILE_ID": "101",
        "NEXUSMODS_APPIMAGE_FILE_ID": "102",
    }
    if missing_var is not None:
        env[missing_var] = ""
    result = subprocess.run(
        ["bash", "-eu", "-c", validate_step["run"]],
        env=env,
        capture_output=True,
        text=True,
    )
    if missing_var is not None:
        assert result.returncode != 0
        assert missing_var in result.stderr
    else:
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("corrupt_checksum", [False, True])
def test_nexus_packaging_verifies_checksums_and_zips_each_artifact(
    tmp_path, release_workflow, corrupt_checksum
):
    steps = release_workflow["jobs"]["publish-nexus"]["steps"]
    package_step = next(step for step in steps if step.get("id") == "nexus_package")
    assert "${{" not in package_step["run"]

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    tarball_name = "dunamodmanager-v1.2.3.tar.gz"
    appimage_name = "dunamodmanager-v1.2.3-x86_64.AppImage"
    for name, content in (
        (tarball_name, b"tarball-bytes"),
        (appimage_name, b"appimage-bytes"),
    ):
        payload = upstream / name
        payload.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        if corrupt_checksum and name == appimage_name:
            digest = "0" * 64
        (upstream / f"{name}.sha256").write_text(f"{digest}  {name}\n")

    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        + """
import shutil, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["release", "download"]:
    target_dir = Path(args[args.index("--dir") + 1])
    for item in Path(sys.argv[0]).with_name("upstream").iterdir():
        shutil.copy2(item, target_dir / item.name)
elif args[:2] == ["release", "view"]:
    sys.stdout.write("### Added\\n- First line\\n- Second line\\n")
else:
    raise SystemExit(f"Unexpected gh args: {args}")
"""
    )
    fake_gh.chmod(0o755)

    output_file = tmp_path / "github_output"
    env = {
        **os.environ,
        "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"])),
        "GH_TOKEN": "token",
        "GH_REPO": "fixture/project",
        "TAG": "v1.2.3",
        "VERSION": "1.2.3",
        "GITHUB_OUTPUT": str(output_file),
    }
    result = subprocess.run(
        ["bash", "-eu", "-c", package_step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    if corrupt_checksum:
        assert result.returncode != 0
        assert not (tmp_path / "nexus-dist/dunamodmanager-v1.2.3-tarball.zip").exists()
        return

    assert result.returncode == 0, result.stderr
    tarball_zip = tmp_path / "nexus-dist/dunamodmanager-v1.2.3-tarball.zip"
    appimage_zip = tmp_path / "nexus-dist/dunamodmanager-v1.2.3-x86_64-AppImage.zip"
    with zipfile.ZipFile(tarball_zip) as zf:
        assert set(zf.namelist()) == {tarball_name, f"{tarball_name}.sha256"}
        assert zf.read(tarball_name) == b"tarball-bytes"
    with zipfile.ZipFile(appimage_zip) as zf:
        assert set(zf.namelist()) == {appimage_name, f"{appimage_name}.sha256"}
        assert zf.read(appimage_name) == b"appimage-bytes"

    output_text = output_file.read_text(encoding="utf-8")
    assert "tarball_zip=nexus-dist/dunamodmanager-v1.2.3-tarball.zip" in output_text
    assert "appimage_zip=nexus-dist/dunamodmanager-v1.2.3-x86_64-AppImage.zip" in output_text
    assert "### Added\n- First line\n- Second line" in output_text


def test_nexus_upload_steps_enforce_manual_main_files_and_single_changelog(release_workflow):
    steps = release_workflow["jobs"]["publish-nexus"]["steps"]
    uploads = [
        step for step in steps if step.get("uses", "").startswith("Nexus-Mods/upload-action@")
    ]
    assert len(uploads) == 2
    for step in uploads:
        sha = step["uses"].split("@", 1)[1]
        assert re.fullmatch(r"[0-9a-f]{40}", sha), f"Upload action must be SHA-pinned: {step}"
        with_cfg = step["with"]
        assert with_cfg["category"] == "main"
        assert with_cfg["allow_mod_manager_download"] == "false"
        assert with_cfg["primary_mod_manager_download"] == "false"
        assert with_cfg["archive_existing_version"] == "true"
        assert with_cfg["update_mod_version"] == "true"
        assert with_cfg["version"] == "${{ needs.build-and-release.outputs.nexus_version }}"
        assert len(with_cfg["display_name"]) <= 50
        assert len(with_cfg["description"]) <= 255
    assert [step["with"]["display_name"] for step in uploads] == [
        "dmm - Tarball",
        "dmm - AppImage",
    ]
    changelog_uploads = [step for step in uploads if "changelog" in step["with"]]
    assert len(changelog_uploads) == 1
    assert changelog_uploads[0]["with"]["mod_id"] == "${{ vars.NEXUSMODS_MOD_ID }}"


def test_release_attests_tarball_and_appimage_before_publication(release_workflow):
    steps = release_workflow["jobs"]["build-and-release"]["steps"]
    tarball_index = next(
        i for i, step in enumerate(steps) if step.get("name") == "Build Release Tarball"
    )
    appimage_index = next(i for i, step in enumerate(steps) if "AppImage" in step.get("name", ""))
    attest_index = next(
        i
        for i, step in enumerate(steps)
        if step.get("uses", "").startswith("actions/attest-build-provenance@")
    )
    publish_index = next(
        i for i, step in enumerate(steps) if step.get("name") == "Create GitHub Release"
    )
    assert tarball_index < attest_index
    assert appimage_index < attest_index
    assert attest_index < publish_index

    attest_step = steps[attest_index]
    sha = attest_step["uses"].split("@", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{40}", sha), (
        f"Attestation action must be SHA-pinned: {attest_step}"
    )
    subjects = [
        line.strip() for line in attest_step["with"]["subject-path"].splitlines() if line.strip()
    ]
    assert subjects == [
        "dunamodmanager-v${{ steps.release_meta.outputs.version }}.tar.gz",
        "dist/appimage/release/dunamodmanager-v${{ steps.release_meta.outputs.version }}-x86_64.AppImage",
    ]
