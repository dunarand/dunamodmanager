import logging
import re
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, ClassVar

from dunamodmanager.core.constants.archive import ARCHIVE_EXTENSIONS
from dunamodmanager.core.plugins.models import (
    ArchiveTransformRule,
    DeploymentRule,
    DeployOrderConfig,
    FrameworkOnboardingConfig,
    LaunchTarget,
    ProxyOverrideRule,
    TargetRootConfig,
    match_glob_pattern,
    normalize_steam_app_id,
)
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    DeploymentStrategy,
    HardlinkStrategy,
    IgnoreStrategy,
    SymlinkStrategy,
)

logger = logging.getLogger(__name__)

KNOWN_STOREFRONT_DOMAINS: tuple[str, ...] = ("nexus", "thunderstore")
_SAFE_STOREFRONT_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _normalize_domains(raw_domains: Any) -> dict[str, str | None]:
    """Normalize storefront domain mapping to lowercase keys and stripped values."""
    if not isinstance(raw_domains, dict):
        return {}
    normalized: dict[str, str | None] = {}
    for raw_key, raw_val in raw_domains.items():
        if raw_key is None:
            continue
        clean_key = str(raw_key).strip().lower()
        if not clean_key:
            continue
        if raw_val is None:
            normalized[clean_key] = None
        else:
            stripped = str(raw_val).strip()
            normalized[clean_key] = stripped if stripped else None
    return normalized


