"""Read-only game and registered mod command adapters."""

import json
from argparse import Namespace
from dataclasses import asdict

from dunamodmanager.cli.context import ObservationContext
from dunamodmanager.cli.output import CommandResult
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.observation import ObservationError
from dunamodmanager.core.plugins.artwork_paths import (
    resolve_game_cover_path,
    resolve_game_icon_path,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.paths import get_resolved_game_logs
from dunamodmanager.core.services.mod_observation import matches_state, observe_mods


def game_data(
    ctx: ObservationContext, plugin: BaseGamePlugin, *, detailed: bool = False
) -> dict[str, object]:
    active = ctx.active_plugin()
    configured = ctx.configured(plugin)
    cover_path = resolve_game_cover_path(plugin, ctx.config.image_cache_dir)
    icon_path = resolve_game_icon_path(plugin)
    data: dict[str, object] = {
        "game_domain": plugin.domain_name,
        "game_id": plugin.game_id,
        "display_name": plugin.display_name,
        "configured": configured,
        "available": bool(plugin.deployment_root and plugin.deployment_root.is_dir()),
        "active": active is not None and active.domain_name == plugin.domain_name,
        "deployment_root": str(plugin.deployment_root) if plugin.deployment_root else None,
        "cover_image_path": str(cover_path) if cover_path else None,
        "icon_path": str(icon_path) if icon_path else None,
    }
    if detailed:
        download, staging = ctx.game_directories(plugin)
        repo = ctx.repository()
        logs = get_resolved_game_logs(plugin, read_only=True) if configured else {}
        data.update(
            {
                "downloads_dir": str(download),
                "staging_dir": str(staging[0]),
                "target_roots": {
                    key: str(value)
                    for key, value in plugin.resolve_target_roots(read_only=True).items()
                }
                if configured
                else {},
                "profile_id": repo.active_profile(plugin.domain_name) if repo else None,
                "deployment_rules": [asdict(rule) for rule in plugin.deployment_rules],
                "archive_transforms": [rule.to_dict() for rule in plugin.archive_transforms],
                "log_sources": {
                    category: [
                        {**entry, "path": str(entry["path"]) if entry["path"] is not None else None}
                        for entry in entries
                    ]
                    for category, entries in logs.items()
                },
            }
        )
    return data


def handle(args: Namespace) -> CommandResult:
    data: dict[str, object]
    with ObservationContext(timeout=getattr(args, "timeout", 5.0)) as ctx:
        if args.command == "game":
            if args.action == "list":
                plugins = sorted(
                    ctx.registry.get_all_plugins(include_templates=args.available),
                    key=lambda p: p.domain_name,
                )
                data = {
                    "games": [
                        game_data(ctx, plugin)
                        for plugin in plugins
                        if args.available or ctx.configured(plugin)
                    ]
                }
            else:
                data = game_data(ctx, ctx.target(args.domain), detailed=True)
        else:
            plugin = ctx.target(args.game)
            repo = ctx.repository()
            records = repo.registered_mods(plugin.domain_name) if repo else []
            download, staging = ctx.game_directories(plugin)
            mods, findings = observe_mods(records, download, staging)
            if args.action == "info":
                exact = [mod for mod in mods if mod["mod_uid"] == args.identifier]
                selected = exact or [mod for mod in mods if mod["name"] == args.identifier]
                if not selected:
                    raise ObservationError("mod_not_found", translate("cli.inspect.mod_not_found"))
                if len(selected) > 1:
                    raise ObservationError(
                        "ambiguous_mod",
                        translate("cli.inspect.ambiguous_mod"),
                        {"candidates": [mod["mod_uid"] for mod in selected]},
                    )
                data = {"mod": selected[0]}
            else:
                data = {
                    "mods": [
                        mod for mod in mods if not args.state or matches_state(mod, args.state)
                    ]
                }
            data.update(
                {
                    "game_domain": plugin.domain_name,
                    "profile_id": repo.active_profile(plugin.domain_name) if repo else None,
                    "findings": findings,
                }
            )
        data.update(ctx.metadata())
        return CommandResult(
            data,
            translate("cli.inspect.result", command=f"{args.command} {args.action}")
            + "\n"
            + json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False),
        )
