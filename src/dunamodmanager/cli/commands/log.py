"""Finite log viewing and explicit, redacted log export adapters."""

import json
from argparse import Namespace
from pathlib import Path
from typing import Any

from dunamodmanager.cli.context import ObservationContext
from dunamodmanager.cli.output import CommandResult, ExitCode
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.observation import ObservationError
from dunamodmanager.core.services.logging.observation import read_logs
from dunamodmanager.core.services.logging.sanitizing import sanitize
from dunamodmanager.core.utils.fs import atomic_write_bytes


def _result(data: dict[str, Any], command: str) -> CommandResult:
    data = sanitize(data)
    complete = data.get("complete", True)
    status = ExitCode.OK if complete else ExitCode.FAILURE
    text = (
        translate("cli.inspect.result", command=command)
        + "\n"
        + json.dumps(data, indent=2, ensure_ascii=False)
    )
    return CommandResult(
        data,
        text,
        status=status,
        error_code=None if complete else "diagnostics_incomplete",
        warnings=[] if complete else [translate("cli.inspect.filesystem_error")],
    )


def _logs(ctx: ObservationContext, args: Namespace) -> dict[str, Any]:
    plugin = (
        ctx.target(args.game)
        if args.action == "game" or (args.action == "export" and args.game is not None)
        else None
    )

    def read(source_plugin=None):
        return read_logs(
            ctx.config.logs_dir,
            plugin=source_plugin,
            registry=ctx.registry if source_plugin is not None else None,
            level=getattr(args, "level", "DEBUG"),
            tail=getattr(args, "tail", 100),
            category=getattr(args, "category", "all"),
        )

    data = read(plugin)
    if args.action == "export" and plugin is not None:
        app = read()
        data["app"] = app
        data["complete"] = data["complete"] and app["complete"]
        data["truncated"] = data["truncated"] or app["truncated"]
    data.update(ctx.metadata())
    data["game_domain"] = plugin.domain_name if plugin else None
    if args.action == "export":
        path = Path(args.out).expanduser().absolute()
        protected = [
            ctx.loader.user_dir,
            ctx.config.db_path.parent,
            ctx.config.logs_dir,
            ctx.config.staging_root,
            ctx.config.downloaded_mods_root,
        ]
        # Prevent an explicitly named export from overwriting managed inputs, even with overwrite.
        protected.extend([ctx.config.config_dir, ctx.config.state.state_dir])
        if plugin is not None:
            protected.extend(plugin.resolve_target_roots(read_only=True).values())
            download_dir, staging_roots = ctx.game_directories(plugin)
            protected.append(download_dir)
            protected.extend(staging_roots)
            if plugin.staging_root:
                protected.append(plugin.staging_root)
        source_files = data["sources"] + data.get("app", {}).get("sources", [])
        overlaps_source = any(
            path.resolve() == Path(source["path"]).resolve() for source in source_files
        )
        if overlaps_source or any(path.resolve().is_relative_to(p.resolve()) for p in protected):
            raise ObservationError("unsafe_export_path", translate("cli.diagnostics.unsafe_export"))
        if path.exists() and not args.overwrite:
            raise ObservationError("output_exists", translate("cli.diagnostics.output_exists"))
        try:
            atomic_write_bytes(
                path,
                json.dumps(sanitize(data), indent=2, ensure_ascii=False).encode("utf-8"),
                overwrite=args.overwrite,
            )
        except FileExistsError as exc:
            raise ObservationError(
                "output_exists", translate("cli.diagnostics.output_exists")
            ) from exc
        except OSError as exc:
            raise ObservationError(
                "export_failed", translate("cli.diagnostics.export_failed"), {"errno": exc.errno}
            ) from exc
        data["export_path"] = str(path)
    return data


def handle(args: Namespace) -> CommandResult:
    with ObservationContext() as ctx:
        data = _logs(ctx, args)
        return _result(data, f"{args.command} {args.action}")
