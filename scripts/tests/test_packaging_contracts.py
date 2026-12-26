"""Verify runtime dependency declarations and distributable package contents."""

import ast
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from email import message_from_bytes
from importlib.metadata import packages_distributions
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from dunamodmanager.core.constants.app import APP_NAME, APP_RELEASE_STAGE, APP_VERSION, USER_AGENT
from dunamodmanager.core.release_stage import ReleaseStage
from dunamodmanager.core.services.dmm_update_service import DmmUpdateService

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / APP_NAME
PRIVATE_DIRS = {".codex", ".agents", ".agent", ".gemini", ".idea", ".vscode"}
PRIVATE_FILES = {".mcp.json", "mcp_config.json", "AGENTS.md"}
DEVELOPMENT_DIRS = {"tests", "docker", "benchmarks"}


@pytest.fixture(scope="module")
def project_metadata():
    with (ROOT / "pyproject.toml").open("rb") as project_file:
        return tomllib.load(project_file)["project"]


def test_runtime_imports_are_declared(project_metadata):
    dependencies = {
        canonicalize_name(Requirement(requirement).name)
        for requirement in project_metadata["dependencies"]
    }
    distributions = packages_distributions()
    # PyGObject and PyYAML provide differently named import packages.
    distributions.update({"gi": ["PyGObject"], "yaml": ["PyYAML"]})
    # Cairo is provided by PyGObject's Pycairo dependency or the distro's GI Cairo bindings.
    provided_modules = {"cairo", APP_NAME, *sys.stdlib_module_names}
    missing = []
    for path in sorted(SOURCE.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            else:
                continue
            for module in modules:
                top_level = module.partition(".")[0]
                owners = distributions.get(top_level, [top_level])
                if top_level in provided_modules or dependencies.intersection(
                    canonicalize_name(owner) for owner in owners
                ):
                    continue
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno}: {top_level}")

    assert not missing, "Imports without a runtime dependency:\n" + "\n".join(missing)


