"""A deployment selector keeps a library UUID separate from its staged component."""

from dataclasses import dataclass
from pathlib import PurePath

from dunamodmanager.core.models.mod_identity import normalize_mod_uid


@dataclass(frozen=True)
class ModComponent:
    mod_uid: str
    source_folder: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "mod_uid", normalize_mod_uid(self.mod_uid))
        folder = self.source_folder
        if folder and (folder in (".", "..") or PurePath(folder).name != folder or "\\" in folder):
            raise ValueError("Component selector must be a staging directory name")

    @property
    def key(self) -> str:
        """Transient selection key; never a value for a mod_uid foreign key."""
        return f"{self.mod_uid}::{self.source_folder}" if self.source_folder else self.mod_uid

    @classmethod
    def from_key(cls, key: str) -> "ModComponent":
        mod_uid, _, folder = key.partition("::")
        return cls(mod_uid, folder)
