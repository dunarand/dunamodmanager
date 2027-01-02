"""Application-level metadata and identity constants."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.release_stage import ReleaseStage

    APP_VERSION: str
    APP_RELEASE_STAGE: ReleaseStage
    USER_AGENT: str

APP_ID: str = "com.github.dunarand.dunamodmanager"
APP_NAME: str = "dunamodmanager"
APP_DISPLAY_NAME: str = "Duna Mod Manager"


def _resolve_app_metadata() -> tuple[str, ReleaseStage]:
    import tomllib
    from importlib.metadata import PackageNotFoundError, distribution

    from dunamodmanager.core.release_stage import ReleaseStage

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


def __getattr__(name: str) -> Any:
    if name in ("APP_VERSION", "APP_RELEASE_STAGE", "USER_AGENT"):
        version, stage = _resolve_app_metadata()
        globals()["APP_VERSION"] = version
        globals()["APP_RELEASE_STAGE"] = stage
        globals()["USER_AGENT"] = f"{APP_NAME}/{version}"
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "APP_DISPLAY_NAME",
    "APP_ID",
    "APP_NAME",
    "APP_RELEASE_STAGE",
    "APP_VERSION",
    "USER_AGENT",
]
