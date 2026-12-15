"""Permanent library identities and explicit upstream mod references."""

import re
from dataclasses import dataclass
from uuid import UUID

from dunamodmanager.core.models.enums import ModSourceType


def normalize_game_domain(game_domain: str) -> str:
    """Normalize a domain, accepting domains rather than game display names."""
    domain = game_domain.strip().lower()
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]*", domain) is None:
        raise ValueError("A non-empty game domain is required")
    return domain


def normalize_mod_uid(mod_uid: str) -> str:
    """Return the canonical representation of a permanent mod UUID."""
    return str(UUID(mod_uid))


@dataclass(frozen=True)
class ProviderModReference:
    """An upstream mod, independent of its files or presence in the library.

    Nexus uses a positive decimal mod ID. GitHub and Thunderstore use the full
    owner/repository or namespace/package pair, respectively, without a release
    or version. Preserve their spelling; provider lookups are case-insensitive.
    Callers must supply explicit provider references, never synthetic legacy IDs.
    """

    game_domain: str
    source: ModSourceType
    provider_mod_id: str

    def __post_init__(self) -> None:
        domain = normalize_game_domain(self.game_domain)
        source = ModSourceType(self.source)
        provider_mod_id = self.provider_mod_id.strip()
        if source == ModSourceType.OFFSITE:
            raise ValueError("Local mods do not have an upstream provider reference")
        if source == ModSourceType.NEXUS:
            if re.fullmatch(r"[0-9]+", provider_mod_id) is None:
                raise ValueError("A Nexus mod ID must be a positive decimal integer")
            provider_mod_id = provider_mod_id.lstrip("0")
            if not provider_mod_id:
                raise ValueError("A Nexus mod ID must be a positive decimal integer")
        elif re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", provider_mod_id) is None or any(
            part in (".", "..") for part in provider_mod_id.split("/")
        ):
            raise ValueError("A provider mod ID must contain a full namespace/name pair")
        object.__setattr__(self, "game_domain", domain)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "provider_mod_id", provider_mod_id)


@dataclass(frozen=True)
class ModIdentity:
    """A library mod's UUID and association, without requiring remote metadata.

    The UUID remains stable when the association changes. Local mods have the
    OFFSITE source and no provider mod ID; their identity is never a filename.
    """

    mod_uid: str
    game_domain: str
    source: ModSourceType
    provider_mod_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mod_uid", normalize_mod_uid(self.mod_uid))
        object.__setattr__(self, "game_domain", normalize_game_domain(self.game_domain))
        object.__setattr__(self, "source", ModSourceType(self.source))
        if self.source == ModSourceType.OFFSITE:
            if self.provider_mod_id is not None:
                raise ValueError("Local mods cannot have a provider mod ID")
        else:
            if self.provider_mod_id is None:
                raise ValueError("An upstream mod requires a provider mod ID")
            reference = ProviderModReference(self.game_domain, self.source, self.provider_mod_id)
            object.__setattr__(self, "provider_mod_id", reference.provider_mod_id)
