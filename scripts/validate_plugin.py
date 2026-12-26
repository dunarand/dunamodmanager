#!/usr/bin/env python3
"""Standalone validator for dunamodmanager game plugins.

Validates game.yaml, troubleshoot.yaml, and tools.yaml against
expected schemas and deployment rules.

Usage:
    python scripts/validate_plugin.py <path_to_plugin_dir>
    python scripts/validate_plugin.py --all
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    print("Error: PyYAML is required. Run 'pip install pyyaml'.", file=sys.stderr)
    sys.exit(1)

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "src" / "dunamodmanager" / "configs" / "plugins"

VALID_STRATEGIES = {"symlink", "hardlink", "copy", "ignore"}
VALID_DEPLOY_ORDER_STRATEGIES = {
    "prefix_rename",
    "plugins_txt",
    "none",
    "text_lines",
    "xml_manifest",
    "lsx_manifest",
    "sequential_index",
}
VALID_DEPLOY_ORDER_RULES = {"last_wins", "first_wins"}

VALID_GAME_YAML_KEYS = {
    "schema_version",
    "game_id",
    "domain_name",
    "display_name",
    "deployment_root",
    "staging_root",
    "exe_names",
    "cover_url",
    "custom_cover_path",
    "custom_icon_path",
    "steam_app_id",
    "steam_native_depot",
    "domains",
    "thunderstore_community",
    "preferred_exe",
    "launch_method",
    "deployment_rules",
    "allowed_custom_folders",
    "game_log_dirs",
    "mod_log_dirs",
    "deploy_order",
    "proxy_overrides",
    "archive_transforms",
    "framework_onboarding",
    "dismissed_framework_onboarding",
    "dismissed_secondary_staging",
    "ignored_dll_overrides",
    "launch_targets",
    "active_launch_target",
    "target_roots",
    "internal_version",
}

VALID_DEPLOYMENT_RULE_KEYS = {
    "pattern",
    "strategy",
    "fallback",
    "target_root",
}

VALID_TARGET_ROOT_KEYS = {
    "id",
    "label",
    "path",
    "default",
    "proton_path",
    "native_target",
    "native_path",
    "proton_target",
}

VALID_DEPLOY_ORDER_KEYS = {
    "enabled",
    "strategy",
    "rule",
    "target_patterns",
    "prefix_format",
    "tail_prefix_format",
    "step_size",
    "output_file",
    "proton_output_file",
    "native_output_file",
    "backup_retention",
    "entry_mapping",
    "sequence_format",
    "auto_detect_base_index",
    "default_start_index",
    "companion_extensions",
    "plugins_txt_path",
    "loadorder_txt_path",
    "ccc_file_path",
    "data_subdir",
    "prefix_active_asterisk",
    "sync_file_timestamps",
    "light_plugins_supported",
    "medium_plugins_supported",
    "bethesda_header_format",
    "full_plugin_limit",
    "light_plugin_limit",
    "medium_plugin_limit",
    "hardcoded_masters",
    "optional_masters",
    "conflicting_order_files",
}

VALID_PROXY_OVERRIDE_KEYS = {
    "id",
    "name",
    "target_dll",
    "override_type",
    "probe_patterns",
    "description",
    "url",
    "mod_ids",
}

VALID_FRAMEWORK_ONBOARDING_KEYS = {
    "enabled",
    "rule_id",
    "framework_id",
    "title",
    "description",
    "docs_url",
    "framework_name",
    "checks",
}

VALID_LAUNCH_METHODS = {
    "steam",
    "proton",
    "direct",
    "native",
}

VALID_LAUNCH_RUNNER_TYPES = {
    "steam",
    "proton",
    "native",
    "direct",
}

VALID_LAUNCH_TARGET_KEYS = {
    "id",
    "name",
    "runner",
    "executable",
    "command_args",
    "working_dir",
    "steam_app_id",
    "default",
    "requires_steam",
    "env_vars",
    "description",
    "pre_launch_tools",
}

VALID_ACTION_TOOLS = {
    "parse_game_logs",
    "verify_deployments",
    "check_dependencies",
    "analyze_dependencies",
    "check_conflicts",
    "scan_conflicts",
    "capture_snapshot",
    "create_snapshot",
    "snapshot",
    "init_snapshot",
}

TROUBLESHOOT_STEP_FIELDS = {
    "question": {"options": list},
    "action": {"tool": str, "params": dict, "next": str, "default_next": str},
    "branch": {"conditions": list, "default_next": str},
    "bisector": {
        "mode": str,
        "exclude_tiers": list,
        "preserve_dependencies": bool,
        "initial_conflict_check": bool,
        "depends_on": object,
        "path_patterns": object,
        "filter_rules": dict,
        "filters": dict,
        "on_complete": str,
    },
    "custom_python": {"module": str, "function": str, "fallback_next": str},
    "resolution": {"severity": str, "actions": list},
    "snapshot": {"next": str, "default_next": str},
}


def _field_types(data: dict[str, Any], context: str, fields: dict[str, type]) -> list[str]:
    """Check supplied primitive fields before their runtime parsers consume them."""
    errors = []
    for name, expected in fields.items():
        if name in data and (
            not isinstance(data[name], expected)
            or (expected is int and isinstance(data[name], bool))
        ):
            errors.append(f"{context}.{name} must be a {expected.__name__}")
    return errors


def _closed_fields(data: dict[str, Any], context: str, fields: dict[str, type]) -> list[str]:
    return _field_types(data, context, fields) + [
        f"{context} contains unknown field {key!r}" for key in data if key not in fields
    ]


def _string_list(value: Any, context: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        return [f"{context} must be a list of non-empty strings"]
    return []


def _read_mapping(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        content = yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark or error.context_mark
        location = f"{path}:{mark.line + 1}:{mark.column + 1}" if mark else str(path)
        return None, [f"{location}: error: {error.problem or error.context or error}"]
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        return None, [f"{path}: error: Cannot read YAML: {error}"]
    if not isinstance(content, dict):
        return None, [f"{path.name} root must be a mapping (dict)"]
    return content, []


def _validate_target_roots(value: Any) -> tuple[set[str], list[str]]:
    root_ids = {"game_root"}
    errors: list[str] = []
    alternate_targets: dict[str, tuple[str, str]] = {}
    used_alternates: set[str] = set()
    paths_by_root: dict[str, Any] = {}
    if value is None:
        return root_ids, errors
    if isinstance(value, dict):
        entries = [(f"target_roots[{key!r}]", key, root) for key, root in value.items()]
    elif isinstance(value, list):
        entries = [
            (f"target_roots[{index}]", root.get("id") if isinstance(root, dict) else None, root)
            for index, root in enumerate(value)
        ]
    else:
        return root_ids, ["'target_roots' must be a dict or list"]

    for context, root_id, root in entries:
        if not isinstance(root, dict):
            errors.append(f"{context} must be a dict")
            continue
        if not isinstance(root_id, str) or not root_id.strip():
            errors.append(f"{context} missing or invalid string 'id'")
        elif root_id in root_ids:
            errors.append(f"{context} duplicates target_roots id {root_id!r}")
        else:
            root_ids.add(root_id)
            paths_by_root[root_id] = root.get("path")
        for key in root.keys() - VALID_TARGET_ROOT_KEYS:
            errors.append(f"{context} contains unknown field '{key}'")
        if not isinstance(root.get("label"), str) or not root["label"].strip():
            errors.append(f"{context} missing required non-empty string 'label'")
        if root.get("path") is not None and not isinstance(root["path"], str):
            errors.append(f"{context}.path must be a string or null")
        for field in ("proton_path", "native_path"):
            path = root.get(field)
            if path is not None and (not isinstance(path, str) or not path.strip()):
                errors.append(f"{context}.{field} must be a non-empty string or null")
        for field, path_field in (
            ("native_target", "proton_path"),
            ("proton_target", "native_path"),
        ):
            alternate = root.get(field)
            if alternate is None:
                continue
            if not root.get(path_field):
                errors.append(f"{context}.{field} requires {path_field}")
            if (
                not isinstance(alternate, str)
                or not alternate.strip()
                or not isinstance(root_id, str)
            ):
                errors.append(f"{context}.{field} must name a different target root")
            elif (
                alternate in {"game_root", root_id}
                or alternate in used_alternates
                or root_id in alternate_targets
            ):
                errors.append(f"{context}.{field} must name a distinct non-game target root")
            else:
                alternate_targets[root_id] = (field, alternate)
                used_alternates.add(alternate)
        if "default" in root and not isinstance(root["default"], bool):
            errors.append(f"{context}.default must be a boolean")
    for root_id, (field, alternate) in alternate_targets.items():
        if alternate not in root_ids or alternate in alternate_targets:
            errors.append(
                f"target_roots[{root_id!r}].{field} must name a declared leaf target root"
            )
        elif (
            not isinstance(paths_by_root.get(alternate), str)
            or not paths_by_root[alternate].strip()
        ):
            errors.append(f"target_roots[{alternate!r}].path must specify the alternate location")
    return root_ids, errors


def _validate_pre_launch_tools(path: Path, references: list[tuple[int, str]]) -> list[str]:
    if not references:
        return []
    tools_path = path.with_name("tools.yaml")
    tools, errors = _read_mapping(tools_path) if tools_path.exists() else ({}, [])
    if tools is None:
        return errors
    presets = tools.get("tools", [])
    preset_ids = {
        preset["id"].strip()
        for preset in (presets if isinstance(presets, list) else [])
        if isinstance(preset, dict) and isinstance(preset.get("id"), str)
    }
    return [
        f"launch_targets[{index}].pre_launch_tools references unknown preset {preset_id!r} in tools.yaml"
        for index, preset_id in references
        if preset_id not in preset_ids
    ]


def validate_game_yaml(path: Path) -> list[str]:
    """Validate game.yaml schema and deployment rules."""
    errors: list[str] = []
    if not path.is_file():
        return [f"Missing required file: {path.name}"]

    content, errors = _read_mapping(path)
    if content is None:
        return errors

    errors.extend(
        _field_types(
            content,
            path.name,
            {
                "deployment_rules": list,
                "proxy_overrides": list,
                "archive_transforms": list,
                "launch_targets": list,
                "internal_version": int,
            },
        )
    )
    for field in (
        "exe_names",
        "allowed_custom_folders",
        "game_log_dirs",
        "mod_log_dirs",
        "ignored_dll_overrides",
    ):
        if field in content:
            errors.extend(_string_list(content[field], field))
    for field in ("deployment_root", "staging_root", "steam_app_id", "custom_icon_path"):
        if content.get(field) is not None and not isinstance(content[field], str):
            errors.append(f"{field} must be a string or null")
    for field in ("steam_app_id", "custom_icon_path"):
        if isinstance(content.get(field), str) and not content[field].strip():
            errors.append(f"{field} must be a non-empty string or null")

    # Check for unknown top-level keys
    for key in content:
        if key not in VALID_GAME_YAML_KEYS:
            errors.append(f"{path.name} contains unknown field '{key}'")

    schema_ver = content.get("schema_version")
    if schema_ver is None:
        errors.append(f"Missing required 'schema_version' field in {path.name}")
    elif type(schema_ver) is not int or schema_ver < 1:
        errors.append(f"'schema_version' in {path.name} must be a positive integer")

    for field in ("game_id", "domain_name", "display_name"):
        val = content.get(field)
        if not val or not isinstance(val, str):
            errors.append(f"Missing or invalid required string field '{field}' in {path.name}")

    if "domains" in content:
        domains = content.get("domains")
        if not isinstance(domains, dict):
            errors.append(f"'domains' in {path.name} must be a dict")
        else:
            for k, v in domains.items():
                if not isinstance(k, str) or not re.fullmatch(r"[a-z0-9_-]+", k):
                    errors.append(
                        f"'domains' key {k!r} in {path.name} must be a non-empty lowercase string matching ^[a-z0-9_-]+$"
                    )
                if v is not None and (
                    not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", v)
                ):
                    errors.append(
                        f"domains[{k!r}] in {path.name} must be null or a valid slug matching ^[A-Za-z0-9_-]+$"
                    )

    ts_comm = content.get("thunderstore_community")
    if ts_comm is not None and (not isinstance(ts_comm, str) or not ts_comm.strip()):
        errors.append(f"'thunderstore_community' in {path.name} must be null or a non-empty string")

    native_depot = content.get("steam_native_depot")
    if native_depot is not None and (
        not isinstance(native_depot, str) or not native_depot.isdecimal()
    ):
        errors.append(f"'steam_native_depot' in {path.name} must be a numeric string or null")

    root_ids, root_errors = _validate_target_roots(content.get("target_roots"))
    errors.extend(root_errors)
    rules = content.get("deployment_rules")
    if rules is not None:
        if not isinstance(rules, list):
            errors.append(f"'deployment_rules' in {path.name} must be a list")
        else:
            for i, rule in enumerate(rules):
                if not isinstance(rule, dict):
                    errors.append(f"deployment_rules[{i}] must be a dict")
                    continue
                for k in rule:
                    if k not in VALID_DEPLOYMENT_RULE_KEYS:
                        errors.append(f"deployment_rules[{i}] contains unknown field '{k}'")
                if "pattern" not in rule:
                    errors.append(f"deployment_rules[{i}] missing required 'pattern'")
                else:
                    pat = rule.get("pattern")
                    if not isinstance(pat, str) or not pat.strip():
                        errors.append(f"deployment_rules[{i}] 'pattern' must be a non-empty string")
                    elif "\0" in pat:
                        errors.append(f"deployment_rules[{i}] 'pattern' contains invalid null byte")

                strat = rule.get("strategy")
                if not isinstance(strat, str) or strat not in VALID_STRATEGIES:
                    errors.append(
                        f"deployment_rules[{i}] invalid strategy '{strat}'. "
                        f"Must be one of: {', '.join(sorted(VALID_STRATEGIES))}"
                    )
                fallback = rule.get("fallback")
                if fallback is not None and (
                    not isinstance(fallback, str) or fallback not in VALID_STRATEGIES
                ):
                    errors.append(f"deployment_rules[{i}] invalid fallback strategy '{fallback}'.")
                tr = rule.get("target_root")
                if tr is not None and (not isinstance(tr, str) or not tr.strip()):
                    errors.append(f"deployment_rules[{i}] 'target_root' must be a non-empty string")
                elif isinstance(tr, str) and tr not in root_ids:
                    errors.append(
                        f"deployment_rules[{i}].target_root references unknown root {tr!r}"
                    )

    deploy_order = content.get("deploy_order")
    if deploy_order is not None:
        if not isinstance(deploy_order, dict):
            errors.append(f"'deploy_order' in {path.name} must be a dict")
        else:
            for k in deploy_order:
                if k not in VALID_DEPLOY_ORDER_KEYS:
                    errors.append(f"deploy_order contains unknown field '{k}'")
            strat = deploy_order.get("strategy")
            if strat is not None and (
                not isinstance(strat, str) or strat not in VALID_DEPLOY_ORDER_STRATEGIES
            ):
                errors.append(
                    f"'deploy_order.strategy' in {path.name} invalid '{strat}'. "
                    f"Must be one of: {', '.join(sorted(VALID_DEPLOY_ORDER_STRATEGIES))}"
                )
            do_rule = deploy_order.get("rule")
            if do_rule is not None and (
                not isinstance(do_rule, str) or do_rule not in VALID_DEPLOY_ORDER_RULES
            ):
                errors.append(
                    f"'deploy_order.rule' in {path.name} invalid '{do_rule}'. "
                    f"Must be one of: {', '.join(sorted(VALID_DEPLOY_ORDER_RULES))}"
                )
            target_patterns = deploy_order.get("target_patterns")
            if target_patterns is not None:
                if not isinstance(target_patterns, list) or not all(
                    isinstance(p, str) and p.strip() for p in target_patterns
                ):
                    errors.append(
                        f"'deploy_order.target_patterns' in {path.name} must be a list of non-empty strings"
                    )
            seq_fmt = deploy_order.get("sequence_format")
            if seq_fmt is not None:
                if not isinstance(seq_fmt, str) or not seq_fmt.strip():
                    errors.append(
                        f"'deploy_order.sequence_format' in {path.name} must be a non-empty string"
                    )
                elif "{index" not in seq_fmt:
                    errors.append(
                        f"'deploy_order.sequence_format' in {path.name} must contain '{{index}}'"
                    )
            auto_base = deploy_order.get("auto_detect_base_index")
            if auto_base is not None and not isinstance(auto_base, bool):
                errors.append(
                    f"'deploy_order.auto_detect_base_index' in {path.name} must be a boolean"
                )
            start_idx = deploy_order.get("default_start_index")
            if start_idx is not None and (not isinstance(start_idx, int) or start_idx < 0):
                errors.append(
                    f"'deploy_order.default_start_index' in {path.name} must be a non-negative integer"
                )
            comp_exts = deploy_order.get("companion_extensions")
            if comp_exts is not None:
                if not isinstance(comp_exts, list) or not all(
                    isinstance(ext, str) and ext.strip() for ext in comp_exts
                ):
                    errors.append(
                        f"'deploy_order.companion_extensions' in {path.name} must be a list of non-empty strings"
                    )
            errors.extend(
                _field_types(
                    deploy_order,
                    "deploy_order",
                    {
                        "enabled": bool,
                        "step_size": int,
                        "backup_retention": int,
                        "default_start_index": int,
                        "entry_mapping": dict,
                        "proton_output_file": str,
                        "native_output_file": str,
                        "prefix_format": str,
                        "tail_prefix_format": str,
                        "data_subdir": str,
                        "prefix_active_asterisk": bool,
                        "sync_file_timestamps": bool,
                        "light_plugins_supported": bool,
                        "medium_plugins_supported": bool,
                        "full_plugin_limit": int,
                        "light_plugin_limit": int,
                        "medium_plugin_limit": int,
                    },
                )
            )
            for field, minimum in (
                ("step_size", 1),
                ("backup_retention", 0),
                ("full_plugin_limit", 0),
                ("light_plugin_limit", 0),
                ("medium_plugin_limit", 0),
            ):
                value = deploy_order.get(field)
                if type(value) is int and value < minimum:
                    errors.append(f"deploy_order.{field} must be at least {minimum}")
            if "bethesda_header_format" in deploy_order and deploy_order[
                "bethesda_header_format"
            ] not in ("classic", "starfield"):
                errors.append("deploy_order.bethesda_header_format must be classic or starfield")
            for field in ("hardcoded_masters", "optional_masters"):
                if field in deploy_order:
                    errors.extend(_string_list(deploy_order[field], f"deploy_order.{field}"))
            if "conflicting_order_files" in deploy_order:
                errors.extend(
                    _string_list(
                        deploy_order["conflicting_order_files"],
                        "deploy_order.conflicting_order_files",
                    )
                )

    proxy_overrides = content.get("proxy_overrides")
    known_rule_ids: set[str] = set()
    if proxy_overrides is not None:
        if not isinstance(proxy_overrides, list):
            errors.append(f"'proxy_overrides' in {path.name} must be a list")
        else:
            for i, item in enumerate(proxy_overrides):
                if not isinstance(item, dict):
                    errors.append(f"proxy_overrides[{i}] must be a dict")
                    continue
                for k in item:
                    if k not in VALID_PROXY_OVERRIDE_KEYS:
                        errors.append(f"proxy_overrides[{i}] contains unknown field '{k}'")
                for req_key in ("id", "name", "target_dll"):
                    val = item.get(req_key)
                    if not val or not isinstance(val, str) or not val.strip():
                        errors.append(
                            f"proxy_overrides[{i}] missing or invalid string field '{req_key}'"
                        )
                rule_id = item.get("id")
                if isinstance(rule_id, str) and rule_id.strip():
                    known_rule_ids.add(rule_id.strip())
                probes = item.get("probe_patterns")
                if "probe_patterns" in item and probes is None:
                    errors.append(f"proxy_overrides[{i}].probe_patterns must be a list")
                if probes is not None:
                    if not isinstance(probes, list) or not all(
                        isinstance(p, str) and p.strip() for p in probes
                    ):
                        errors.append(
                            f"proxy_overrides[{i}] 'probe_patterns' must be a list of non-empty strings"
                        )

    onboarding = content.get("framework_onboarding")
    if onboarding is not None:
        if not isinstance(onboarding, dict):
            errors.append(f"'framework_onboarding' in {path.name} must be a dict")
        else:
            for k in onboarding:
                if k not in VALID_FRAMEWORK_ONBOARDING_KEYS:
                    errors.append(f"framework_onboarding contains unknown field '{k}'")
            checks = onboarding.get("checks")
            if "checks" in onboarding:
                if not isinstance(checks, list) or not all(
                    isinstance(check, dict) for check in checks
                ):
                    errors.append("framework_onboarding.checks must be a list of mappings")
            enabled = onboarding.get("enabled", False)
            if not isinstance(enabled, bool):
                errors.append(f"framework_onboarding.enabled in {path.name} must be a boolean")
            elif enabled:
                rule_id = onboarding.get("rule_id") or onboarding.get("framework_id")
                if not rule_id or not isinstance(rule_id, str) or not rule_id.strip():
                    errors.append(
                        f"framework_onboarding in {path.name} requires 'rule_id' when enabled"
                    )
                elif rule_id.strip() not in known_rule_ids and not (
                    isinstance(onboarding.get("checks"), list)
                    and any(
                        isinstance(check, dict)
                        and isinstance(check.get("target_dll"), str)
                        and check["target_dll"].strip()
                        for check in onboarding["checks"]
                    )
                ):
                    errors.append(
                        f"framework_onboarding.rule_id '{rule_id}' not found in proxy_overrides"
                    )

    archive_transforms = content.get("archive_transforms")
    if archive_transforms is not None:
        from dunamodmanager.core.plugins.archive_transforms import validate_archive_transforms

        errors.extend(
            validate_archive_transforms(
                archive_transforms,
                source_name=path.name,
                prefix="archive_transforms",
            )
        )

    launch_method = content.get("launch_method")
    if launch_method is not None and (
        not isinstance(launch_method, str) or launch_method not in VALID_LAUNCH_METHODS
    ):
        errors.append(
            f"'launch_method' in {path.name} invalid '{launch_method}'. "
            f"Must be one of: {', '.join(sorted(VALID_LAUNCH_METHODS))}"
        )

    launch_targets = content.get("launch_targets")
    known_target_ids: set[str] = set()
    required_tools: list[tuple[int, str]] = []
    if launch_targets is not None:
        if not isinstance(launch_targets, list):
            errors.append(f"'launch_targets' in {path.name} must be a list")
        else:
            for i, target in enumerate(launch_targets):
                if not isinstance(target, dict):
                    errors.append(f"launch_targets[{i}] must be a dict")
                    continue
                for k in target:
                    if k not in VALID_LAUNCH_TARGET_KEYS:
                        errors.append(f"launch_targets[{i}] contains unknown field '{k}'")
                for req_key in ("id", "name"):
                    val = target.get(req_key)
                    if not val or not isinstance(val, str) or not val.strip():
                        errors.append(
                            f"launch_targets[{i}] missing or invalid string field '{req_key}'"
                        )
                target_id = target.get("id")
                if isinstance(target_id, str) and target_id.strip():
                    clean_id = target_id.strip()
                    if clean_id in known_target_ids:
                        errors.append(f"launch_targets[{i}] duplicate target id '{clean_id}'")
                    known_target_ids.add(clean_id)
                runner = target.get("runner")
                if runner is not None and (
                    not isinstance(runner, str) or runner not in VALID_LAUNCH_RUNNER_TYPES
                ):
                    errors.append(
                        f"launch_targets[{i}] invalid runner '{runner}'. "
                        f"Must be one of: {', '.join(sorted(VALID_LAUNCH_RUNNER_TYPES))}"
                    )
                env_vars = target.get("env_vars")
                if env_vars is not None and not isinstance(env_vars, dict):
                    errors.append(f"launch_targets[{i}] 'env_vars' must be a dict")
                preparation = target.get("pre_launch_tools", [])
                if (
                    not isinstance(preparation, list)
                    or any(not isinstance(item, str) or not item.strip() for item in preparation)
                    or len(set(preparation)) != len(preparation)
                ):
                    errors.append(
                        f"launch_targets[{i}] 'pre_launch_tools' must be unique non-empty preset IDs"
                    )
                else:
                    required_tools.extend((i, tool_id) for tool_id in preparation)
    errors.extend(_validate_pre_launch_tools(path, required_tools))

    active_target = content.get("active_launch_target")
    if active_target is not None:
        if not isinstance(active_target, str) or not active_target.strip():
            errors.append(
                f"'active_launch_target' in {path.name} must be null or a non-empty string"
            )
        else:
            # Runtime synthesizes targets only when no explicit targets are declared.
            effective_ids = set(known_target_ids)
            if not launch_targets:
                method = launch_method if isinstance(launch_method, str) else "steam"
                effective_ids.add(method or "steam")
                if content.get("steam_app_id") and method in {"proton", "direct", "native"}:
                    effective_ids.add("vanilla")
            if active_target.strip() not in effective_ids:
                errors.append(
                    f"'active_launch_target' '{active_target}' in {path.name} does not match any declared target id or supported synthesized target in 'launch_targets'"
                )

    return errors


def _validate_bisector_filters(data: dict[str, Any], context: str) -> list[str]:
    errors = []
    for name, accepted in (("depends_on", (str, int, list)), ("path_patterns", (str, list))):
        value = data.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, accepted)):
            errors.append(f"{context}.{name} must be a supported scalar or list")
    return errors


def _validate_step_items(items: Any, field: str, context: str, steps: dict[str, Any]) -> list[str]:
    from dunamodmanager.core.troubleshooting.models import ResolutionActionType

    if not isinstance(items, list):
        return []
    fields = {
        "options": {
            "id": str,
            "label": str,
            "text": str,
            "icon": str,
            "description": str,
            "next": str,
            "set_state": dict,
        },
        "conditions": {
            "check": str,
            "next": str,
            "signature": str,
            "key": str,
            "value": object,
            "operator": str,
        },
        "actions": {
            "type": str,
            "label": str,
            "title": str,
            "description": str,
            "target": object,
            "url": object,
            "enabled": bool,
            "payload": dict,
        },
    }
    errors = []
    option_ids: set[str] = set()
    for index, item in enumerate(items):
        location = f"{context}.{field}[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{location} must be a mapping")
            continue
        errors.extend(_closed_fields(item, location, fields[field]))
        if field == "actions":
            action_type = item.get("type")
            normalized_action = action_type.strip().lower() if isinstance(action_type, str) else ""
            if normalized_action not in {member.value for member in ResolutionActionType}:
                errors.append(f"{location}.type must be a supported resolution action")
            for name in ("target", "url"):
                value = item.get(name)
                if value is not None and not isinstance(value, str):
                    errors.append(f"{location}.{name} must be a string or null")
            if normalized_action == ResolutionActionType.NAVIGATE_VIEW.value:
                nav_target = item.get("target")
                if not isinstance(nav_target, str) or not nav_target.strip():
                    errors.append(
                        f"{location}.target must be a non-empty string for navigate_view actions"
                    )
            continue
        target = item.get("next")
        if not isinstance(target, str) or target not in steps:
            errors.append(f"{location}.next must reference a defined step")
        if field == "options":
            option_id = item.get("id")
            if not isinstance(option_id, str) or not option_id.strip():
                errors.append(f"{location}.id must be a non-empty string")
            elif option_id in option_ids:
                errors.append(f"{location}.id duplicates {option_id!r}")
            else:
                option_ids.add(option_id)
        else:
            check = item.get("check")
            if not isinstance(check, str) or not check.strip():
                errors.append(f"{location}.check must be a non-empty string")
    return errors


def _validate_troubleshoot_step(
    step: dict[str, Any], context: str, steps: dict[str, Any]
) -> list[str]:
    from dunamodmanager.core.troubleshooting.models import TroubleshootSeverity

    raw_type = step.get("type", "question")
    node_type = raw_type.lower() if isinstance(raw_type, str) else ""
    if node_type not in TROUBLESHOOT_STEP_FIELDS:
        return [f"{context}.type is not a supported node type"]
    fields = {
        "type": str,
        "title": str,
        "description": str,
        "metadata": dict,
        "capture_snapshot": bool,
        "snapshot": bool,
        **TROUBLESHOOT_STEP_FIELDS[node_type],
    }
    errors = _closed_fields(step, context, fields)
    required_transition = {"bisector": "on_complete", "branch": "default_next"}.get(node_type)
    for field in ("next", "default_next", "on_complete", "fallback_next"):
        if field in step or field == required_transition:
            target = step.get(field)
            if not isinstance(target, str) or target not in steps:
                errors.append(f"{context}.{field} must reference a defined step")
    if node_type in {"action", "snapshot"} and not (step.get("next") or step.get("default_next")):
        errors.append(f"{context} must specify next or default_next")
    for field in ("options", "conditions", "actions"):
        if field in step:
            errors.extend(_validate_step_items(step[field], field, context, steps))
    if node_type == "question" and not step.get("options"):
        errors.append(f"{context}.options must contain at least one choice")
    if node_type == "action":
        tool = step.get("tool")
        if not isinstance(tool, str) or tool not in VALID_ACTION_TOOLS:
            errors.append(f"{context}.tool {tool!r} is not a recognized action tool")
    if node_type == "custom_python":
        for field in ("module", "function"):
            name = step.get(field, "troubleshoot_hooks" if field == "module" else None)
            if not isinstance(name, str) or not name.isidentifier():
                errors.append(f"{context}.{field} must be a Python identifier")
    if "severity" in step:
        severity = step["severity"]
        if not isinstance(severity, str) or severity.strip().lower() not in {
            member.value for member in TroubleshootSeverity
        }:
            errors.append(f"{context}.severity must be info, warning, error, or critical")
    if node_type == "bisector":
        if step.get("mode", "culprit") not in ("culprit", "conflict"):
            errors.append(f"{context}.mode must be culprit or conflict")
        if "exclude_tiers" in step:
            errors.extend(_string_list(step["exclude_tiers"], f"{context}.exclude_tiers"))
        errors.extend(_validate_bisector_filters(step, context))
        for field in ("filter_rules", "filters"):
            filters = step.get(field)
            if isinstance(filters, dict):
                location = f"{context}.{field}"
                errors.extend(
                    _closed_fields(
                        filters,
                        location,
                        {"depends_on": object, "path_patterns": object, "operator": str},
                    )
                )
                errors.extend(_validate_bisector_filters(filters, location))
    return errors


def bundled_message_errors(path: Path) -> list[str]:
    if not path.resolve().is_relative_to(PLUGINS_DIR.resolve()):
        return []
    if __package__:
        from .plugin_messages import display_fields
    else:
        from plugin_messages import display_fields

    try:
        return [
            f"{path}:{field.line}: error: {field.error}"
            for field in display_fields(path)
            if field.error
        ]
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [str(exc)]


def validate_troubleshoot_yaml(path: Path) -> list[str]:
    """Validate troubleshoot.yaml or troubleshooting.yaml schema."""
    content, errors = _read_mapping(path)
    if content is None:
        return errors
    if "workflow" in content:
        from dunamodmanager.core.troubleshooting.hooks import (
            SHARED_WORKFLOW_DIR,
            find_shared_workflow,
        )

        if path.parent.parent.name == SHARED_WORKFLOW_DIR:
            return errors + [f"{path.name} must contain only a reference to a complete workflow"]
        shared_path = find_shared_workflow(path.parent.parent, content["workflow"])
        if shared_path is None:
            return errors + [
                f"{path.name} references unknown shared workflow {content['workflow']!r}"
            ]
        shared, read_errors = _read_mapping(shared_path)
        if shared is None:
            return errors + read_errors
        from dunamodmanager.core.plugin_fields import overlay_workflow_messages

        del content["workflow"]
        if content:
            try:
                merged = overlay_workflow_messages(shared, content)
            except ValueError as exc:
                return errors + [
                    f"{path.name} permits only a reference and display overrides: {exc}"
                ]
            errors.extend(_validate_troubleshoot_graph(path, merged))
        return errors + [
            format_diagnostic(shared_path, issue)
            for issue in _validate_troubleshoot_graph(shared_path, shared)
        ]
    return errors + _validate_troubleshoot_graph(path, content)


def _validate_troubleshoot_graph(path: Path, content: dict[str, Any]) -> list[str]:
    from dunamodmanager.core.troubleshooting.models import VALID_PREFLIGHT_TOOLS

    errors = bundled_message_errors(path)
    errors.extend(
        _closed_fields(
            content,
            path.name,
            {
                "schema_version": int,
                "game_id": str,
                "entry_point": str,
                "preflight_checks": list,
                "steps": dict,
            },
        )
    )
    schema_version = content.get("schema_version", 1)
    if type(schema_version) is int and schema_version < 1:
        errors.append(f"{path.name}.schema_version must be a positive integer")
    steps = content.get("steps", {})
    if not isinstance(steps, dict):
        return errors
    entry = content.get("entry_point")
    if "entry_point" not in content:
        errors.append(f"{path.name} missing 'entry_point'")
    elif not isinstance(entry, str) or not entry.strip():
        errors.append(f"{path.name} invalid 'entry_point'; expected a non-empty string")
    elif entry not in steps:
        errors.append(f"{path.name} entry_point '{entry}' is not defined in steps")
    for step_id, step in steps.items():
        context = f"steps[{step_id!r}]"
        if not isinstance(step_id, str) or not step_id.strip() or not isinstance(step, dict):
            errors.append(f"{context} must have a non-empty string id and mapping definition")
            continue
        errors.extend(_validate_troubleshoot_step(step, context, steps))
    preflights = content.get("preflight_checks", [])
    if isinstance(preflights, list):
        for index, check in enumerate(preflights):
            context = f"preflight_checks[{index}]"
            if not isinstance(check, dict):
                errors.append(f"{context} must be a mapping")
                continue
            errors.extend(
                _closed_fields(
                    check,
                    context,
                    {"id": str, "tool": str, "label": str, "description": str, "params": dict},
                )
            )
            check_id = check.get("id")
            if not isinstance(check_id, str) or not check_id.strip():
                errors.append(f"{context}.id must be a non-empty string")
            tool = check.get("tool")
            if not isinstance(tool, str) or tool not in VALID_PREFLIGHT_TOOLS:
                errors.append(f"{context}.tool {tool!r} is not a recognized preflight tool")
    return errors


def validate_tools_yaml(path: Path) -> list[str]:
    """Validate tools.yaml schema."""
    content, errors = _read_mapping(path)
    if content is None:
        return errors
    from dunamodmanager.core.models.tool_config import validate_tools_config

    return errors + validate_tools_config(content) + bundled_message_errors(path)


FILE_VALIDATORS = {
    "game.yaml": validate_game_yaml,
    "tools.yaml": validate_tools_yaml,
    "troubleshoot.yaml": validate_troubleshoot_yaml,
    "troubleshooting.yaml": validate_troubleshoot_yaml,
}


def plugin_files(plugin_dir: Path) -> list[Path]:
    files = [] if plugin_dir.parent.name == "_workflows" else [plugin_dir / "game.yaml"]

    # Check troubleshoot.yaml or troubleshooting.yaml
    ts_yaml = plugin_dir / "troubleshoot.yaml"
    if not ts_yaml.is_file():
        ts_yaml = plugin_dir / "troubleshooting.yaml"
    if ts_yaml.is_file():
        files.append(ts_yaml)

    # Check tools.yaml
    tools_yaml = plugin_dir / "tools.yaml"
    if tools_yaml.is_file():
        files.append(tools_yaml)
    return files


def validate_plugin_dir(plugin_dir: Path) -> list[str]:
    """Validate all configuration files within a plugin directory."""
    if not plugin_dir.is_dir():
        return [f"Directory not found: {plugin_dir}"]
    return [
        issue for path in plugin_files(plugin_dir) for issue in FILE_VALIDATORS[path.name](path)
    ]


def format_diagnostic(path: Path, issue: str) -> str:
    # Read and parse errors can already identify a location in a referenced file.
    return issue if ": error: " in issue else f"{path}: error: {issue}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate dunamodmanager game plugin configurations"
    )
    parser.add_argument("path", nargs="?", help="Path to a plugin directory or supported YAML file")
    parser.add_argument("--all", action="store_true", help="Validate all bundled game plugins")

    args = parser.parse_args()

    if args.all and args.path:
        parser.error("path and --all are mutually exclusive")
    if args.all:
        try:
            targets = [
                d for d in PLUGINS_DIR.iterdir() if d.is_dir() and not d.name.startswith(("_", "."))
            ]
            workflows = PLUGINS_DIR / "_workflows"
            if workflows.is_dir():
                targets.extend(d for d in workflows.iterdir() if d.is_dir())
        except OSError as error:
            print(f"Cannot discover plugins: {error}", file=sys.stderr)
            return 1
        if not targets:
            print(f"No plugin directories found in {PLUGINS_DIR}", file=sys.stderr)
            return 1
    elif args.path:
        target = Path(args.path)
        if not target.exists():
            print(f"Path not found: {target}", file=sys.stderr)
            return 1
        if not target.is_dir() and (not target.is_file() or target.name not in FILE_VALIDATORS):
            print(f"Unsupported configuration target: {target}", file=sys.stderr)
            return 1
        targets = [target]
    else:
        parser.print_help()
        return 1

    total_errors = total_files = 0
    for target in sorted(targets):
        paths = plugin_files(target) if target.is_dir() else [target]
        total_files += len(paths)
        for path in paths:
            errors = FILE_VALIDATORS[path.name](path)
            total_errors += len(errors)
            for err in errors:
                print(format_diagnostic(path, err), file=sys.stderr)

    if total_errors > 0:
        print(
            f"Plugin validation failed: {total_errors} issue(s) across {total_files} files.",
            file=sys.stderr,
        )
        return 1

    print(
        f"All plugin configurations validated successfully ({total_files} files across {len(targets)} targets)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
