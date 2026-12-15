"""Application-level metadata and identity constants."""

import tomllib
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from dunamodmanager.core.release_stage import ReleaseStage

APP_ID: str = "com.github.dunarand.dunamodmanager"
APP_NAME: str = "dunamodmanager"
APP_DISPLAY_NAME: str = "Duna Mod Manager"


def _resolve_app_metadata() -> tuple[str, ReleaseStage]:
    try:
        installed = distribution(APP_NAME)
    except PackageNotFoundError:
        pyproject = Path(__file__).resolve().parents[4] / "pyproject.toml"
        with pyproject.open("rb") as project_file:
            project = tomllib.load(project_file)["project"]
        return project["version"], ReleaseStage.from_classifiers(project["classifiers"])

    try:
        stage = ReleaseStage.from_classifiers(installed.metadata.get_all("Classifier") or ())
    except ValueError:
        # Legacy or repackaged distributions without a recognized stage use stable updates.
        stage = ReleaseStage.STABLE
    return installed.version, stage


APP_VERSION, APP_RELEASE_STAGE = _resolve_app_metadata()
USER_AGENT: str = f"{APP_NAME}/{APP_VERSION}"

__all__ = [
    "APP_DISPLAY_NAME",
    "APP_ID",
    "APP_NAME",
    "APP_RELEASE_STAGE",
    "APP_VERSION",
    "USER_AGENT",
]
