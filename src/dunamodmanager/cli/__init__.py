"""Lightweight public CLI entry point. Domain and desktop imports are lazy."""

import logging
import signal
import sys
from collections.abc import Sequence

from dunamodmanager.cli.output import CommandResult, ExitCode, failure, render
from dunamodmanager.cli.parser import UsageError, build_parser, parse
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.observation import ObservationError, TerminationError
from dunamodmanager.core.services.logging.sanitizing import DiagnosticLogFilter

logger = logging.getLogger(__name__)


def _terminate(signum: int, frame: object) -> None:
    raise TerminationError


def _run(argv: Sequence[str]) -> int:
    """Parse and dispatch one invocation, returning its process status."""
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(DiagnosticLogFilter())
    root = logging.getLogger()
    previous_level = root.level
    previous_handlers = root.handlers[:]
    root.handlers = [handler]
    root.setLevel(logging.DEBUG if ("-v" in argv or "--verbose" in argv) else logging.WARNING)

    parser = build_parser()
    structured = "--json" in argv
    command = next(
        (
            token
            for token in argv
            if token in ("update", "dev", "game", "mod", "log", "config", "download")
        ),
        "",
    )
    previous_signal = None
    try:
        try:
            args = parse(parser, argv)
        except UsageError as exc:
            result = CommandResult(
                text=translate("cli.error.usage", reason=str(exc)),
                status=ExitCode.USAGE,
                error_code="invalid_arguments",
            )
            return render(command, result, structured=structured)
        except SystemExit as exc:
            return int(exc.code or 0)

        if args.cli:
            parser.print_help()
            return ExitCode.OK

        structured = bool(args.json)
        if args.command in ("game", "mod", "log", "config", "download"):
            command = f"{args.command} {args.action}"

        previous_signal = (
            signal.signal(signal.SIGTERM, _terminate)
            if (args.command in ("update", "game", "mod", "log", "config", "download"))
            else None
        )

        if args.command == "config":
            from dunamodmanager.cli.commands.config import handle

            return render(command, handle(args), structured=args.json)

        if args.command == "update":
            from dunamodmanager.cli.commands.update import handle

            return render("update", handle(args), structured=args.json)

        if args.command == "game":
            from dunamodmanager.cli.commands.inspect import handle

            return render(f"game {args.action}", handle(args), structured=args.json)

        if args.command == "mod":
            from dunamodmanager.cli.commands.inspect import handle

            return render(f"mod {args.action}", handle(args), structured=args.json)

        if args.command == "log":
            from dunamodmanager.cli.commands.log import handle

            return render(f"log {args.action}", handle(args), structured=args.json)

        if args.command == "download":
            from dunamodmanager.cli.commands.download import handle_status, handle_watch

            if args.action == "watch":
                return handle_watch(args)
            return render("download status", handle_status(args), structured=args.json)

        from dunamodmanager.cli.commands.dev import configure
        from dunamodmanager.cli.desktop import launch

        configure(args)
        return launch(args)

    except UsageError as exc:
        return render(
            command,
            CommandResult(
                text=translate("cli.error.usage", reason=str(exc)),
                status=ExitCode.USAGE,
                error_code="invalid_arguments",
            ),
            structured=structured,
        )
    except ObservationError as exc:
        refused = exc.code in {
            "unsupported_schema",
            "database_recovery_required",
            "integrity_error",
            "unknown_game",
            "game_required",
            "game_not_configured",
            "mod_not_found",
            "ambiguous_mod",
            "ambiguous_profile",
            "ambiguous_game",
            "invalid_configuration",
            "unsafe_path",
            "query_rejected",
            "query_timeout",
            "output_exists",
            "unsafe_export_path",
        }
        status = ExitCode.REFUSED if refused else ExitCode.FAILURE
        return render(
            command,
            CommandResult(
                text=str(exc),
                status=status,
                error_code=exc.code,
                details=exc.details,
            ),
            structured=structured,
        )
    except BrokenPipeError:
        raise
    except OSError as exc:
        return render(
            command,
            CommandResult(
                text=translate("cli.inspect.filesystem_error"),
                status=ExitCode.FAILURE,
                error_code="filesystem_error",
                details={"errno": exc.errno},
            ),
            structured=structured,
        )
    except KeyboardInterrupt:
        return render(
            command,
            failure("interrupted", translate("cli.error.interrupted"), ExitCode.INTERRUPTED),
            structured=structured,
        )
    except TerminationError:
        return render(
            command,
            failure("terminated", translate("cli.error.terminated"), ExitCode.TERMINATED),
            structured=structured,
        )
    except Exception:
        logger.exception("Command failed")
        return render(
            command,
            failure("operation_failed", translate("cli.error.operation")),
            structured=structured,
        )
    finally:
        if previous_signal is not None:
            signal.signal(signal.SIGTERM, previous_signal)
        root.handlers = previous_handlers
        root.setLevel(previous_level)


def run(argv: Sequence[str]) -> int:
    """Return a status, including quiet pipeline termination."""
    try:
        return _run(argv)
    except BrokenPipeError:
        return 141


def main() -> None:
    """Console-script and module entry point."""
    status = run(sys.argv[1:])
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        status = 141
    if status == 141:
        # Prevent a second broken-pipe error during interpreter shutdown.
        import os

        descriptor = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(descriptor, sys.stdout.fileno())
        finally:
            os.close(descriptor)
    raise SystemExit(status)
