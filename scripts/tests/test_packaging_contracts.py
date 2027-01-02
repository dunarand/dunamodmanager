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
    for relative in (
        "docs/wiki/locales/de-DE/Home.md",
        "src/dunamodmanager/translations/.metadata/de-DE.json",
        "src/dunamodmanager/translations/.metadata/sync/checkpoint.json",
    ):
        probe = source / relative
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("fixture")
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
        wiki_prefix = f"{data_dir}/share/doc/{APP_NAME}/wiki"
        assert {
            f"{wiki_prefix}/Home.md",
            f"{wiki_prefix}/locales/de-DE/Home.md",
            f"{wiki_prefix}/_Sidebar.md",
            f"{wiki_prefix}/Glossary.md",
        } <= names
        assert any(
            name.startswith(f"{wiki_prefix}/images/") and name.endswith(".png") for name in names
        )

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

    assert all(".metadata" not in path.parts or path.name == "aliases.json" for path in paths)
    forbidden = PRIVATE_DIRS | PRIVATE_FILES | DEVELOPMENT_DIRS | {"unlisted-file.txt"}
    assert not {str(path) for path in paths if forbidden.intersection(path.parts)}
    assert {path for path in paths if path.parts[:1] == ("scripts",)} == {
        PurePosixPath("scripts/uninstall_data.py")
    }
    assert PurePosixPath("docs/wiki/Home.md") in paths


def test_distributions_ship_game_plugin_workflows_and_translations(distributions_built_offline):
    wheel, sdist = distributions_built_offline
    files = {
        "translations/en-US.json",
        "translations/.metadata/aliases.json",
        "configs/plugins/index.json",
    }
    starters = list((SOURCE / "configs/starters").glob("*.yaml"))
    assert starters
    files.update(path.relative_to(SOURCE).as_posix() for path in starters)
    plugins = SOURCE / "configs/plugins"
    for filename in ("troubleshoot.yaml", "tools.yaml"):
        files.update(path.relative_to(SOURCE).as_posix() for path in plugins.rglob(filename))
    files.update(
        path.relative_to(SOURCE).as_posix() for path in plugins.rglob("translations/*.json")
    )
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = set(archive.namelist())
        assert all("/.metadata/" not in n or n.endswith("/aliases.json") for n in wheel_names)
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