@pytest.fixture(scope="module")
def distributions_built_offline(tmp_path_factory):
    workspace = tmp_path_factory.mktemp("packaging")
    source = workspace / "source"
    ignore_local_files = shutil.ignore_patterns(*PRIVATE_DIRS, *PRIVATE_FILES, "__pycache__")
    for directory in ("src/dunamodmanager", "share", "docs/wiki"):
        shutil.copytree(ROOT / directory, source / directory, ignore=ignore_local_files)
    for filename in (
        ".gitignore",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
        "THIRD_PARTY_LICENSES.md",
        "CHANGELOG.md",
        "install.sh",
        "uninstall.sh",
        "scripts/uninstall_data.py",
        "scripts/qa.py",
        "docs/assets/dunamodmanager.png",
    ):
        target = source / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / filename, target)
    # Populate local-only paths with synthetic data, including inside an allowed tree.
    for directory in PRIVATE_DIRS | DEVELOPMENT_DIRS:
        probe = source / directory / "packaging-probe.txt"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("fixture\n")
    for name in PRIVATE_FILES:
        (source / name).write_text("fixture\n")
    nested_probe = source / "share" / ".codex" / "packaging-probe.txt"
    nested_probe.parent.mkdir()
    nested_probe.write_text("fixture\n")
    (source / "unlisted-file.txt").write_text("fixture\n")

    output = workspace / "dist"
    result = subprocess.run(
        ["uv", "build", "--offline", "--python", sys.executable, "--out-dir", str(output)],
        cwd=source,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (wheel,) = output.glob("*.whl")
    (sdist,) = output.glob("*.tar.gz")
    return wheel, sdist


def test_wheel_ships_licenses_and_offline_wiki(distributions_built_offline):
    wheel, _ = distributions_built_offline
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        (metadata_path,) = (name for name in names if name.endswith(".dist-info/METADATA"))
        metadata_dir = metadata_path.removesuffix("/METADATA")
        license_files = {"LICENSE", "THIRD_PARTY_LICENSES.md"}
        assert {f"{metadata_dir}/licenses/{filename}" for filename in license_files} <= names
        data_dir = metadata_dir.removesuffix(".dist-info") + ".data/data"
        assert f"{data_dir}/share/doc/{APP_NAME}/wiki/Home.md" in names

        metadata = message_from_bytes(archive.read(metadata_path))
        assert set(metadata.get_all("License-File", [])) == license_files
        assert all(
            not classifier.startswith("License ::")
            for classifier in metadata.get_all("Classifier", [])
        )


def test_sdist_excludes_private_and_development_files(distributions_built_offline):
    _, sdist = distributions_built_offline
    with tarfile.open(sdist) as archive:
        paths = {PurePosixPath(*PurePosixPath(name).parts[1:]) for name in archive.getnames()}

    forbidden = PRIVATE_DIRS | PRIVATE_FILES | DEVELOPMENT_DIRS | {"unlisted-file.txt"}
    assert not {str(path) for path in paths if forbidden.intersection(path.parts)}
    assert {path for path in paths if path.parts[:1] == ("scripts",)} == {
        PurePosixPath("scripts/uninstall_data.py")
    }
    assert PurePosixPath("docs/wiki/Home.md") in paths


def test_distributions_ship_game_plugin_workflows_and_translations(distributions_built_offline):
    wheel, sdist = distributions_built_offline
    files = {"translations/en-US.json", "translations/.metadata/aliases.json"}
    plugins = SOURCE / "configs/plugins"
    for filename in ("troubleshoot.yaml", "tools.yaml"):
        files.update(path.relative_to(SOURCE).as_posix() for path in plugins.rglob(filename))
    files.update(
        path.relative_to(SOURCE).as_posix() for path in plugins.rglob("translations/*.json")
    )
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = set(archive.namelist())
        assert {f"{APP_NAME}/{path}" for path in files} <= wheel_names
        assert f"{APP_NAME}/translations/game_plugins/en-US.json" not in wheel_names
    with tarfile.open(sdist) as archive:
        paths = {PurePosixPath(*PurePosixPath(name).parts[1:]) for name in archive.getnames()}
        assert {PurePosixPath("src", APP_NAME, path) for path in files} <= paths
        assert PurePosixPath("src", APP_NAME, "translations/game_plugins/en-US.json") not in paths


def test_application_and_appstream_release_metadata_match_project(project_metadata):
    metainfo = ElementTree.parse(ROOT / f"share/com.github.dunarand.{APP_NAME}.metainfo.xml")
    release = metainfo.find("./releases/release")
    assert release is not None
    expected = project_metadata["version"]
    assert (
        APP_VERSION == DmmUpdateService().current_version == release.attrib["version"] == expected
    )
    assert APP_RELEASE_STAGE is ReleaseStage.from_classifiers(project_metadata["classifiers"])
    assert release.get("type", "stable") == (
        "development" if APP_RELEASE_STAGE.is_prerelease else "stable"
    )
    assert USER_AGENT == f"{APP_NAME}/{expected}"


@pytest.mark.parametrize(
    "installed_version,installed_classifier,expected_stage",
    [(None, "", "alpha"), ("4.5.6", "4 - Beta", "beta"), ("4.5.6", "", "stable")],
)
def test_runtime_prefers_distribution_metadata(
    tmp_path, installed_version, installed_classifier, expected_stage
):
    source_version = "9.8.7"
    source = tmp_path / "src"
    constants_path = Path(APP_NAME) / "core/constants"
    shutil.copytree(SOURCE / "core/constants", source / constants_path)
    shutil.copyfile(
        SOURCE / "core/release_stage.py", source / constants_path.parent / "release_stage.py"
    )
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nversion = "{source_version}"\n'
        'classifiers = ["Development Status :: 3 - Alpha"]\n'
    )
    if installed_version is not None:
        metadata = source / f"{APP_NAME}-{installed_version}.dist-info"
        metadata.mkdir()
        fields = f"Name: {APP_NAME}\nVersion: {installed_version}\n"
        if installed_classifier:
            fields += f"Classifier: Development Status :: {installed_classifier}\n"
        (metadata / "METADATA").write_text(fields)

    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from dunamodmanager.core.constants.app import APP_RELEASE_STAGE, APP_VERSION; "
            "print(APP_VERSION, APP_RELEASE_STAGE)",
            str(source),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{installed_version or source_version} {expected_stage}"
