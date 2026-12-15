"""Destination policy for mod archive requests."""

import re
from urllib.parse import SplitResult, unquote, urljoin, urlsplit

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModSourceType

_PROVIDER_HOSTS = {
    ModSourceType.GITHUB: {
        "github.com",
        "codeload.github.com",
        "release-assets.githubusercontent.com",
        "objects.githubusercontent.com",
        "github-releases.githubusercontent.com",
    },
    ModSourceType.NEXUS: {
        "cf-files.nexusmods.com",
        "files.nexusmods.com",
        "premium-files.nexusmods.com",
        "supporter-files.nexusmods.com",
    },
    ModSourceType.THUNDERSTORE: {
        "thunderstore.io",
        "www.thunderstore.io",
        "gcdn.thunderstore.io",
        "ccdn.thunderstore.io",
    },
}
_DNS_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*")
_INVALID_URL_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
_HTTPS_URL_WITH_PATH = re.compile(r"(https://[^/?#]+)(/[^?#]*)(.*)", re.IGNORECASE)


def _split_destination(url: str) -> SplitResult:
    if isinstance(url, str) and not _INVALID_URL_CHARS.search(url):
        try:
            return urlsplit(url)
        except ValueError as exc:
            raise ValueError(translate("ui.downloads.errors.invalid_destination")) from exc
    raise ValueError(translate("ui.downloads.errors.invalid_destination"))


def validate_download_destination(
    url: str, source: ModSourceType, *, initial: SplitResult | None = None
) -> SplitResult:
    """Return the authorized destination for a provider endpoint or redirect hop."""
    if source == ModSourceType.NEXUS and initial is None and isinstance(url, str) and " " in url:
        # Legacy Nexus links can include literal spaces in archive paths.
        # Preserve the signed query and validate the entire result below.
        if match := _HTTPS_URL_WITH_PATH.fullmatch(url):
            origin, path, suffix = match.groups()
            url = origin + path.replace(" ", "%20") + suffix

    target = _split_destination(url)
    host = target.hostname or ""
    if target.scheme == "http" and source == ModSourceType.NEXUS and host == "127.0.0.1":
        from dunamodmanager.core.dev import dev_harness

        archive_path = unquote(target.path)
        if (
            (initial is None or initial.scheme == "http" and initial.netloc == target.netloc)
            and re.fullmatch(r"/archives/[^/]+/[^/]+/[^/]+", archive_path)
            and not {".", ".."}.intersection(archive_path.split("/"))
            and dev_harness.is_archive_download_origin(target.netloc)
        ):
            return target

    if (
        target.scheme == "https"
        and (initial is None or initial.scheme == "https")
        and _DNS_HOST.fullmatch(host)
        and target.netloc.lower() in {host, f"{host}:443"}
    ):
        if source == ModSourceType.OFFSITE:
            if not host.endswith((".local", ".localhost")) and (
                initial is None or initial.hostname == host
            ):
                return target
        elif host in _PROVIDER_HOSTS[source]:
            return target
        elif source == ModSourceType.NEXUS and (
            host.endswith(".nexus-cdn.com") or re.fullmatch(r"fs-[a-z0-9-]+\.nexusmods\.com", host)
        ):
            return target

    raise ValueError(translate("ui.downloads.errors.invalid_destination"))


def resolve_download_redirect(url: str, location: str) -> str:
    """Resolve relative redirects without repairing malformed or ambiguous URLs."""
    target = _split_destination(location)
    if (
        not location
        or location.startswith("///")
        or (target.scheme and not target.netloc)
        or (location.startswith("//") and not target.netloc)
    ):
        raise ValueError(translate("ui.downloads.errors.invalid_redirect"))
    return urljoin(url, location)
