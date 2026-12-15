"""Image setup must be explicit, bounded, and preserve preexisting tags."""

import json
import sys

import docker_build
import pytest


@pytest.mark.parametrize("failure", ["daemon", "existing-0", "base-build", "uid-build", None])
def test_build_setup_propagates_failures_and_preserves_tags(tmp_path, monkeypatch, failure):
    calls = []

    def execute(command, **kwargs):
        label = kwargs["log_path"].stem
        calls.append((label, command, kwargs["timeout"]))
        kwargs["log_path"].write_text(
            "existing-image-id" if failure == label == "existing-0" else ""
        )
        return (1, "failed") if failure == label and label != "existing-0" else (0, "")

    monkeypatch.setattr(docker_build, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "docker_build.py",
            "--image",
            "test:unique",
            "--uid-image",
            "test:unique-uid",
            "--log-dir",
            str(tmp_path),
        ],
    )
    assert docker_build.main() == (0 if failure is None else 1)
    if failure in {"daemon", "existing-0"}:
        assert not any("build" in command for _, command, _ in calls)
    assert all(timeout > 0 for _, _, timeout in calls)
    summary = json.loads((tmp_path / "build-summary.json").read_text())
    assert summary["exit_code"] == (0 if failure is None else 1)
    if failure is None:
        assert [label for label, _, _ in calls][-3:] == ["base-build", "uid-build", "provenance"]
        assert "2001" in (tmp_path / "Dockerfile.uid").read_text()


def test_build_setup_uses_buildx_load_and_forwards_cache_and_build_args(tmp_path, monkeypatch):
    calls = []

    def execute(command, **kwargs):
        label = kwargs["log_path"].stem
        calls.append((label, command))
        kwargs["log_path"].write_text("")
        return 0, ""

    monkeypatch.setattr(docker_build, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "docker_build.py",
            "--image",
            "test:cached",
            "--uid-image",
            "test:cached-uid",
            "--log-dir",
            str(tmp_path),
            "--cache-from",
            "type=gha,scope=dmm-dev-image",
            "--cache-to",
            "type=gha,mode=max,scope=dmm-dev-image",
            "--build-arg",
            "APT_MIRROR=http://azure.archive.ubuntu.com/ubuntu",
        ],
    )
    assert docker_build.main() == 0
    base_cmd = dict(calls)["base-build"]
    assert base_cmd[:4] == ["docker", "buildx", "build", "--load"]
    assert "--cache-from" in base_cmd and "type=gha,scope=dmm-dev-image" in base_cmd
    assert "--cache-to" in base_cmd and "type=gha,mode=max,scope=dmm-dev-image" in base_cmd
    assert "--build-arg" in base_cmd
    assert "APT_MIRROR=http://azure.archive.ubuntu.com/ubuntu" in base_cmd
    assert base_cmd[-1] == "."


def test_image_prerequisites_fail_instead_of_skip(monkeypatch):
    # Load only the prerequisite fixture; never import application fixtures or
    # execute a real Docker subprocess in the tooling lane.
    import ast
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "tests/docker/test_docker_image_integration.py"
    tree = ast.parse(path.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "required_images"
    )
    function.decorator_list = []
    namespace = {"IMAGE": "", "UID_IMAGE": ""}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
    with pytest.raises(AssertionError, match="explicit build setup"):
        namespace["required_images"]()
