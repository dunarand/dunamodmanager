"""Offline configuration commands. Never construct an application context."""

import json
import tempfile
from argparse import Namespace
from pathlib import Path
from typing import Any

import yaml

from dunamodmanager.cli.output import CommandResult
from dunamodmanager.core.config import (
    DEFAULT_BUNDLED_SETTINGS_PATH,
    parse_settings,
    validate_game_paths,
    validate_library_roots,
)
from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.constants.paths import SETTINGS_FILENAME
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.observation import ObservationError, load_mapping
from dunamodmanager.core.plugins import validation
from dunamodmanager.core.plugins.archive_transforms import validate_archive_transform_overrides
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
from dunamodmanager.core.plugins.starters import game_starter, valid_domain
from dunamodmanager.core.utils.atomic_io import atomic_write_bytes, fsync_directory
from dunamodmanager.core.utils.dict_overlay import deep_merge
from dunamodmanager.core.utils.fs import rename_without_replacing
from dunamodmanager.core.utils.xdg import xdg_config_home, xdg_data_home


def check_settings(data: dict[str, Any]) -> list[str]:
    defaults = load_mapping(DEFAULT_BUNDLED_SETTINGS_PATH)
    settings = parse_settings(deep_merge(defaults, data), defaults, xdg_data_home() / APP_NAME)
    validate_library_roots(
        settings["downloaded_mods_root"],
        settings["staging_root"],
        config_dir=xdg_config_home() / APP_NAME,
        data_dir=xdg_data_home() / APP_NAME,
    )
    errors = [
        translate("cli.config.unknown", setting=key)
        for key in sorted(data.keys() - defaults.keys())
    ]

    for key, choices in (
        ("startup_page", ("last_game", "game_switcher")),
        ("dependency_check_on_deploy", ("warn", "strict", "off")),
        ("smart_update_unit", ("days", "weeks", "months", "years")),
    ):
        value = settings[key] if key == "startup_page" else settings[key].lower()
        if value not in choices:
            errors.append(translate("cli.config.choice", setting=key, choices=", ".join(choices)))
    return errors


def check_game(path: Path, data: dict[str, Any], *, overlay_domain: str | None = None) -> list[str]:
    if overlay_domain:
        loader = PluginOverlayLoader(read_only=True)
        base = loader.find_bundled_game_yaml(overlay_domain, canonical_only=True)
        if base:
            errors = validation.validate_storefronts(path, data)
            if errors:
                return errors
            if "archive_transform_overrides" in data:
                errors = validate_archive_transform_overrides(data["archive_transform_overrides"])
                if errors:
                    return errors
            data = loader.merge_bundled_and_overlay(load_mapping(base), data)
            # Inherited launch targets reference the bundled tool presets.
            path = base
    errors = validation.validate_game_data(path, data)
    if not errors:
        validate_game_paths(BaseGamePlugin.from_dict(data))
    return errors


def invalid(path: Path, errors: list[str]) -> ObservationError:
    return ObservationError(
        "invalid_configuration",
        translate("cli.config.invalid", path=str(path), reason="\n".join(errors)),
        {"path": str(path), "errors": errors},
    )


def check_file(path: Path) -> list[str]:
    try:
        if path.suffix == ".json":
            return check_settings(load_mapping(path))
        if path.suffix not in (".yaml", ".yml"):
            raise invalid(path, [translate("cli.config.extension")])
        if path.name == "tools.yaml":
            return validation.validate_tools_yaml(path)
        if path.name in ("troubleshoot.yaml", "troubleshooting.yaml"):
            return validation.validate_troubleshoot_yaml(path)
        data, errors = validation.read_mapping(path)
        if data is None:
            return errors
        domain = path.stem
        if path.name == "game.yaml":
            # Legacy user overlays can also live at plugins/<domain>/game.yaml.
            plugins = xdg_config_home() / APP_NAME / "plugins"
            if path.resolve().parent.parent != plugins.resolve():
                return check_game(path, data)
            domain = path.parent.resolve().name
        return check_game(path, data, overlay_domain=domain)
    except ObservationError as exc:
        if exc.__cause__ is None:
            raise
        return [str(exc.__cause__)]
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        OverflowError,
    ) as exc:
        return [str(exc)]


