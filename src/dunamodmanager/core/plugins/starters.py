"""Build game definitions from packaged, game-independent template fragments."""

import re
from typing import Any

import yaml

from dunamodmanager.core.constants.starters import STARTER_TYPES
from dunamodmanager.core.observation import load_mapping
from dunamodmanager.core.plugins.overlay import DEFAULT_BUNDLED_PLUGINS_DIR


def valid_domain(domain: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]*", domain)) and domain not in {
        "tools",
        "troubleshoot",
        "troubleshooting",
    }


def game_starter(domain: str, template: str, display_name: str) -> dict[str, Any]:
    """Prepend specific rules before the generic ignores and catch-all."""
    if template not in STARTER_TYPES or not valid_domain(domain):
        raise ValueError("Invalid starter parameters")
    data = load_mapping(DEFAULT_BUNDLED_PLUGINS_DIR / "generic/game.yaml")
    data.update(game_id=domain, display_name=display_name, domain_name=domain)
    if template != "generic":
        path = DEFAULT_BUNDLED_PLUGINS_DIR.parent / "starters" / f"{template}.yaml"
        fragment = yaml.safe_load(path.read_text(encoding="utf-8").replace("__DOMAIN__", domain))
        fragment["deployment_rules"].extend(data["deployment_rules"])
        data.update(fragment)
    return data