def test_installed_wheel_and_appdir_resolve_translations_fallbacks_aliases_and_help(
    distributions_built_offline, tmp_path: Path
):
    """Verify installed wheel/AppDir layout resolves scoped catalogs, fallback, aliases, and Help."""
    import json
    import os

    wheel, _ = distributions_built_offline
    prefix = tmp_path / "AppDir" / "usr"
    site = prefix / "lib" / "python3.14" / "site-packages"
    share = prefix / "share"
    site.mkdir(parents=True)
    share.mkdir(parents=True)

    # Extract wheel into an AppImage-like AppDir/usr layout (mirrors packaging/appimage/build.sh).
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(site)
    for data_dir in site.glob(f"{APP_NAME}-*.data"):
        data_share = data_dir / "data" / "share"
        if data_share.is_dir():
            shutil.copytree(data_share, share, dirs_exist_ok=True)
            shutil.rmtree(data_dir)

    pkg_root = site / APP_NAME
    wiki_root = share / "doc" / APP_NAME / "wiki"
    assert (pkg_root / "translations" / "en-US.json").is_file()
    assert (pkg_root / "translations" / ".metadata" / "aliases.json").is_file()
    assert (wiki_root / "Home.md").is_file()
    assert (wiki_root / "_Sidebar.md").is_file()
    assert (wiki_root / "Glossary.md").is_file()
    assert list((wiki_root / "images").glob("*.png"))

    # Inject a synthetic partial locale (de-DE) into app, one bundled workflow, one bundled plugin,
    # and Help (including a generated Glossary.md and a localized Home.md).
    aliases = json.loads((pkg_root / "translations" / ".metadata" / "aliases.json").read_text())
    sample_alias_key, sample_alias_target = next(iter(aliases.items()))
    target_owner, target_key = sample_alias_target["owner"], sample_alias_target["key"]

    (pkg_root / "translations" / "de-DE.json").write_text(
        json.dumps({"ui": {"common": {"ok": "In Ordnung"}}}), encoding="utf-8"
    )
    workflow_dir = next(
        p.parent.parent
        for p in sorted((pkg_root / "configs" / "plugins" / "_workflows").rglob("en-US.json"))
    )
    wf_en = json.loads((workflow_dir / "translations" / "en-US.json").read_text(encoding="utf-8"))
    wf_first_key = (
        next(k for k, v in wf_en.items() if isinstance(v, str))
        if any(isinstance(v, str) for v in wf_en.values())
        else None
    )
    if wf_first_key is not None:
        (workflow_dir / "translations" / "de-DE.json").write_text(
            json.dumps({wf_first_key: "Workflow-Übersetzung"}), encoding="utf-8"
        )

    # Inject localized Help for de-DE (Home.md + generated Glossary.md; other pages fall back).
    import hashlib

    home_digest = hashlib.sha256(
        (wiki_root / "Home.md").read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")
    ).hexdigest()
    de_wiki = wiki_root / "locales" / "de-DE"
    assert (de_wiki / "Home.md").read_text() == "fixture"
    (de_wiki / "Home.md").write_text("# Startseite\n\nWillkommen.\n", encoding="utf-8")
    (de_wiki / "Glossary.md").write_text("# Glossar\n\n## Staging\n", encoding="utf-8")
    (de_wiki / "navigation.json").write_text(
        json.dumps({"pages": {"Home": "Startseite", "Glossary": "Glossar"}}), encoding="utf-8"
    )
    (de_wiki / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {"Home": {"english_sha256": home_digest}},
            }
        ),
        encoding="utf-8",
    )

    probe = """
import pathlib, sys
prefix = pathlib.Path(sys.argv[1]).resolve()
site = pathlib.Path(sys.argv[2]).resolve()
wiki_expected = pathlib.Path(sys.argv[3]).resolve()
alias_key = sys.argv[4]
target_owner = sys.argv[5]
target_key = sys.argv[6]
sys.prefix = str(prefix)
sys.path = [str(site)] + [p for p in sys.path if "dunamodmanager/src" not in p.replace("\\\\", "/")]

import dunamodmanager
assert pathlib.Path(dunamodmanager.__file__).resolve().is_relative_to(site), dunamodmanager.__file__

from dunamodmanager.core.i18n import set_locale, translate
from dunamodmanager.core.i18n.owners import MessageSource
from dunamodmanager.core.services.wiki_docs_service import WikiDocsService

set_locale("de-DE")
assert translate("ui.common.ok") == "In Ordnung"
# Missing key in partial locale falls back cleanly to English.
assert translate("ui.common.cancel") == "Cancel"
# Legacy alias resolves from installed translations/.metadata/aliases.json.
alias_val = translate(alias_key)
plugin_root = pathlib.Path(dunamodmanager.__file__).resolve().parent / "configs" / "plugins"
owner_val = MessageSource(plugin_root, target_owner).resolve(f"i18n:local.{target_key}")
assert alias_val == owner_val and alias_val != alias_key

resolved_wiki = WikiDocsService.resolve_wiki_dir()
assert resolved_wiki == wiki_expected, f"Expected {wiki_expected}, got {resolved_wiki}"
sidebar = WikiDocsService.parse_sidebar(resolved_wiki, locale="de-DE")
assert sidebar and sidebar[0].topics[0].page_id == "Home"
assert sidebar[0].topics[0].title == "Startseite"

home_page = WikiDocsService.resolve_page(resolved_wiki, "Home.md", locale="de-DE")
assert home_page is not None and home_page.status == "current" and "# Startseite" in home_page.content
glossary_page = WikiDocsService.resolve_page(resolved_wiki, "Glossary.md", locale="de-DE")
assert glossary_page is not None and glossary_page.status == "current" and "# Glossar" in glossary_page.content
fallback_page = WikiDocsService.resolve_page(resolved_wiki, "Quickstart-Tutorial.md", locale="de-DE")
assert fallback_page is not None and fallback_page.status == "fallback" and fallback_page.resolved_locale == "en-US"
print("INSTALLED_BUILD_OK")
"""
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}
    env["XDG_DATA_DIRS"] = str(share)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            probe,
            str(prefix),
            str(site),
            str(wiki_root),
            sample_alias_key,
            target_owner,
            target_key,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "INSTALLED_BUILD_OK" in result.stdout