def publish_directory(path: Path, game: bytes) -> None:
    """Publish both files together, even if another writer races us."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staging = Path(temp) / "plugin"
        atomic_write_bytes(staging / "game.yaml", game)
        atomic_write_bytes(staging / "tools.yaml", b"schema_version: 1\ntools: []\n")
        errors = [issue for file in validation.plugin_files(staging) for issue in check_file(file)]
        if errors:
            raise invalid(path, errors)
        rename_without_replacing(staging, path)
        fsync_directory(path.parent)


def game_output(args: Namespace, root: Path) -> tuple[Path, bytes]:
    name = (args.name if args.name is not None else args.domain).strip()
    if not valid_domain(args.domain) or not name:
        raise invalid(root, [translate("cli.config.identifier")])
    plugins = root / "plugins"
    if args.out is not None:
        path = Path(args.out).expanduser()
    elif args.contributor:
        path = Path.cwd() / args.domain
    else:
        path = plugins / f"{args.domain}.yaml"
    if not args.contributor:
        if path.suffix != ".yaml":
            raise invalid(path, [translate("cli.config.suffix", suffix=".yaml")])
        if path.name in ("tools.yaml", "troubleshoot.yaml", "troubleshooting.yaml"):
            raise invalid(path, [translate("cli.config.companion")])
    if path.parent.resolve() == plugins.resolve():
        if not plugins.resolve().is_relative_to(root.resolve()):
            raise ObservationError("unsafe_path", translate("cli.config.unsafe"))
        expected = args.domain if args.contributor else f"{args.domain}.yaml"
        if path.name != expected:
            raise invalid(path, [translate("cli.config.filename", filename=expected)])
        loader = PluginOverlayLoader(user_dir=plugins, read_only=True)
        if loader.find_bundled_game_yaml(args.domain):
            raise invalid(path, [translate("cli.config.bundled")])
        existing = loader.find_user_overlay_path(args.domain)
        if existing is not None:
            raise output_exists(existing)
    data = game_starter(args.domain, args.type, name)
    errors = check_game(path, data)
    if errors:
        raise invalid(path, errors)
    return path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True).encode()


def output_exists(path: Path) -> ObservationError:
    return ObservationError(
        "output_exists", translate("cli.config.exists", path=str(path)), {"path": str(path)}
    )


def create(args: Namespace) -> CommandResult:
    root = xdg_config_home() / APP_NAME
    if args.kind == "app":
        path = Path(args.out).expanduser() if args.out is not None else root / SETTINGS_FILENAME
        if path.suffix != ".json":
            raise invalid(path, [translate("cli.config.suffix", suffix=".json")])
        data = load_mapping(DEFAULT_BUNDLED_SETTINGS_PATH) if args.full else {}
        errors = check_settings(data)
        if errors:
            raise invalid(path, errors)
        payload = (json.dumps(data, indent=4, ensure_ascii=False) + "\n").encode()
    else:
        path, payload = game_output(args, root)
    try:
        if args.kind == "game" and args.contributor:
            publish_directory(path, payload)
        else:
            atomic_write_bytes(path, payload, overwrite=False)
    except FileExistsError as exc:
        raise output_exists(path) from exc
    return CommandResult(
        data={"path": str(path)}, text=translate("cli.config.created", path=str(path))
    )


def handle(args: Namespace) -> CommandResult:
    if args.action == "create":
        return create(args)
    path = Path(args.path).expanduser()
    files = validation.plugin_files(path) if path.is_dir() else [path]
    errors = [
        validation.format_diagnostic(file, issue) for file in files for issue in check_file(file)
    ]
    if not files or errors:
        raise invalid(path, errors or [translate("cli.config.empty")])
    return CommandResult(
        data={"path": str(path), "files": [str(file) for file in files]},
        text=translate("cli.config.valid", path=str(path)),
    )
