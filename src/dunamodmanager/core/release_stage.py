"""Release policy shared by the application and release workflow."""

from collections.abc import Iterable
from enum import StrEnum

RELEASE_VERSION_PATTERN = r"[0-9]+\.[0-9]+\.[0-9]+"
PRERELEASE_VERSION_PATTERN = (
    r"[0-9]+\.[0-9]+\.[0-9]+"
    r"(?:(?:-?(?:alpha|beta|rc|pre|preview|a|b|c)(?:[._-]?[0-9]+)?)|(?:\.?dev[._-]?[0-9]+))?"
)


class ReleaseStage(StrEnum):
    ALPHA = "alpha"
    BETA = "beta"
    STABLE = "stable"

    @property
    def is_prerelease(self) -> bool:
        return self is not ReleaseStage.STABLE

    @classmethod
    def from_classifiers(cls, classifiers: Iterable[str]) -> "ReleaseStage":
        stages = {
            "Development Status :: 3 - Alpha": cls.ALPHA,
            "Development Status :: 4 - Beta": cls.BETA,
            "Development Status :: 5 - Production/Stable": cls.STABLE,
        }
        status = [value for value in classifiers if value.startswith("Development Status ::")]
        if len(status) != 1 or status[0] not in stages:
            raise ValueError("Expected exactly one Alpha, Beta, or Production/Stable classifier")
        return stages[status[0]]
