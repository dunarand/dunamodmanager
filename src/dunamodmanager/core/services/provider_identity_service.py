"""Resolve explicit provider references at the boundary of library persistence."""

import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models import ModIdentity, ModSourceType, ProviderModReference
from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.utils.strings import parse_github_repo_url, parse_thunderstore_package_url


class ProviderIdentityService:
    """Keep upstream addresses out of internal keys and validate library scope."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def require(
        self, game_domain: str, mod_uid: str, source: ModSourceType | None = None
    ) -> ModIdentity:
        identity = self.db.identities.get(mod_uid)
        if identity is None:
            raise KeyError(mod_uid)
        if identity.game_domain != normalize_game_domain(game_domain):
            raise ValueError("The mod UUID belongs to a different game")
        if source is not None and identity.source != source:
            raise ValueError("The mod UUID belongs to a different provider")
        return identity

    def for_provider(
        self, reference: ProviderModReference, mod_uid: str | None = None
    ) -> ModIdentity:
        """Allocate/reuse a remote identity, or explicitly associate an existing UUID."""
        if mod_uid is None:
            return self.db.identities.get_or_create(reference)
        self.require(reference.game_domain, mod_uid)
        return self.db.identities.set_provider(mod_uid, reference)

    @staticmethod
    def reference_from_url(game_domain: str, url: str) -> ProviderModReference | None:
        """Recognize provider web/protocol URLs without guessing a source from an ID."""
        parts = urlsplit(url.strip())
        if parts.scheme.lower() not in {"http", "https", "nxm"}:
            return None
        if parts.username or parts.password:
            raise ValueError("Provider URLs cannot include credentials")
        host = (parts.hostname or "").lower()
        if parts.scheme.lower() == "nxm":
            nexus_domain, nexus_path = host, parts.path
        elif host in {"nexusmods.com", "www.nexusmods.com", "next.nexusmods.com"}:
            path_parts = parts.path.strip("/").split("/", 1)
            if len(path_parts) != 2:
                return None
            nexus_domain, nexus_path = path_parts[0], "/" + path_parts[1]
        else:
            nexus_domain, nexus_path = "", ""
        nexus_match = re.match(r"/mods/([0-9]+)(?:/|$)", nexus_path)
        if nexus_match:
            if normalize_game_domain(nexus_domain) != normalize_game_domain(game_domain):
                return None
            return ProviderModReference(game_domain, ModSourceType.NEXUS, nexus_match[1])
        if host in {"github.com", "www.github.com"}:
            parsed = parse_github_repo_url(url)
            if parsed:
                return ProviderModReference(game_domain, ModSourceType.GITHUB, "/".join(parsed))
        if host == "thunderstore.io" or host.endswith(".thunderstore.io"):
            package = parse_thunderstore_package_url(url)
            if package:
                return ProviderModReference(
                    game_domain, ModSourceType.THUNDERSTORE, f"{package[1]}/{package[2]}"
                )
        return None

    def browser_url(self, game_domain: str, mod_uid: str) -> str | None:
        """Build a browser address from the stored provider identity, never its UUID."""
        identity = self.require(game_domain, mod_uid)
        metadata = (
            self.db.get_mod_metadata(game_domain, mod_uid)
            if identity.source in {ModSourceType.THUNDERSTORE, ModSourceType.OFFSITE}
            else None
        )
        return self.browser_url_for_identity(
            identity, str(metadata["custom_url"] or "") if metadata else ""
        )

    @staticmethod
    def browser_url_for_identity(identity: ModIdentity, custom_url: str = "") -> str | None:
        """Build a provider address from already loaded identity and metadata."""
        provider_mod_id = identity.provider_mod_id
        if identity.source == ModSourceType.NEXUS:
            return f"https://www.nexusmods.com/{identity.game_domain}/mods/{provider_mod_id}"
        if identity.source == ModSourceType.GITHUB:
            return f"https://github.com/{provider_mod_id}"
        if identity.source == ModSourceType.THUNDERSTORE:
            parsed = parse_thunderstore_package_url(custom_url) if custom_url else None
            if (
                parsed
                and f"{parsed[1]}/{parsed[2]}".casefold() == str(provider_mod_id).casefold()
                and parsed[0]
            ):
                return f"https://thunderstore.io/c/{parsed[0]}/p/{provider_mod_id}/"
            return f"https://thunderstore.io/package/{provider_mod_id}/"
        parts = urlsplit(custom_url)
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and not parts.username
            and not parts.password
        ):
            return custom_url
        return None

    def resolve_requirements(
        self, game_domain: str, parent_uid: str, requirements: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Resolve raw upstream references or external URLs to stable target UUIDs.

        Inputs use explicit source/provider_mod_id fields or a URL. The provider
        adapter translates transport-specific payload fields before calling here.
        Cross-game Nexus links stay external; they cannot match the current
        game's identically numbered mod. Identity stubs do not imply installation.
        """
        parent = self.require(game_domain, parent_uid)
        resolved = []
        for item in requirements:
            url = str(item.get("url") or "").strip()
            name = str(item.get("req_mod_name") or "").strip()
            reference = self.reference_from_url(game_domain, url) if url else None
            if item.get("provider_mod_id") is not None:
                explicit = ProviderModReference(
                    game_domain, ModSourceType(item["source"]), str(item["provider_mod_id"])
                )
                if reference is not None and (
                    explicit.source != reference.source
                    or explicit.provider_mod_id.casefold() != reference.provider_mod_id.casefold()
                ):
                    raise ValueError("Requirement URL and provider identity disagree")
                is_foreign_nexus = bool(
                    url
                    and explicit.source == ModSourceType.NEXUS
                    and (
                        urlsplit(url).scheme == "nxm"
                        or (urlsplit(url).hostname or "").lower()
                        in {"nexusmods.com", "www.nexusmods.com", "next.nexusmods.com"}
                    )
                    and reference is None
                )
                if not is_foreign_nexus:
                    reference = explicit
            if reference is not None:
                target = self.for_provider(reference)
            elif item.get("req_mod_uid"):
                target = self.require(game_domain, str(item["req_mod_uid"]))
            else:
                if url:
                    parts = urlsplit(url)
                    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
                        raise ValueError("External requirements must use a valid web URL")
                    if parts.username or parts.password:
                        raise ValueError("External requirement URLs cannot include credentials")
                    canonical = urlunsplit(
                        (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, "")
                    )
                    key = json.dumps(["url", canonical], separators=(",", ":"))
                elif name:
                    key = json.dumps(["label", parent.mod_uid, name], separators=(",", ":"))
                else:
                    raise ValueError("A requirement needs a provider identity, URL, or name")
                target = self.db.identities.get_or_create_offsite_reference(game_domain, key)
            if target.mod_uid == parent.mod_uid:
                continue
            resolved.append(
                {
                    "req_mod_uid": target.mod_uid,
                    "req_mod_name": name,
                    "notes": str(item.get("notes") or ""),
                    "url": url,
                    "is_external": target.source == ModSourceType.OFFSITE,
                }
            )
        return resolved