@dataclass
class BaseGamePlugin:
    """Base plugin defining behavior, structure validation, and deployment."""

    KNOWN_STOREFRONT_DOMAINS: ClassVar[tuple[str, ...]] = KNOWN_STOREFRONT_DOMAINS

    game_id: str
    domain_name: str
    display_name: str
    deployment_root: Path | None = None
    staging_root: Path | None = None
    exe_names: list[str] = field(default_factory=list)
    cover_url: str | None = None
    custom_cover_path: str | None = None
    steam_app_id: str | None = None
    domains: dict[str, str | None] = field(default_factory=dict)
    preferred_exe: str | None = None
    launch_method: str = "steam"
    deployment_rules: list[DeploymentRule] = field(default_factory=list)
    allowed_custom_folders: list[str] = field(default_factory=list)
    game_log_dirs: list[str] = field(default_factory=list)
    mod_log_dirs: list[str] = field(default_factory=list)
    deploy_order: DeployOrderConfig = field(default_factory=DeployOrderConfig)
    proxy_overrides: list[ProxyOverrideRule] = field(default_factory=list)
    archive_transforms: list[ArchiveTransformRule] = field(default_factory=list)
    framework_onboarding: FrameworkOnboardingConfig = field(
        default_factory=FrameworkOnboardingConfig
    )
    dismissed_framework_onboarding: bool = False
    dismissed_secondary_staging: bool = False
    ignored_dll_overrides: list[str] = field(default_factory=list)
    launch_targets: list[LaunchTarget] = field(default_factory=list)
    active_launch_target: str | None = None
    target_roots: dict[str, TargetRootConfig] = field(default_factory=dict)
    steam_native_depot: str | None = None
    internal_version: int = 1
    schema_version: int = 1
    custom_icon_path: str | None = None

    def __post_init__(self) -> None:
        normalized: dict[str, str | None] = {key: None for key in KNOWN_STOREFRONT_DOMAINS}
        normalized.update(_normalize_domains(self.domains))
        self.domains = normalized

    @property
    def nexus_domain(self) -> str | None:
        """Return the configured Nexus Mods domain slug, if any."""
        return self.get_storefront_domain("nexus")

    @property
    def thunderstore_community(self) -> str | None:
        """Return the configured Thunderstore community slug, if any."""
        return self.get_storefront_domain("thunderstore")

    @thunderstore_community.setter
    def thunderstore_community(self, value: str | None) -> None:
        """Set or clear the Thunderstore community slug in ``domains``."""
        if value is None:
            self.domains["thunderstore"] = None
        else:
            cleaned = str(value).strip()
            self.domains["thunderstore"] = cleaned if cleaned else None

    def get_storefront_domain(self, storefront: str) -> str | None:
        """Return the stripped non-empty domain slug for a storefront, or None."""
        key = str(storefront).strip().lower()
        if not key:
            return None
        raw = self.domains.get(key)
        if raw is None:
            return None
        cleaned = str(raw).strip()
        return cleaned if cleaned else None

    def get_storefront_url(self, storefront: str) -> str | None:
        """Return the canonical storefront web URL for this game, or None."""
        slug = self.get_storefront_domain(storefront)
        if not slug or not _SAFE_STOREFRONT_SLUG_RE.fullmatch(slug):
            return None
        key = str(storefront).strip().lower()
        if key == "nexus":
            return f"https://www.nexusmods.com/{slug}"
        if key == "thunderstore":
            return f"https://thunderstore.io/c/{slug}/"
        return None

    def configured_storefronts(self) -> list[str]:
        """Return storefronts with non-empty slugs in canonical order."""
        configured: list[str] = []
        for sf in KNOWN_STOREFRONT_DOMAINS:
            if self.get_storefront_domain(sf):
                configured.append(sf)
        for sf in self.domains:
            clean_sf = str(sf).strip().lower()
            if (
                clean_sf
                and clean_sf not in KNOWN_STOREFRONT_DOMAINS
                and self.get_storefront_domain(clean_sf)
            ):
                configured.append(clean_sf)
        return configured

    @property
    def is_configured(self) -> bool:
        """Check if the game plugin is configured with a valid deployment root on disk."""
        return bool(self.deployment_root and Path(self.deployment_root).exists())

    def get_effective_launch_targets(self) -> list[LaunchTarget]:
        """Returns declared launch targets or dynamically synthesizes default targets."""
        if self.launch_targets:
            targets = list(self.launch_targets)
            if not any(t.default for t in targets):
                targets[0].default = True
            return targets

        targets: list[LaunchTarget] = []
        method = (self.launch_method or "steam").lower()
        primary_exe = self.preferred_exe or (self.exe_names[0] if self.exe_names else None)

        if method == "steam":
            targets.append(
                LaunchTarget(
                    id="steam",
                    name=f"{self.display_name} (Steam)",
                    runner="steam",
                    steam_app_id=self.steam_app_id,
                    default=True,
                    requires_steam=True,
                )
            )
        elif method == "proton":
            targets.append(
                LaunchTarget(
                    id="proton",
                    name=f"{self.display_name} (Proton)",
                    runner="proton",
                    executable=primary_exe,
                    steam_app_id=self.steam_app_id,
                    default=True,
                    requires_steam=bool(self.steam_app_id),
                )
            )
            if self.steam_app_id:
                targets.append(
                    LaunchTarget(
                        id="vanilla",
                        name=f"{self.display_name} (Vanilla)",
                        runner="steam",
                        steam_app_id=self.steam_app_id,
                        default=False,
                        requires_steam=True,
                    )
                )
        elif method in ("direct", "native"):
            targets.append(
                LaunchTarget(
                    id=method,
                    name=f"{self.display_name} ({method.capitalize()})",
                    runner=method,
                    executable=primary_exe,
                    steam_app_id=self.steam_app_id,
                    default=True,
                    requires_steam=bool(self.steam_app_id),
                )
            )
            if self.steam_app_id:
                targets.append(
                    LaunchTarget(
                        id="vanilla",
                        name=f"{self.display_name} (Vanilla)",
                        runner="steam",
                        steam_app_id=self.steam_app_id,
                        default=False,
                        requires_steam=True,
                    )
                )
        else:
            targets.append(
                LaunchTarget(
                    id="default",
                    name=self.display_name,
                    runner=method,
                    executable=primary_exe,
                    steam_app_id=self.steam_app_id,
                    default=True,
                    requires_steam=bool(self.steam_app_id),
                )
            )

        return targets

    def get_deployment_rule(self, rel_path: Path) -> DeploymentRule | None:
        """Find the first matching deployment rule for a relative path."""
        rel_str = rel_path.as_posix()
        for rule in self.deployment_rules:
            if match_glob_pattern(rel_str, rule.pattern):
                return rule
        return None

    def uses_native_game_data(self, deployment_root: Path | None = None) -> bool:
        """Determine the data layout for the selected launch target."""
        targets = self.get_effective_launch_targets()
        target = next((t for t in targets if t.id == self.active_launch_target), None)
        if target is None:
            target = next(t for t in targets if t.default)
        if target.runner == "proton":
            return False
        if target.runner != "steam":
            executable = target.executable or self.preferred_exe
            return not executable or Path(executable).suffix.lower() != ".exe"

        from dunamodmanager.core.services.steam.vdf import SteamVdfService

        root = deployment_root or self.deployment_root
        root = root.resolve() if root else None
        app_id = target.steam_app_id or self.steam_app_id
        if app_id:
            tool = SteamVdfService().get_compatibility_tool(app_id, root)
            if tool:
                return tool.lower().startswith("steamlinuxruntime")
            if root is not None and self.steam_native_depot:
                installed = SteamVdfService.has_installed_depot(
                    root, app_id, self.steam_native_depot
                )
                if installed is not None:
                    return installed

        return root is not None and any(
            Path(exe).suffix.lower() != ".exe" and (root / exe).is_file() for exe in self.exe_names
        )

    @property
    def has_runtime_targets(self) -> bool:
        return any(root.native_target or root.proton_target for root in self.target_roots.values())

    def get_runtime_target_ids(
        self, deployment_root: Path | None = None, *, native: bool | None = None
    ) -> dict[str, str]:
        """Map each runtime-specific target ID to the active physical target."""
        if not self.has_runtime_targets:
            return {}
        if native is None:
            native = self.uses_native_game_data(deployment_root)
        selected: dict[str, str] = {}
        for root in self.target_roots.values():
            alternate = root.native_target or root.proton_target
            if alternate is not None:
                use_alternate = root.path is None and (native == bool(root.native_target))
                selected[root.id] = selected[alternate] = alternate if use_alternate else root.id
        return selected

    def resolve_target_roots(
        self, deployment_root: Path | None = None, *, read_only: bool = False
    ) -> dict[str, Path]:
        """Resolves all declared target roots to absolute paths on disk."""
        resolved: dict[str, Path] = {}
        root = deployment_root or self.deployment_root
        default_root = root.resolve() if root else None
        if default_root is not None:
            resolved["game_root"] = default_root

        if not self.target_roots:
            return resolved

        prefix_dir: Path | None = None
        try:
            from dunamodmanager.core.plugins.paths import find_proton_prefix

            prefix_dir = find_proton_prefix(self, allow_simulation=not read_only)
        except Exception as e:
            logger.debug("Failed finding proton prefix for target roots: %s", e)

        from dunamodmanager.core.plugins.paths import resolve_portable_path

        runtime_roots = {
            target_id
            for cfg in self.target_roots.values()
            if cfg.native_target or cfg.proton_target
            for target_id in (cfg.id, cfg.native_target, cfg.proton_target)
        }
        for root_id, root_cfg in self.target_roots.items():
            path = root_cfg.path or root_cfg.proton_path or root_cfg.native_path
            if not path and root_id in runtime_roots:
                continue
            if not path or root_id == "game_root":
                if default_root is not None:
                    resolved[root_id] = default_root
            else:
                target_path = resolve_portable_path(
                    path,
                    prefix_dir=prefix_dir,
                    deployment_root=default_root,
                )
                if target_path is not None:
                    resolved[root_id] = target_path

        return resolved

    def get_deployment_strategy(
        self, rel_path: Path, can_hardlink: bool = True
    ) -> DeploymentStrategy:
        """
        Determine deployment strategy for a file based on deployment_rules.
        If hardlink is specified but cannot be used (cross-device), falls back to rule.fallback.
        """
        rule = self.get_deployment_rule(rel_path)
        if rule is not None:
            strat = rule.strategy.lower().strip()
            if strat == "hardlink":
                if can_hardlink:
                    return HardlinkStrategy()
                fb = (rule.fallback or "symlink").lower().strip()
                if fb == "copy":
                    return CopyStrategy()
                return SymlinkStrategy()
            elif strat == "copy":
                return CopyStrategy()
            elif strat == "ignore":
                return IgnoreStrategy()
            elif strat == "symlink":
                return SymlinkStrategy()
            return SymlinkStrategy()

        return SymlinkStrategy()

    def _collect_deployment_target_metadata(self) -> tuple[list[str], set[str]]:
        """Extract clean target directories and identify which routes expect per-mod subfolders."""
        targets: set[str] = set()
        subfolder_preferred: set[str] = set()

        for rule in self.deployment_rules:
            if rule.strategy.lower().strip() == "ignore" or not rule.pattern:
                continue
            norm = rule.pattern.replace("\\", "/").strip().strip("/")
            if not norm:
                continue
            parts = PurePosixPath(norm).parts
            if not parts or parts[0].startswith(("*", "?", "[", ".", "{")):
                continue
            clean_parts: list[str] = []
            encountered_glob = False
            for part in parts:
                if any(ch in part for ch in ("*", "?", "[", "{")):
                    encountered_glob = True
                    break
                clean_parts.append(part)
            # Exact-file rules without wildcards (e.g. bin/x64/ReShade.ini or d3d11.dll)
            # target their parent directory rather than using the filename as a directory.
            if clean_parts and not encountered_glob and PurePosixPath(clean_parts[-1]).suffix:
                clean_parts = clean_parts[:-1]
            if clean_parts:
                targets.add("/".join(clean_parts))

        for trans in self.archive_transforms:
            for route in trans.route:
                raw_to = (route.to or "").replace("\\", "/").strip().strip("/")
                if not raw_to or raw_to.startswith("."):
                    continue
                parts = [p for p in raw_to.split("/") if p]
                prefix: list[str] = []
                has_placeholder = False
                for part in parts:
                    if "{" in part or "}" in part:
                        has_placeholder = True
                        break
                    if any(ch in part for ch in ("*", "?", "[")):
                        break
                    prefix.append(part)
                clean_dir = "/".join(prefix)
                if clean_dir and not clean_dir.startswith("."):
                    targets.add(clean_dir)
                if has_placeholder:
                    subfolder_preferred.add(clean_dir)

        for custom in self.allowed_custom_folders:
            clean_c = custom.replace("\\", "/").strip().strip("/")
            if clean_c and not clean_c.startswith("."):
                targets.add(clean_c)

        return sorted(targets), subfolder_preferred

    def get_suggested_deployment_targets(self) -> list[str]:
        """Extract unique target deployment directories from rules and archive transforms."""
        targets, _ = self._collect_deployment_target_metadata()
        return targets

    def get_subfolder_preferred_targets(self) -> set[str]:
        """Return target directories whose plugin transform routes expect per-mod subfolders."""
        _, subfolder_preferred = self._collect_deployment_target_metadata()
        return subfolder_preferred

    def validate_mod_structure(self, staged_dir: Path) -> list[str]:
        """
        Validates staged mod structure against deployment rules.
        Returns a sorted list of unrecognized items or nested archives.
        """
        if not staged_dir.exists():
            return []
        return self.check_mod_issues(staged_dir).get("unrecognized_items", [])

    def check_mod_issues(self, staged_dir: Path) -> dict[str, Any]:
        """
        Analyzes a staged mod directory for packaging and structural issues:
        - is_fomod: bool (whether a fomod/ directory is present)
        - nested_archives: list[str] (unextracted .zip, .7z, .rar files)
        - unrecognized_items: list[str] (unrecognized folders or root files)
        - has_deployable_files: bool (whether any valid files will be deployed)
        """
        issues: dict[str, Any] = {
            "is_fomod": False,
            "nested_archives": [],
            "unrecognized_items": [],
            "has_deployable_files": False,
        }

        if not staged_dir.exists():
            return issues

        issues["is_fomod"] = any(
            item.is_dir() and item.name.casefold() == "fomod" for item in staged_dir.iterdir()
        )

        all_allowed_patterns = [
            r.pattern
            for r in self.deployment_rules
            if not (r.pattern == "**" and r.strategy == "ignore")
        ]
        accepted_roots = {
            PurePath(pat).parts[0].casefold() for pat in all_allowed_patterns if PurePath(pat).parts
        }

        nested: set[str] = set()
        unrecognized: set[str] = set()

        try:
            # Inspect files using the same case-insensitive patterns as deployment.
            # Empty directories left behind by recipes do not deploy anything.
            for f in staged_dir.rglob("*"):
                if f.is_file():
                    rel_path = f.relative_to(staged_dir)
                    if any(part.startswith(".dmm_") for part in rel_path.parts):
                        continue
                    rel = rel_path.as_posix()
                    if f.name.lower().endswith(ARCHIVE_EXTENSIONS):
                        nested.add(f.name)
                        unrecognized.add(f.name)
                        continue

                    strat = self.get_deployment_strategy(rel_path)
                    if not isinstance(strat, IgnoreStrategy):
                        issues["has_deployable_files"] = True

                    matched = any(match_glob_pattern(rel, pat) for pat in all_allowed_patterns)
                    if not matched:
                        top_part = PurePath(rel).parts[0]
                        if top_part not in self.allowed_custom_folders:
                            if top_part.casefold() in accepted_roots:
                                unrecognized.add(rel)
                            else:
                                unrecognized.add(top_part)

        except Exception as e:
            logger.warning("Error checking mod structure in %s: %s", staged_dir, e)

        issues["nested_archives"] = sorted(list(nested))
        issues["unrecognized_items"] = sorted(list(unrecognized))
        return issues

    def to_dict(self) -> dict[str, Any]:
        """Convert plugin to dictionary suitable for JSON serialization."""
        return {
            "game_id": self.game_id,
            "domain_name": self.domain_name,
            "display_name": self.display_name,
            "deployment_root": (str(self.deployment_root) if self.deployment_root else None),
            "staging_root": (str(self.staging_root) if self.staging_root else None),
            "exe_names": list(self.exe_names),
            "preferred_exe": self.preferred_exe,
            "launch_method": self.launch_method,
            "cover_url": self.cover_url,
            "custom_cover_path": self.custom_cover_path,
            "custom_icon_path": self.custom_icon_path,
            "steam_app_id": self.steam_app_id,
            "steam_native_depot": self.steam_native_depot,
            "domains": {
                **{sf: self.get_storefront_domain(sf) for sf in KNOWN_STOREFRONT_DOMAINS},
                **{
                    clean_sf: self.get_storefront_domain(clean_sf)
                    for sf in self.domains
                    if (clean_sf := str(sf).strip().lower())
                    and clean_sf not in KNOWN_STOREFRONT_DOMAINS
                },
            },
            "target_roots": {
                root_id: root.to_dict() for root_id, root in self.target_roots.items()
            },
            "deployment_rules": [
                {
                    "pattern": r.pattern,
                    "strategy": r.strategy,
                    **({"fallback": r.fallback} if r.fallback else {}),
                    **({"target_root": r.target_root} if r.target_root != "game_root" else {}),
                }
                for r in self.deployment_rules
            ],
            "allowed_custom_folders": list(self.allowed_custom_folders),
            "game_log_dirs": list(self.game_log_dirs),
            "mod_log_dirs": list(self.mod_log_dirs),
            "deploy_order": self.deploy_order.to_dict(),
            "proxy_overrides": [p.to_dict() for p in self.proxy_overrides],
            "archive_transforms": [t.to_dict() for t in self.archive_transforms],
            "framework_onboarding": self.framework_onboarding.to_dict(),
            "dismissed_framework_onboarding": self.dismissed_framework_onboarding,
            "dismissed_secondary_staging": self.dismissed_secondary_staging,
            "ignored_dll_overrides": list(self.ignored_dll_overrides),
            "launch_targets": [t.to_dict() for t in self.launch_targets],
            "active_launch_target": self.active_launch_target,
            "internal_version": self.internal_version,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BaseGamePlugin":
        raw_dep_root = data.get("deployment_root")
        dep_root = Path(raw_dep_root) if raw_dep_root else None
        if dep_root is not None and not dep_root.is_absolute():
            raise ValueError(f"deployment_root must be an absolute path: '{raw_dep_root}'")
        raw_st_root = data.get("staging_root")
        st_root = Path(raw_st_root) if raw_st_root else None
        if st_root is not None and not st_root.is_absolute():
            raise ValueError(f"staging_root must be an absolute path: '{raw_st_root}'")
        steam_app_id = normalize_steam_app_id(data.get("steam_app_id"))
        custom_icon_path = data.get("custom_icon_path")

        target_roots: dict[str, TargetRootConfig] = {}
        raw_target_roots = data.get("target_roots")
        if isinstance(raw_target_roots, dict):
            for root_id, root_cfg in raw_target_roots.items():
                if not isinstance(root_id, str) or not root_id.strip():
                    continue
                if isinstance(root_cfg, dict):
                    target_roots[root_id] = TargetRootConfig.from_dict({**root_cfg, "id": root_id})
                elif isinstance(root_cfg, TargetRootConfig):
                    target_roots[root_id] = replace(root_cfg, id=root_id)
        elif isinstance(raw_target_roots, list):
            for item in raw_target_roots:
                if isinstance(item, dict):
                    raw_id = item.get("id")
                    if isinstance(raw_id, str) and raw_id.strip():
                        target_roots[raw_id] = TargetRootConfig.from_dict(item)

        rules: list[DeploymentRule] = []
        for r in data.get("deployment_rules", []):
            if isinstance(r, dict) and "pattern" in r and "strategy" in r:
                rules.append(
                    DeploymentRule(
                        pattern=r["pattern"],
                        strategy=r["strategy"],
                        fallback=r.get("fallback"),
                        target_root=str(r.get("target_root") or "game_root"),
                    )
                )
        deploy_order = DeployOrderConfig.from_dict(data.get("deploy_order"))
        proxy_overrides: list[ProxyOverrideRule] = []
        for p in data.get("proxy_overrides", []):
            if isinstance(p, dict) and p.get("id") and p.get("target_dll"):
                proxy_overrides.append(ProxyOverrideRule.from_dict(p))

        archive_transforms: list[ArchiveTransformRule] = []
        for t in data.get("archive_transforms", []):
            if isinstance(t, dict) and t.get("id"):
                archive_transforms.append(ArchiveTransformRule.from_dict(t))

        raw_onboarding = data.get("framework_onboarding")
        framework_onboarding = FrameworkOnboardingConfig.from_dict(raw_onboarding)

        ignored_dlls = [
            str(d).strip().lower().removesuffix(".dll")
            for d in data.get("ignored_dll_overrides", [])
            if str(d).strip()
        ]
        raw_ts_comm = data.get("thunderstore_community")
        ts_community = str(raw_ts_comm).strip() or None if raw_ts_comm is not None else None
        domain_name_str = str(data.get("domain_name", "") or "").strip()
        raw_domains = data.get("domains")
        if isinstance(raw_domains, dict):
            domains = _normalize_domains(raw_domains)
            if "thunderstore_community" in data and "thunderstore" not in domains:
                domains["thunderstore"] = ts_community
            for sf in KNOWN_STOREFRONT_DOMAINS:
                domains.setdefault(sf, None)
        else:
            domains = {
                "nexus": (
                    domain_name_str
                    if domain_name_str and domain_name_str.lower() != "generic"
                    else None
                ),
                "thunderstore": ts_community,
            }
        launch_targets = [
            LaunchTarget.from_dict(t)
            for t in data.get("launch_targets", [])
            if isinstance(t, dict) and t.get("id")
        ]
        active_launch_target = (
            str(data["active_launch_target"]).strip() if data.get("active_launch_target") else None
        )
        return cls(
            game_id=data.get("game_id", ""),
            domain_name=data.get("domain_name", ""),
            display_name=data.get("display_name", ""),
            deployment_root=dep_root,
            staging_root=st_root,
            exe_names=list(data.get("exe_names", [])),
            preferred_exe=data.get("preferred_exe"),
            launch_method=str(data.get("launch_method", "steam")),
            cover_url=data.get("cover_url"),
            custom_cover_path=data.get("custom_cover_path"),
            custom_icon_path=custom_icon_path if isinstance(custom_icon_path, str) else None,
            steam_app_id=steam_app_id,
            steam_native_depot=normalize_steam_app_id(data.get("steam_native_depot")),
            domains=domains,
            deployment_rules=rules,
            allowed_custom_folders=list(data.get("allowed_custom_folders", [])),
            game_log_dirs=list(data.get("game_log_dirs", [])),
            mod_log_dirs=list(data.get("mod_log_dirs", [])),
            deploy_order=deploy_order,
            proxy_overrides=proxy_overrides,
            archive_transforms=archive_transforms,
            framework_onboarding=framework_onboarding,
            dismissed_framework_onboarding=bool(data.get("dismissed_framework_onboarding", False)),
            dismissed_secondary_staging=bool(data.get("dismissed_secondary_staging", False)),
            ignored_dll_overrides=ignored_dlls,
            launch_targets=launch_targets,
            active_launch_target=active_launch_target,
            target_roots=target_roots,
            internal_version=int(data.get("internal_version", 1)),
            schema_version=int(data.get("schema_version", 1)),
        )

    @classmethod
    def generic(
        cls, game_id: str = "Generic Game", domain_name: str = "generic"
    ) -> "BaseGamePlugin":
        """Returns a generic fallback plugin configuration."""
        return cls(
            game_id=game_id,
            domain_name=domain_name,
            display_name=game_id,
            exe_names=[],
            preferred_exe=None,
            launch_method="steam",
            cover_url=None,
            custom_cover_path=None,
            steam_app_id=None,
            domains={"nexus": None, "thunderstore": None},
            deployment_rules=[
                DeploymentRule(pattern="fomod/**", strategy="ignore"),
                DeploymentRule(pattern="*.txt", strategy="ignore"),
                DeploymentRule(pattern="*.md", strategy="ignore"),
                DeploymentRule(pattern="*.pdf", strategy="ignore"),
                DeploymentRule(pattern="*.url", strategy="ignore"),
                DeploymentRule(pattern="**", strategy="hardlink", fallback="symlink"),
            ],
            allowed_custom_folders=[],
            game_log_dirs=[],
            mod_log_dirs=[],
            deploy_order=DeployOrderConfig(),
            archive_transforms=[],
            launch_targets=[],
            active_launch_target=None,
            target_roots={},
            internal_version=1,
            schema_version=1,
        )
