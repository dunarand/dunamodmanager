"""Active deployment detector for proxy DLL loaders."""

from __future__ import annotations

import logging
from pathlib import Path

from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    ProxyOverrideRule,
    match_glob_pattern,
)

logger = logging.getLogger(__name__)


def _iter_case_insensitive_glob(root: Path, norm_pat: str) -> list[Path]:
    """Return regular files (or live symlinks to files) matching norm_pat case-insensitively."""
    pat_lower = norm_pat.lower()
    hits: list[Path] = []
    for candidate in root.rglob("*"):
        if not candidate.is_file():
            continue
        try:
            rel_str = candidate.relative_to(root).as_posix()
        except ValueError:
            continue
        if match_glob_pattern(rel_str.lower(), pat_lower):
            hits.append(candidate)
    return hits


def _resolve_case_insensitive_rel(root: Path, rel_pattern: str) -> Path | None:
    """
    Resolve a non-glob relative path under root, falling back to case-insensitive
    component matching on POSIX filesystems if the exact path does not exist.
    Ignores broken symlinks whose target does not exist.
    """
    exact = root / rel_pattern
    try:
        if exact.exists():
            return exact
    except OSError as e:
        logger.debug(
            "Failed checking existence for %s, falling back to component walk: %s",
            exact,
            e,
        )

    current = root
    parts = [p for p in rel_pattern.replace("\\", "/").split("/") if p and p != "."]
    for part in parts:
        candidate = current / part
        try:
            if candidate.exists():
                current = candidate
                continue
            if not current.is_dir():
                return None
            part_lower = part.lower()
            matched_child: Path | None = None
            for child in current.iterdir():
                if child.name.lower() == part_lower and child.exists():
                    matched_child = child
                    break
            if matched_child is None:
                return None
            current = matched_child
        except OSError as e:
            logger.debug(
                "Unreadable directory component during walk of %s: %s",
                current,
                e,
            )
            return None

    return current


class ProxyDllDetector:
    """
    Scans active deployment roots, deployed path lists, or per-mod DeploymentManifests
    against declarative ProxyOverrideRule probe patterns.
    """

    def is_rule_deployed(
        self,
        rule: ProxyOverrideRule,
        deployment_root: Path | None = None,
        deployed_paths: list[Path] | None = None,
        manifest: DeploymentManifest | None = None,
    ) -> tuple[bool, list[str]]:
        """
        Check if any probe pattern for `rule` is present in active deployment.
        Returns (True, matched_rel_paths) when at least one probe pattern matches.
        """
        patterns = list(rule.probe_patterns)
        if not patterns and rule.target_dll:
            patterns = [f"{rule.target_dll}.dll", f"**/{rule.target_dll}.dll"]

        matched: list[str] = []

        # Collect explicit relative POSIX paths from manifest or deployed_paths if provided
        rel_candidates: list[str] = []
        if manifest is not None:
            for rec in manifest.deployed_files:
                if rec.rel_path:
                    rel_candidates.append(rec.rel_path.replace("\\", "/"))

        if deployed_paths is not None:
            for p in deployed_paths:
                if deployment_root is not None and p.is_absolute():
                    try:
                        rel_p = p.relative_to(deployment_root).as_posix()
                        rel_candidates.append(rel_p)
                        continue
                    except ValueError as e:
                        logger.debug(
                            "Path %s is outside deployment_root %s: %s",
                            p,
                            deployment_root,
                            e,
                        )
                rel_candidates.append(p.as_posix())

        for pattern in patterns:
            norm_pat = pattern.replace("\\", "/").strip("/")
            if not norm_pat:
                continue

            # 1. Check explicit manifest / deployed_paths candidates
            for cand in rel_candidates:
                if match_glob_pattern(cand.lower(), norm_pat.lower()):
                    if cand not in matched:
                        matched.append(cand)

            # 2. Check deployment_root on disk
            if deployment_root is not None and deployment_root.is_dir():
                has_glob = any(ch in norm_pat for ch in ("*", "?", "["))
                if not has_glob:
                    resolved = _resolve_case_insensitive_rel(deployment_root, norm_pat)
                    if resolved is not None:
                        rel_str = resolved.relative_to(deployment_root).as_posix()
                        if rel_str not in matched:
                            matched.append(rel_str)
                else:
                    try:
                        for hit in _iter_case_insensitive_glob(deployment_root, norm_pat):
                            rel_str = hit.relative_to(deployment_root).as_posix()
                            if rel_str not in matched:
                                matched.append(rel_str)
                    except OSError as e:
                        logger.debug(
                            "Error globbing pattern %s in %s: %s", norm_pat, deployment_root, e
                        )

        # Disambiguation guard for dual-platform frameworks (e.g. BepInEx):
        # If the rule targets a Windows proxy DLL (like winhttp), and the actual proxy DLL
        # was not matched, verify whether this is actually a Unix Doorstop deployment.
        target_dll_name = f"{rule.target_dll}.dll".lower()
        has_proxy_dll = any(m.lower().endswith(target_dll_name) for m in matched)
        if not has_proxy_dll and matched:
            unix_indicators = (
                "run_bepinex.sh",
                "start_game_bepinex.sh",
                "start_server_bepinex.sh",
                "libdoorstop",
            )
            has_unix_loader = any(
                any(ind in c.lower() for ind in unix_indicators) for c in rel_candidates
            )
            if not has_unix_loader and deployment_root is not None and deployment_root.is_dir():
                has_unix_loader = any(
                    _resolve_case_insensitive_rel(deployment_root, ind) is not None
                    for ind in (
                        "run_bepinex.sh",
                        "start_game_bepinex.sh",
                        "start_server_bepinex.sh",
                        "doorstop_libs/libdoorstop_x64.so",
                        "doorstop_libs/libdoorstop_x86.so",
                        "libdoorstop.so",
                    )
                )
            if has_unix_loader:
                # Unix Doorstop is handling mod loading, not a Windows proxy DLL
                return (False, [])

        return (len(matched) > 0, matched)

    def are_all_probes_present(self, rule: ProxyOverrideRule, deployment_root: Path | None) -> bool:
        """
        Check if ALL probe_patterns declared on `rule` are present in `deployment_root`.
        Used by FrameworkOnboardingCard to verify complete framework installation.
        """
        if deployment_root is None or not deployment_root.is_dir():
            return False
        if not rule.probe_patterns:
            return False

        for pattern in rule.probe_patterns:
            norm_pat = pattern.replace("\\", "/").strip("/")
            if not norm_pat:
                continue
            has_glob = any(ch in norm_pat for ch in ("*", "?", "["))
            if not has_glob:
                if _resolve_case_insensitive_rel(deployment_root, norm_pat) is None:
                    return False
            else:
                try:
                    if not _iter_case_insensitive_glob(deployment_root, norm_pat):
                        return False
                except OSError as e:
                    logger.debug(
                        "Glob failure on %s during probe: %s",
                        deployment_root,
                        e,
                    )
                    return False

        return True
