"""Application updater adapter; service owns installation policy."""

import sys
from argparse import Namespace

from dunamodmanager.cli.output import CommandResult, ExitCode, failure
from dunamodmanager.core.i18n import translate


def handle(args: Namespace) -> CommandResult:
    from dunamodmanager.core.services.dmm_update_service import DmmUpdateService

    service = DmmUpdateService()
    print(translate("cli.update.checking"), file=sys.stderr)
    # A path-specific replacement is an explicit update request. A recent check
    # by the GUI may predate publication of the release the user wants to install.
    force = args.force or (not args.check and args.replace_appimage is not None)
    release = service.check_for_updates(force=force, simulate=args.simulate)
    if release is None:
        return failure("update.check_failed", translate("cli.update.check_failed"))
    data: dict[str, object] = {
        "current_version": service.current_version,
        "version": release.version,
        "is_newer": release.is_newer,
        "is_simulated": release.is_simulated,
        "applied": False,
        "needs_restart": False,
    }
    notes = ""
    if args.changelog:
        data["changelog"] = release.changelog_markdown
        notes = release.changelog_markdown + "\n"
    if not release.is_newer:
        return CommandResult(
            data, notes + translate("cli.update.current", version=service.current_version)
        )
    if args.check:
        return CommandResult(
            data, notes + translate("cli.update.available", version=release.version)
        )
    print(translate("cli.update.applying"), file=sys.stderr)

    def progress(message: str, percent: float) -> None:
        # Service messages are diagnostics; never contaminate structured stdout.
        print(f"[{int(percent * 100):3d}%] {message}", file=sys.stderr)

    result = service.apply_update(
        release, on_progress=progress, approved_image=args.replace_appimage
    )
    data["applied"] = result.success
    data["needs_restart"] = result.needs_restart
    data["previous_version"] = result.previous_version
    data["new_version"] = result.new_version
    data["message"] = result.message
    if not result.success:
        print(result.message, file=sys.stderr)
        return CommandResult(
            data, translate("cli.update.failed"), ExitCode.FAILURE, "update.apply_failed"
        )
    text = notes + translate("cli.update.applied", version=release.version)
    if args.replace_appimage:
        text = notes + result.message
    if result.needs_restart:
        text += "\n" + translate("cli.update.restart")
    return CommandResult(data, text)
