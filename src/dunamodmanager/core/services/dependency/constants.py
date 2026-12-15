"""Constants and keyword dictionaries for dependency analysis and tier classification."""

from dunamodmanager.core.models.enums import ModSourceType

# Keywords identifying optional dependencies
_OPTIONAL_KEYWORDS = {
    "optional",
    "opt",
    "compat",
    "patch",
    "recommended",
    "suggested",
    "req for",
    "requirement for",
    "not required",
    "not mandatory",
    "nice to have",
    "soft dep",
    "alternative",
}

# Exact Engine / Script Extender core keywords
_EXACT_ENGINE_TITLES = {
    "cyber engine tweaks",
    "cet",
    "red4ext",
    "redscript",
    "redmod",
    "archivexl",
    "tweakxl",
    "skse",
    "skse64",
    "f4se",
    "fose",
    "nvse",
    "xnvse",
    "obse",
    "xobse",
    "obse64",
    "sfse",
    "bepinex",
    "ue4ss",
    "script extender",
    "input loader",
    "codeware",
}

# Official upstream packages used across multiple game plugins.
_CORE_PROVIDER_PACKAGES = ((ModSourceType.GITHUB, "BepInEx/BepInEx"),)

# Title keywords used as evidence of a shared library or utility
_FRAMEWORK_KEYWORDS = {
    "core",
    "framework",
    "library",
    "engine",
    "utility",
    "api",
}

_LIBRARY_CATEGORIES = {"libraries", "modding libraries"}
_SETTINGS_FRAMEWORK_TITLES = {"mod settings", "native settings ui"}
