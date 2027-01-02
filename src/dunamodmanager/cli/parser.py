"""Lightweight grammar; parsing never constructs application services."""

import argparse
import sys
from collections.abc import Sequence
from typing import NoReturn, Protocol

from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.constants.starters import STARTER_TYPES
from dunamodmanager.core.i18n import translate


class UsageError(Exception):
    """Invalid invocation, before any domain initialization."""


class TextWriter(Protocol):
    def write(self, text: str, /) -> object: ...


class Parser(argparse.ArgumentParser):
    def print_help(self, file: TextWriter | None = None) -> None:
        # argparse's default renderer swallows OSError, including broken pipes.
        print(self.format_help(), file=file or sys.stdout, end="")

    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def common(parser: argparse.ArgumentParser) -> None:
    # Suppress leaf defaults so root options survive subparser parsing.
    parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help=translate("cli.help.json")
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help=translate("cli.help.verbose"),
    )


def nonnegative(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(translate("cli.error.nonnegative")) from exc
    if number < 0:
        raise argparse.ArgumentTypeError(translate("cli.error.nonnegative"))
    return number


def positive_count(value: str) -> int:
    number = nonnegative(value)
    if not 1 <= number <= 100000:
        raise argparse.ArgumentTypeError(translate("cli.inspect.log_tail_limit"))
    return number


def build_parser() -> Parser:
    from dunamodmanager.core.constants.app import APP_RELEASE_STAGE, APP_VERSION

    parser = Parser(
        prog="dmm",
        description=translate("cli.help.description"),
        epilog=translate("cli.help.scope"),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version", action="version", version=f"{APP_NAME} {APP_VERSION} ({APP_RELEASE_STAGE})"
    )
    common(parser)
    parser.set_defaults(json=False, verbose=False)
    parser.add_argument("--cli", action="store_true", help=translate("cli.help.cli"))
    parser.add_argument("--focus", dest="focus_mod", help=translate("cli.help.focus"))
    parser.add_argument("--gapplication-service", action="store_true", help=argparse.SUPPRESS)
    # Bare protocol URLs are extracted before subcommand parsing.
    parser.set_defaults(protocol_url=None)
    subs = parser.add_subparsers(dest="command")

    config = subs.add_parser("config", help=translate("cli.config.help"), allow_abbrev=False)
    common(config)
    actions = config.add_subparsers(dest="action", required=True)
    validate = actions.add_parser(
        "validate", help=translate("cli.config.validate"), allow_abbrev=False
    )
    common(validate)
    validate.add_argument("path", help=translate("cli.config.path"))

    create = actions.add_parser("create", help=translate("cli.config.create"), allow_abbrev=False)
    common(create)
    kinds = create.add_subparsers(dest="kind", required=True)
    app = kinds.add_parser("app", help=translate("cli.config.app"), allow_abbrev=False)
    game = kinds.add_parser("game", help=translate("cli.config.game"), allow_abbrev=False)
    for target in (app, game):
        common(target)
        target.add_argument("--out", help=translate("cli.config.out"))
    app.add_argument("--full", action="store_true", help=translate("cli.config.full"))
    game.add_argument("domain", help=translate("cli.config.domain"))
    game.add_argument("--name", help=translate("cli.config.name"))
    game.add_argument(
        "--type", choices=STARTER_TYPES, default="generic", help=translate("cli.config.type")
    )
    game.add_argument(
        "--contributor", action="store_true", help=translate("cli.config.contributor")
    )

    # Update subcommand
    update = subs.add_parser("update", help=translate("cli.help.update"), allow_abbrev=False)
    common(update)
    update.add_argument("--replace-appimage", help=translate("cli.help.update_image"))
    for option in ("check", "changelog", "force", "simulate"):
        update.add_argument(
            "--" + option, action="store_true", help=translate("cli.help.update_" + option)
        )

    # Developer harness subcommand
    dev = subs.add_parser("dev", help=translate("cli.help.dev"), allow_abbrev=False)
    common(dev)
    modes = dev.add_subparsers(dest="dev_command", required=True)
    for mode in ("nxm", "ror2mm", "conflicts", "mock-proton", "troubleshoot", "stress", "launch"):
        leaf = modes.add_parser(
            mode, help=translate("cli.help.dev_mode", mode=mode), allow_abbrev=False
        )
        common(leaf)
        if mode == "stress":
            leaf.add_argument(
                "--mods", type=nonnegative, required=True, help=translate("cli.help.mods")
            )
        if mode == "launch":
            leaf.add_argument("--memory", action="store_true", help=translate("cli.help.memory"))
            leaf.add_argument(
                "--slow-io-ms", type=nonnegative, default=0, help=translate("cli.help.slow_io")
            )

    # Read-only game inspection
    game_parser = subs.add_parser(
        "game", help=translate("cli.help.inspect", namespace="game"), allow_abbrev=False
    )
    common(game_parser)
    game_leaves = game_parser.add_subparsers(dest="action", required=True)
    game_list = game_leaves.add_parser(
        "list", help=translate("cli.help.inspect_action", action="list"), allow_abbrev=False
    )
    common(game_list)
    game_list.add_argument("--available", action="store_true", help=translate("cli.help.available"))

    game_info = game_leaves.add_parser(
        "info", help=translate("cli.help.inspect_action", action="info"), allow_abbrev=False
    )
    common(game_info)
    game_info.add_argument("domain", help=translate("cli.help.domain"))

    # Read-only mod inspection
    from dunamodmanager.core.models.enums import ModStatus

    mod_parser = subs.add_parser(
        "mod", help=translate("cli.help.inspect", namespace="mod"), allow_abbrev=False
    )
    common(mod_parser)
    mod_leaves = mod_parser.add_subparsers(dest="action", required=True)

    mod_list = mod_leaves.add_parser(
        "list", help=translate("cli.help.inspect_action", action="list"), allow_abbrev=False
    )
    common(mod_list)
    mod_list.add_argument("--game", help=translate("cli.help.domain"))
    mod_list.add_argument(
        "--state",
        choices=[status.name.lower().replace("_", "-") for status in ModStatus],
        help=translate("cli.help.state"),
    )

    mod_info = mod_leaves.add_parser(
        "info", help=translate("cli.help.inspect_action", action="info"), allow_abbrev=False
    )
    common(mod_info)
    mod_info.add_argument("--game", help=translate("cli.help.domain"))
    mod_info.add_argument("identifier", help=translate("cli.help.identifier"))

    # Finite log viewing and export
    logs = subs.add_parser("log", help=translate("cli.help.log"), allow_abbrev=False)
    common(logs)
    log_leaves = logs.add_subparsers(dest="action", required=True)
    for action in ("app", "game", "export"):
        leaf = log_leaves.add_parser(
            action, help=translate("cli.help.inspect_action", action=action), allow_abbrev=False
        )
        common(leaf)
        if action != "app":
            leaf.add_argument("--game", help=translate("cli.help.domain"))
        if action == "game":
            leaf.add_argument(
                "--category",
                choices=("engine", "mod", "all"),
                default="all",
                help=translate("cli.help.log_category"),
            )
        leaf.add_argument(
            "--level",
            choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
            type=str.upper,
            default="DEBUG",
            help=translate("cli.help.log_level"),
        )
        leaf.add_argument(
            "--tail", type=positive_count, default=100, help=translate("cli.help.log_tail")
        )
        if action == "export":
            leaf.add_argument("--out", required=True, help=translate("cli.help.log_out"))
            leaf.add_argument(
                "--overwrite", action="store_true", help=translate("cli.help.log_overwrite")
            )

    # Download progress inspection and live streaming
    download_parser = subs.add_parser(
        "download", help=translate("cli.help.download"), allow_abbrev=False
    )
    common(download_parser)
    download_leaves = download_parser.add_subparsers(dest="action", required=True)

    download_status = download_leaves.add_parser(
        "status", help=translate("cli.help.download_status"), allow_abbrev=False
    )
    common(download_status)
    download_status.add_argument("--game", help=translate("cli.help.domain"))

    download_watch = download_leaves.add_parser(
        "watch", help=translate("cli.help.download_watch"), allow_abbrev=False
    )
    common(download_watch)
    download_watch.add_argument("--game", help=translate("cli.help.domain"))
    download_watch.add_argument(
        "--until-idle", action="store_true", help=translate("cli.help.download_until_idle")
    )
    download_watch.add_argument(
        "--reconnect", action="store_true", help=translate("cli.help.download_reconnect")
    )

    return parser


def parse(parser: Parser, argv: Sequence[str]) -> argparse.Namespace:
    # Only accept recognized schemes as the desktop positional, never arbitrary words.
    tokens = list(argv)
    protocol_url = None
    consume_value = False
    for index, token in enumerate(tokens):
        if consume_value:
            consume_value = False
            continue
        if token == "--focus":
            consume_value = True
            continue
        if token.startswith("-"):
            continue
        if token.startswith(("nxm://", "ror2mm://")):
            protocol_url = tokens.pop(index)
        break
    args = parser.parse_args(tokens)
    args.protocol_url = protocol_url
    if args.command and any(
        (
            args.cli,
            args.focus_mod is not None,
            args.gapplication_service,
            args.protocol_url,
        )
    ):
        raise UsageError(translate("cli.error.combination"))
    if args.cli and any(
        (
            args.focus_mod is not None,
            args.gapplication_service,
            args.protocol_url,
            args.json,
        )
    ):
        raise UsageError(translate("cli.error.combination"))
    if args.json and args.command not in (
        "update",
        "game",
        "mod",
        "log",
        "config",
        "download",
    ):
        raise UsageError(translate("cli.error.json_desktop"))
    return args
