"""Behavioral regressions for installation, rollback, and safe data cleanup."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import pty
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import uninstall_data

from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo, DmmUpdateService

ROOT = Path(__file__).resolve().parents[2]


def section(script: str, start: str, end: str) -> str:
    source = (ROOT / script).read_text()
    offset = source.index(start)
    return source[offset : source.index(end, offset)]


def run_bash(source: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", source, "test", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def run_terminal(arguments, env):
    master, slave = pty.openpty()
    try:
        with os.fdopen(slave, "wb") as terminal:
            result = subprocess.run(
                arguments,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=terminal,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        output = bytearray()
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                break
            if not chunk:
                break
            output.extend(chunk)
    finally:
        os.close(master)
    return result, bytes(output)


@pytest.fixture
def isolated_environment(tmp_path: Path, installer_tools: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key, relative in (
        ("HOME", "home"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_CACHE_HOME", "cache"),
        ("BIN_DIR", "bin"),
    ):
        path = tmp_path / relative
        path.mkdir()
        env[key] = str(path)
    env.update(
        DEFAULT_INSTALL_DIR=str(tmp_path / "data/dunamodmanager/app"),
        SRC_DIR=str(ROOT),
        DESKTOP_DIR=str(tmp_path / "data/applications"),
        ICONS_DIR=str(tmp_path / "data/icons/hicolor/scalable/apps"),
        VENV_PYTHON=sys.executable,
        NON_INTERACTIVE="true",
        SCRIPT_DIR="",
        NO_COLOR="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        PATH=f"{installer_tools}:{os.environ['PATH']}",
    )
    return env


LOG_FUNCTIONS = (
    'info() { :; }; success() { :; }; warn() { echo "$1"; }; error() { echo "$1" >&2; };\n'
)
INSTALL_FUNCTIONS = section("install.sh", 'INSTALL_BACKUP=""', "# Execution Flow")


@pytest.mark.parametrize("pkgconfig_available", [False, True])
def test_dependency_report_includes_native_build_and_typelib_prerequisites(
    isolated_environment, pkgconfig_available
):
    source = section("install.sh", "detect_os_pkg_manager() {", "# 3. Choose and Prepare")
    overrides = """
detect_os_pkg_manager() { OS_ID_CORPUS=' ubuntu '; select_package_manager "$OS_ID_CORPUS" false; }
command() {
    case "$*" in
        '-v pkg-config') [ "$PKGCONFIG_AVAILABLE" = true ] ;;
        '-v uv'|'-v cc'|'-v unrar'|'-v fc-list') return 1 ;;
        '-v apt-get') return 0 ;;
        '-v pacman'|'-v dnf') return 1 ;;
        *) builtin command "$@" ;;
    esac
}
pkg-config() { return 1; }
g-ir-inspect() { return 1; }
"""
    result = run_bash(
        LOG_FUNCTIONS + source + overrides + "\ncheck_system_dependencies",
        {
            **isolated_environment,
            "PKGCONFIG_AVAILABLE": str(pkgconfig_available).lower(),
            "RED": "",
            "RESET": "",
            "BOLD": "",
            "YELLOW": "",
        },
    )
    assert result.returncode == 1
    assert "unbound variable" not in result.stderr
    for package in (
        "build-essential",
        "libgirepository-2.0-dev",
        "libcairo2-dev",
        "gir1.2-gtk-4.0",
        "gir1.2-adw-1",
        "gir1.2-webkit-6.0",
        "gobject-introspection",
    ):
        assert package in result.stdout


@pytest.mark.parametrize(
    ("manager", "packages"),
    [
        ("pacman", {"cairo"}),
        ("dnf", {"cairo-devel", "cairo-gobject-devel"}),
        ("apt", {"libcairo2-dev"}),
        ("zypper", {"cairo-devel"}),
        ("apk", {"cairo-dev"}),
        ("xbps", {"cairo-devel"}),
    ],
)
def test_dependency_report_includes_cairo_when_build_dependency_is_missing(
    isolated_environment, installer_tools, manager, packages
):
    source = section("install.sh", "install_source_kind() {", "# 3. Choose and Prepare")
    result = run_bash(
        LOG_FUNCTIONS
        + source
        + """
detect_os_pkg_manager() { PKG_MGR="$TEST_MANAGER"; PKG_MGR_CMD="$TEST_MANAGER install"; OS_ID_CORPUS=""; }
check_system_dependencies
""",
        {
            **isolated_environment,
            "PATH": f"{installer_tools}:{os.environ['PATH']}",
            "CAIRO_STATUS": "1",
            "TEST_MANAGER": manager,
            "RED": "",
            "RESET": "",
            "BOLD": "",
            "YELLOW": "",
        },
    )
    assert result.returncode == 1
    assert "Cairo development files" in result.stdout
    assert packages <= set(result.stdout.split())


@pytest.mark.parametrize("missing", ["all", "uv", "cairo_gobject"])
def test_fedora_preflight_reports_one_complete_command_before_installing(
    isolated_environment, missing
):
    source = section("install.sh", "detect_os_pkg_manager() {", "# 3. Choose and Prepare")
    result = run_bash(
        LOG_FUNCTIONS
        + 'info() { echo "$1"; };\n'
        + source
        + """
detect_os_pkg_manager() { OS_ID_CORPUS=' fedora '; select_package_manager "$OS_ID_CORPUS" false; }
command() {
    case "$*" in
        '-v pacman'|'-v unrar'|'-v bsdtar'|'-v pipx') return 1 ;;
        '-v dnf') return 0 ;;
        '-v uv') [ "$TEST_MISSING" != all ] && [ "$TEST_MISSING" != uv ] ;;
        '-v cc'|'-v pkg-config'|'-v flock'|'-v gsettings') [ "$TEST_MISSING" != all ] ;;
        *) builtin command "$@" ;;
    esac
}
pkg-config() {
    [ "$TEST_MISSING" != all ] || return 1
    [ "$TEST_MISSING" != cairo_gobject ] || [ "$*" != '--exists cairo-gobject' ]
}
g-ir-inspect() { [ "$TEST_MISSING" != all ]; }
check_system_dependencies
""",
        {
            **isolated_environment,
            "TEST_MISSING": missing,
            "RED": "",
            "RESET": "",
            "BOLD": "",
            "YELLOW": "",
        },
    )
    assert result.returncode == 1
    assert "Missing required system dependencies" in result.stderr
    commands = [line.strip() for line in result.stdout.splitlines() if "dnf install " in line]
    assert len(commands) == 1
    command = shlex.split(commands[0])
    assert command[:2] == ["dnf", "install"]
    assert "sudo" not in result.stdout + result.stderr
    expected = {
        "all": {
            "uv",
            "gcc",
            "pkgconf-pkg-config",
            "cairo-devel",
            "cairo-gobject-devel",
            "glib2-devel",
            "gobject-introspection-devel",
            "gtk4",
            "libadwaita",
            "webkitgtk6.0",
            "util-linux",
            "gsettings-desktop-schemas",
        },
        "uv": {"uv"},
        "cairo_gobject": {"cairo-gobject-devel"},
    }[missing]
    assert expected <= set(command[2:])
    assert len(command[2:]) == len(set(command[2:]))
    assert "bsdtar" in command
    assert "optional RAR/icon packages" in result.stdout
    assert "rerun ./install.sh" in result.stdout
    assert not Path(isolated_environment["DEFAULT_INSTALL_DIR"]).exists()


@pytest.mark.parametrize(
    "manager", ["pacman", "dnf", "apt-get", "zypper", "apk", "xbps-install", "rpm-ostree"]
)
def test_detected_package_commands_omit_privilege_wrappers(isolated_environment, manager):
    source = section("install.sh", "detect_os_pkg_manager() {", "install_source_kind() {")
    result = run_bash(
        source
        + """
command() { [ "$*" = "-v $TEST_MANAGER" ]; }
select_package_manager ' unknown ' false
printf '%s\\n' "$PKG_MGR_CMD"
""",
        {**isolated_environment, "TEST_MANAGER": manager},
    )
    assert result.returncode == 0, result.stderr
    expected = "apt" if manager == "apt-get" else manager
    assert shlex.split(result.stdout)[0] == expected
    assert "sudo" not in result.stdout


@pytest.mark.parametrize("distribution", ["ubuntu", "debian"])
@pytest.mark.parametrize("missing_native_dependency", [False, True])
def test_apt_guidance_uses_bsdtar_and_identifies_ubuntu_repository_requirement(
    isolated_environment, distribution, missing_native_dependency
):
    source = section("install.sh", "detect_os_pkg_manager() {", "# 3. Choose and Prepare")
    result = run_bash(
        LOG_FUNCTIONS
        + 'info() { echo "$1"; };\n'
        + source
        + """
detect_os_pkg_manager() { PKG_MGR=apt; PKG_MGR_CMD='apt install'; OS_ID_CORPUS=" $TEST_DISTRIBUTION "; }
command() {
    case "$*" in
        '-v unrar'|'-v bsdtar'|'-v add-apt-repository') return 1 ;;
        *) builtin command "$@" ;;
    esac
}
check_system_dependencies
""",
        {
            **isolated_environment,
            "TEST_DISTRIBUTION": distribution,
            "CAIRO_GOBJECT_STATUS": "1" if missing_native_dependency else "0",
            "RED": "",
            "RESET": "",
            "BOLD": "",
            "YELLOW": "",
        },
    )
    assert result.returncode == int(missing_native_dependency), result.stderr
    commands = [line for line in result.stdout.splitlines() if "apt install " in line]
    package_command = next(line for line in commands if "libarchive-tools" in line)
    assert "unrar" not in shlex.split(package_command)
    if missing_native_dependency:
        assert "libcairo2-dev" in package_command
    else:
        assert "Missing required" not in result.stderr
    if distribution == "ubuntu":
        assert "apt install software-properties-common" in result.stdout
        assert "add-apt-repository -y universe" in result.stdout
        assert result.stdout.index("add-apt-repository") < result.stdout.rindex("apt update")
    else:
        assert "add-apt-repository" not in result.stdout
        assert "software-properties-common" not in result.stdout
    assert result.stdout.index("apt update") < result.stdout.index(package_command)
    assert "sudo" not in result.stdout


def dependency_report(
    env,
    manager,
    missing,
    *,
    pipx_available=False,
    optional_rar=False,
    modern_tools=False,
    corpus=None,
):
    source = section("install.sh", "detect_os_pkg_manager() {", "# 3. Choose and Prepare")
    icons = Path(env["XDG_DATA_HOME"]) / "icons/Adwaita"
    icons.mkdir(parents=True, exist_ok=True)
    return run_bash(
        LOG_FUNCTIONS
        + 'info() { echo "$1"; };\n'
        + source
        + """
detect_os_pkg_manager() {
    OS_ID_CORPUS="$TEST_OS_CORPUS"
    select_package_manager "$OS_ID_CORPUS" false
}
install_source_kind() { echo git; }
missing() { [ "$TEST_MISSING" = "$1" ] || [ "$TEST_MISSING" = all ]; }
command() {
    case "$*" in
        '-v uv') ! missing uv ;;
        '-v cc') ! missing compiler ;;
        '-v pkg-config') ! missing pkgconfig ;;
        '-v g-ir-inspect') [ "$TEST_MODERN_TOOLS" = false ] && ! missing typelib_tools ;;
        '-v gi-inspect-typelib') [ "$TEST_MODERN_TOOLS" = true ] && ! missing typelib_tools ;;
        '-v git') ! missing git ;;
        '-v flock') ! missing flock ;;
        '-v xdg-mime') ! missing desktop ;;
        '-v gsettings') ! missing settings_tools ;;
        '-v unrar'|'-v bsdtar') [ "$TEST_OPTIONAL_RAR" = false ] ;;
        '-v pipx') [ "$TEST_PIPX" = true ] ;;
        '-v add-apt-repository') return 0 ;;
        '-v pacman'|'-v dnf'|'-v dnf5'|'-v apt-get'|'-v apt'|'-v zypper'|'-v apk'|'-v xbps-install'|'-v rpm-ostree') return 1 ;;
        *) builtin command "$@" ;;
    esac
}
pkg-config() {
    ! missing pkgconfig || return 1
    case "${@: -1}" in
        girepository-2.0) ! missing gi ;;
        cairo) ! missing cairo ;;
        cairo-gobject) ! missing cairo_gobject ;;
        *) return 1 ;;
    esac
}
g-ir-inspect() {
    case "$*" in
        'Gtk --version=4.0 --print-shlibs'|'Adw --version=1 --print-shlibs') ! missing gtk4_adw ;;
        'WebKit --version=6.0 --print-shlibs') ! missing webkitgtk ;;
        *) return 1 ;;
    esac
}
gi-inspect-typelib() {
    case "$*" in
        'Gtk --typelib-version=4.0 --print-shlibs'|'Adw --typelib-version=1 --print-shlibs') ! missing gtk4_adw ;;
        'WebKit --typelib-version=6.0 --print-shlibs') ! missing webkitgtk ;;
        *) return 1 ;;
    esac
}
gsettings() { if ! missing schemas; then printf '%s\\n' org.gnome.desktop.interface; fi; }
cp() { ! missing filetools && builtin command cp "$@"; }
check_system_dependencies
""",
        {
            **env,
            "TEST_OS_CORPUS": corpus
            if corpus is not None
            else {
                "pacman": " arch ",
                "dnf": " fedora ",
                "apt": " ubuntu debian ",
                "zypper": " opensuse-tumbleweed suse ",
                "apk": " alpine ",
                "xbps": " void ",
                "unknown": " unknown ",
            }[manager],
            "TEST_MISSING": missing,
            "TEST_PIPX": str(pipx_available).lower(),
            "TEST_OPTIONAL_RAR": str(optional_rar).lower(),
            "TEST_MODERN_TOOLS": str(modern_tools).lower(),
            "RED": "",
            "RESET": "",
            "BOLD": "",
            "YELLOW": "",
        },
    )


PACKAGE_COMMANDS = {
    "pacman": "pacman -S --needed",
    "dnf": "dnf install",
    "apt": "apt install",
    "zypper": "zypper install",
    "apk": "apk add",
    "xbps": "xbps-install -S",
}


@pytest.mark.parametrize("manager", list(PACKAGE_COMMANDS))
@pytest.mark.parametrize(
    "missing",
    [
        "uv",
        "compiler",
        "pkgconfig",
        "gi",
        "cairo",
        "cairo_gobject",
        "typelib_tools",
        "gtk4_adw",
        "webkitgtk",
        "git",
        "flock",
        "desktop",
        "filetools",
        "schemas",
        "settings_tools",
        "all",
    ],
)
def test_each_missing_prerequisite_gets_distro_steps_and_succeeds_after_repair(
    isolated_environment, manager, missing
):
    result = dependency_report(isolated_environment, manager, missing)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Missing required system dependencies" in result.stderr
    unsupported = manager == "xbps" and missing in {
        "webkitgtk",
        "all",
        "typelib_tools",
    }
    commands = [line.strip() for line in result.stdout.splitlines() if line.startswith("    ")]
    native = [line for line in commands if line.startswith(PACKAGE_COMMANDS[manager] + " ")]
    if not (manager == "xbps" and missing == "webkitgtk"):
        assert native, result.stdout
    assert (
        "no verified package mapping" in result.stdout
        if unsupported
        else "no verified package mapping" not in result.stdout
    )
    if unsupported:
        assert "WebKitGTK 6.0" in result.stdout
        assert "AppImage" in result.stdout
        assert "libwebkit2gtk41" not in result.stdout
    assert "sudo" not in result.stdout + result.stderr
    assert "unbound variable" not in result.stderr
    assert "rerun ./install.sh" in result.stdout
    for other, prefix in PACKAGE_COMMANDS.items():
        if other != manager:
            assert not any(line.startswith(prefix + " ") for line in commands)
    for command in native:
        packages = shlex.split(command)[len(shlex.split(PACKAGE_COMMANDS[manager])) :]
        assert len(packages) == len(set(packages))
    suggested = {package for command in native for package in shlex.split(command)}
    expected_packages = {
        "uv": {"pipx"} if manager == "apt" else {"uv"},
        "compiler": {"apt": {"build-essential"}, "apk": {"build-base"}, "xbps": {"base-devel"}}.get(
            manager, {"gcc"}
        ),
        "pkgconfig": {"dnf": {"pkgconf-pkg-config"}, "pacman": {"pkgconf"}, "apk": {"pkgconf"}}.get(
            manager, {"pkg-config"}
        ),
        "gi": {
            "pacman": {"glib2", "glib2-devel", "gobject-introspection"},
            "dnf": {"glib2-devel", "gobject-introspection-devel"},
            "apt": {"libgirepository-2.0-dev", "gobject-introspection"},
            "zypper": {"glib2-devel", "gobject-introspection-devel"},
            "apk": {"glib-dev", "gobject-introspection-dev"},
            "xbps": {"glib-devel", "gobject-introspection"},
        }[manager],
        "cairo": {"pacman": {"cairo"}, "apt": {"libcairo2-dev"}, "apk": {"cairo-dev"}}.get(
            manager, {"cairo-devel"}
        ),
        "cairo_gobject": {
            "pacman": {"cairo"},
            "dnf": {"cairo-gobject-devel"},
            "apt": {"libcairo2-dev"},
            "apk": {"cairo-dev"},
        }.get(manager, {"cairo-devel"}),
        "typelib_tools": {"gobject-introspection-devel"}
        if manager in {"dnf", "zypper"}
        else {"gobject-introspection"},
        "gtk4_adw": {
            "apt": {"gir1.2-gtk-4.0", "gir1.2-adw-1"},
            "zypper": {"typelib-1_0-Gtk-4_0", "typelib-1_0-Adw-1"},
            "apk": {"gtk4.0", "libadwaita"},
        }.get(manager, {"gtk4", "libadwaita"}),
        "webkitgtk": {
            "pacman": {"webkitgtk-6.0"},
            "dnf": {"webkitgtk6.0"},
            "apt": {"gir1.2-webkit-6.0"},
            "zypper": {"typelib-1_0-WebKit-6_0"},
            "apk": {"webkit2gtk-6.0"},
            "xbps": set(),
        }[manager],
        "git": {"git"},
        "flock": {"util-linux"},
        "desktop": {"xdg-utils"},
        "filetools": {"coreutils"},
        "schemas": {"gsettings-desktop-schemas"},
        "settings_tools": {
            "pacman": {"glib2"},
            "dnf": {"glib2"},
            "apt": {"libglib2.0-bin"},
            "zypper": {"glib2-tools"},
            "apk": {"glib"},
            "xbps": {"glib"},
        }[manager],
    }
    required = (
        set().union(*expected_packages.values()) if missing == "all" else expected_packages[missing]
    )
    assert required <= suggested
    if missing == "uv":
        expected = "pipx" if manager == "apt" else "uv"
        assert native == [f"{PACKAGE_COMMANDS[manager]} {expected}"]
        assert ("    pipx install uv" in result.stdout) == (manager == "apt")
        if manager == "apt":
            assert 'export PATH="$(pipx environment --value PIPX_BIN_DIR):$PATH"' in result.stdout
    repaired = dependency_report(isolated_environment, manager, "none")
    assert repaired.returncode == 0, repaired.stdout + repaired.stderr
    assert not any(line.startswith("    ") for line in repaired.stdout.splitlines())


@pytest.mark.parametrize("manager", [*PACKAGE_COMMANDS, "unknown"])
def test_existing_pipx_supplies_uv_without_unrelated_system_commands(isolated_environment, manager):
    result = dependency_report(isolated_environment, manager, "uv", pipx_available=True)
    assert result.returncode == 1
    assert "    pipx install uv" in result.stdout
    assert "PIPX_BIN_DIR" in result.stdout
    assert not any(
        line.strip().startswith(prefix + " ")
        for line in result.stdout.splitlines()
        for prefix in PACKAGE_COMMANDS.values()
    )


@pytest.mark.parametrize("manager", list(PACKAGE_COMMANDS))
@pytest.mark.parametrize("missing", ["none", "all"])
def test_optional_rar_support_uses_free_repository_packages(isolated_environment, manager, missing):
    result = dependency_report(isolated_environment, manager, missing, optional_rar=True)
    assert result.returncode == int(missing == "all")
    expected = {"pacman": "libarchive", "apt": "libarchive-tools", "apk": "libarchive-tools"}.get(
        manager, "bsdtar"
    )
    packages = next(
        shlex.split(line.strip())[len(shlex.split(PACKAGE_COMMANDS[manager])) :]
        for line in result.stdout.splitlines()
        if line.strip().startswith(PACKAGE_COMMANDS[manager] + " ")
        and expected in shlex.split(line)
    )
    assert expected in packages
    assert "unrar" not in packages


def test_unknown_system_reports_requirements_without_foreign_package_commands(isolated_environment):
    result = dependency_report(isolated_environment, "unknown", "all")
    assert result.returncode == 1
    assert "no verified package mapping" in result.stdout
    assert "uv installation methods" in result.stdout
    assert not any(
        line.strip().startswith(prefix + " ")
        for line in result.stdout.splitlines()
        for prefix in PACKAGE_COMMANDS.values()
    )


@pytest.mark.parametrize("manager", list(PACKAGE_COMMANDS))
@pytest.mark.parametrize("missing", ["none", "gtk4_adw", "webkitgtk"])
def test_modern_typelib_inspector_does_not_require_legacy_tools(
    isolated_environment, manager, missing
):
    result = dependency_report(isolated_environment, manager, missing, modern_tools=True)
    if missing == "none":
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Missing required" not in result.stderr
        assert not any(line.startswith("    ") for line in result.stdout.splitlines())
    else:
        assert result.returncode == 1
        assert "Missing required" in result.stderr
        dependency = "GTK 4 and Libadwaita" if missing == "gtk4_adw" else "WebKitGTK"
        assert dependency in result.stdout


def test_immutable_fedora_steps_require_reboot_before_user_commands(isolated_environment):
    source = section("install.sh", "detect_os_pkg_manager() {", "# 3. Choose and Prepare")
    result = run_bash(
        LOG_FUNCTIONS
        + 'info() { echo "$1"; };\n'
        + source
        + """
OS_ID_CORPUS=' fedora '
select_package_manager "$OS_ID_CORPUS" true
command() { [ "$*" = '-v pipx' ]; }
print_dependency_installation_steps compiler uv
""",
        isolated_environment,
    )
    assert result.returncode == 0, result.stderr
    assert "rpm-ostree install gcc" in result.stdout
    assert "dnf install" not in result.stdout
    assert result.stdout.index("Reboot") < result.stdout.index("pipx install uv")


@pytest.mark.parametrize("manager", list(PACKAGE_COMMANDS))
@pytest.mark.parametrize("application_deps_missing", [False, True])
def test_release_bootstrap_reports_system_python_package_before_networking(
    isolated_environment, manager, application_deps_missing
):
    source = section("install.sh", "detect_os_pkg_manager() {", "# 3. Choose and Prepare")
    bootstrap = section("install.sh", "bootstrap_release() (", "main() {")
    result = run_bash(
        LOG_FUNCTIONS
        + 'info() { echo "$1"; };\n'
        + source
        + bootstrap
        + """
detect_os_pkg_manager() { PKG_MGR="$TEST_MANAGER"; PKG_MGR_CMD="$TEST_PACKAGE_COMMAND"; OS_ID_CORPUS=''; }
command() {
    case "$*" in
        '-v python3') return 1 ;;
        '-v uv') [ "$TEST_APPLICATION_DEPS_MISSING" = false ] ;;
        '-v pipx') return 1 ;;
        *) builtin command "$@" ;;
    esac
}
pkg-config() {
    [ "${@: -1}" != girepository-2.0 ] || [ "$TEST_APPLICATION_DEPS_MISSING" = false ]
}
bootstrap_release
""",
        {
            **isolated_environment,
            "TEST_MANAGER": manager,
            "TEST_PACKAGE_COMMAND": PACKAGE_COMMANDS[manager],
            "TEST_APPLICATION_DEPS_MISSING": str(application_deps_missing).lower(),
            "RED": "",
            "RESET": "",
            "BOLD": "",
            "YELLOW": "",
        },
    )
    assert result.returncode == 1, result.stdout + result.stderr
    expected = "python" if manager == "pacman" else "python3"
    command = next(
        line
        for line in result.stdout.splitlines()
        if line.strip().startswith(PACKAGE_COMMANDS[manager] + " ")
        and expected in shlex.split(line)
    )
    assert expected in shlex.split(command)
    if application_deps_missing:
        assert "uv (https://" in result.stdout
        assert "GIRepository 2.0 development files" in result.stdout
        assert ("pipx" if manager == "apt" else "uv") in shlex.split(command)
    assert "Python 3.11" in result.stdout + result.stderr
    assert "AppImage" in result.stdout
    assert not Path(isolated_environment["DEFAULT_INSTALL_DIR"]).exists()


@pytest.mark.parametrize(
    ("corpus", "immutable", "expected"),
    [
        (" ubuntu debian ", False, "apt install"),
        (" linuxmint ubuntu debian ", False, "apt install"),
        (" fedora ", False, "dnf install"),
        (" bazzite fedora ", True, "rpm-ostree install"),
        (" fedora ", True, "rpm-ostree install"),
        (" cachyos arch ", False, "pacman -S --needed"),
        (" opensuse-tumbleweed ", False, "zypper install"),
        (" alpine ", False, "apk add"),
        (" void ", False, "xbps-install -S"),
    ],
)
def test_os_identity_wins_over_foreign_package_managers(
    isolated_environment, corpus, immutable, expected
):
    source = section("install.sh", "detect_os_pkg_manager() {", "install_source_kind() {")
    result = run_bash(
        source
        + '\ncommand() { return 0; }\nselect_package_manager "$TEST_CORPUS" "$TEST_IMMUTABLE"\nprintf "%s" "$PKG_MGR_CMD"',
        {**isolated_environment, "TEST_CORPUS": corpus, "TEST_IMMUTABLE": str(immutable).lower()},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


def test_steamos_preflight_guidance_mentions_unminimize_and_appimage(isolated_environment):
    result = dependency_report(isolated_environment, "pacman", "cairo", corpus=" steamos arch ")
    assert result.returncode == 1
    assert "steamos-devmode enable" in result.stdout
    assert "steamos-unminimize --dev" in result.stdout
    assert "AppImage" in result.stdout


def test_installer_does_not_pipe_downloaded_scripts_to_a_shell():
    source = "\n".join(
        line
        for line in (ROOT / "install.sh").read_text().splitlines()
        if not line.lstrip().startswith("#")
    ).replace("\\\n", " ")
    assert "astral.sh/uv/install.sh" not in source
    assert not re.search(r"\b(?:curl|wget)\b[^\n]*\|\s*[^\n]*\b(?:sh|bash)\b", source)


def test_private_environment_rejects_broken_cairo_after_dependency_sync(
    isolated_environment, installer_tools, tmp_path
):
    source = section("install.sh", "setup_python_environment() {", "# 5. Desktop Integration")
    venv_bin = tmp_path / ".venv/bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(installer_tools / "python3")
    result = run_bash(
        LOG_FUNCTIONS + source + "\nsetup_python_environment",
        {
            **isolated_environment,
            "PATH": f"{installer_tools}:{os.environ['PATH']}",
            "SRC_DIR": str(tmp_path),
            "CAIRO_STATUS": "1",
            "UV_PIP_STATUS": "0",
        },
    )
    assert result.returncode == 1
    assert "private environment cannot load Cairo" in result.stderr


@pytest.mark.parametrize("failure", ["python_download", "download", "bindings", "typelibs", None])
def test_installer_provisions_locked_python314_and_checks_native_bindings(
    isolated_environment, tmp_path, failure
):
    source = section("install.sh", "setup_python_environment() {", "# 5. Desktop Integration")
    arguments = tmp_path / "uv-arguments"
    result = run_bash(
        LOG_FUNCTIONS + source + "\nsetup_python_environment",
        {
            **isolated_environment,
            "SRC_DIR": str(tmp_path / "source"),
            "UV_ARGS_LOG": str(arguments),
            "UV_PIP_STATUS": "23" if failure == "download" else "0",
            "UV_PYTHON_STATUS": "23" if failure == "python_download" else "0",
            "UV_PYTHON_DOWNLOADS": "manual",
            "GI_STATUS": "1" if failure == "bindings" else "0",
            "GTK_STATUS": "1" if failure == "typelibs" else "0",
        },
    )
    expected_arguments = [
        "python",
        "install",
        "--no-bin",
        "3.14",
    ]
    if failure != "python_download":
        expected_arguments += [
            "sync",
            "--frozen",
            "--no-dev",
            "--compile-bytecode",
            "--python",
            "3.14",
            "--project",
            str(tmp_path / "source"),
        ]
    assert arguments.read_text().splitlines() == expected_arguments
    assert result.returncode == (
        23 if failure in {"python_download", "download"} else 1 if failure else 0
    )
    if failure is None:
        assert (tmp_path / "source/.venv/bin/python").is_file()
    elif failure == "bindings":
        assert "requires Python 3.14 and PyGObject" in result.stderr
    elif failure == "typelibs":
        assert "cannot load GTK 4" in result.stderr
    elif failure == "python_download":
        assert not (tmp_path / "source/.venv").exists()


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, timeout=15)


@pytest.fixture
def upstream(tmp_path):
    path = tmp_path / "upstream"
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test Author")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "pyproject.toml").write_text('name = "dunamodmanager"\n')
    (path / ".gitignore").write_text(".venv/\n")
    git(path, "add", ".")
    git(path, "commit", "-m", "Initial fixture")
    return path


def managed_install(env, upstream):
    target = Path(env["DEFAULT_INSTALL_DIR"])
    target.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", str(upstream), str(target)], check=True, capture_output=True)
    (target / ".dmm_install_marker").write_text("dunamodmanager-install-v1\n")
    (target / ".venv").mkdir()
    (target / ".venv/keep").write_text("original environment")
    env["SCRIPT_DIR"] = str(target)
    return target


SOURCE_FUNCTION = section(
    "install.sh", "install_source_kind() {", "# 2. System Dependencies"
) + section("install.sh", "stage_release() {", "# 4. Virtual Environment")


@pytest.fixture
def installer_tools(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    commands = {
        "python3": (
            'if [[ "${1:-}" == "-c" && "${2:-}" == "import cairo"* ]]; then\n'
            '    if [[ "$2" != *"gi.require_foreign(\'cairo\')"* ]]; then exit 0; fi\n'
            '    exit "${CAIRO_STATUS:-0}"\n'
            'elif [[ "${1:-}" == "-c" && "${2:-}" == "import sys, gi"* ]]; then exit "${GI_STATUS:-0}";\n'
            'elif [[ "${1:-}" == "-c" && "${2:-}" == "import gi"* ]]; then exit "${GTK_STATUS:-0}"; fi\n'
            f'exec {shlex.quote(sys.executable)} "$@"'
        ),
        "uv": (
            'if [[ -n "${UV_ARGS_LOG:-}" ]]; then printf "%s\\n" "$@" >> "$UV_ARGS_LOG"; fi\n'
            'case "$1" in\n'
            '    python) exit "${UV_PYTHON_STATUS:-0}" ;;\n'
            '    venv) mkdir -p "${@: -1}/bin"; ln -s "$(command -v python3)" "${@: -1}/bin/python" ;;\n'
            "    sync|pip)\n"
            '        if [[ -n "${UV_REVISION_LOG:-}" ]]; then git -C "${@: -1}" rev-parse HEAD >> "$UV_REVISION_LOG"; fi\n'
            '        if [[ "${UV_PIP_STATUS:-0}" != 0 ]]; then exit "$UV_PIP_STATUS"; fi\n'
            '        if [[ "$1" == sync ]]; then mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"; ln -sf "$(command -v python3)" "$UV_PROJECT_ENVIRONMENT/bin/python"; fi\n'
            '        exit "${UV_PIP_STATUS:-0}" ;;\n'
            "    *) exit 1 ;;\n"
            "esac"
        ),
        "gsettings": "echo org.gnome.desktop.interface",
        "cc": "exit 0",
        "pkg-config": (
            'if [[ "$*" == *cairo-gobject* ]]; then exit "${CAIRO_GOBJECT_STATUS:-${CAIRO_STATUS:-0}}"; fi;\n'
            'if [[ "$*" == *cairo* ]]; then exit "${CAIRO_STATUS:-0}"; fi; exit 0'
        ),
        "g-ir-inspect": 'exit "${TYPELIB_STATUS:-0}"',
        "xdg-mime": "exit 0",
        "update-desktop-database": "exit 0",
        "gtk-update-icon-cache": "exit 0",
        "busctl": 'if [[ -n "${DBUS_RELOAD_LOG:-}" ]]; then printf "%s %s\\n" "$(basename "$0")" "$*" >> "$DBUS_RELOAD_LOG"; fi',
        "gdbus": 'if [[ -n "${DBUS_RELOAD_LOG:-}" ]]; then printf "%s %s\\n" "$(basename "$0")" "$*" >> "$DBUS_RELOAD_LOG"; fi',
        "dbus-send": 'if [[ -n "${DBUS_RELOAD_LOG:-}" ]]; then printf "%s %s\\n" "$(basename "$0")" "$*" >> "$DBUS_RELOAD_LOG"; fi',
    }
    for name, body in commands.items():
        command = tools / name
        command.write_text(f"#!/bin/bash\nset -eu\n{body}\n")
        command.chmod(0o755)
    return tools


@pytest.fixture
def legacy_install(tmp_path, isolated_environment, upstream, monkeypatch):
    """Run the local installer from a previously managed Git checkout."""
    share = upstream / "share"
    share.mkdir()
    (share / "com.github.dunarand.dunamodmanager.desktop.in").write_text(
        "[Desktop Entry]\nName=Test application\nExec=@VENV_PYTHON@ -m dunamodmanager.cli\n"
    )
    shutil.copy2(ROOT / "install.sh", upstream / "install.sh")
    git(upstream, "add", "share", "install.sh")
    git(upstream, "commit", "-m", "Include installer and desktop template")

    git_env = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{upstream.as_uri()}.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/dunarand/dunamodmanager.git",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
    }
    env = {**isolated_environment, **git_env}
    for key in (
        "HOME",
        "PATH",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        *git_env,
    ):
        monkeypatch.setenv(key, env[key])
    target = managed_install(env, upstream)

    def install():
        result = subprocess.run(
            ["bash", str(target / "install.sh"), "--yes"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (target / ".dmm_install_marker").read_text() == "dunamodmanager-install-v1\n"
        assert (target / ".venv/bin/python").is_file()

    return target, install


def revision(cwd: Path, ref: str = "HEAD") -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), "rev-parse", "--verify", ref], text=True, timeout=15
    ).strip()


@pytest.fixture
def archive_environment(isolated_environment, installer_tools):
    # A restricted PATH makes Git and network download tools genuinely absent.
    for name in (
        "bash",
        "cat",
        "chmod",
        "cp",
        "cut",
        "dirname",
        "find",
        "flock",
        "grep",
        "ln",
        "mkdir",
        "mktemp",
        "mv",
        "readlink",
        "rm",
        "rmdir",
        "sed",
        "sort",
        "stat",
    ):
        executable = shutil.which(name)
        assert executable is not None
        (installer_tools / name).symlink_to(executable)
    return {**isolated_environment, "PATH": str(installer_tools)}


def extract_release(tmp_path, version):
    payload = tmp_path / f"payload-{version}"
    (payload / "src").mkdir(parents=True)
    (payload / "src" / f"{version}.txt").write_text(version)
    (payload / "pyproject.toml").write_text('name = "dunamodmanager"\n')
    shutil.copy2(ROOT / "install.sh", payload / "install.sh")
    shutil.copy2(ROOT / "uninstall.sh", payload / "uninstall.sh")
    shutil.copytree(ROOT / "share", payload / "share")
    archive_path = tmp_path / f"{version}.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        for member in payload.iterdir():
            archive.add(member, arcname=member.name)
    extracted = tmp_path / f"extracted-{version}"
    with tarfile.open(archive_path) as archive:
        archive.extractall(extracted, filter="data")
    return extracted


def install_from_file(script, env):
    return subprocess.run(
        ["bash", str(script), "--yes"], env=env, capture_output=True, text=True, timeout=30
    )


@pytest.mark.parametrize("no_color", [False, True])
def test_terminal_preflight_renders_colors_and_preserves_existing_installation(
    archive_environment, installer_tools, tmp_path, no_color
):
    extracted = extract_release(tmp_path, "update")
    target = Path(archive_environment["DEFAULT_INSTALL_DIR"])
    target.mkdir(parents=True)
    previous = target / "previous.txt"
    previous.write_text("previous installation")
    env = {**archive_environment, "CAIRO_GOBJECT_STATUS": "1"}
    if no_color:
        env["NO_COLOR"] = "1"
    else:
        env.pop("NO_COLOR", None)
    result, output = run_terminal(["bash", str(extracted / "install.sh"), "--yes"], env)
    assert result.returncode == 1, result.stderr
    assert b"\\033" not in output
    assert (b"\x1b[" in output) is not no_color
    assert b"Cairo GObject development files" in output
    assert b"sudo" not in output
    assert previous.read_text() == "previous installation"
    assert not (target / ".venv").exists()


@pytest.mark.parametrize("no_color", [False, True])
def test_uninstaller_terminal_colors_and_keep_data_removal(
    isolated_environment, tmp_path, no_color
):
    env = dict(isolated_environment)
    extracted = extract_release(tmp_path, "original")
    installed = install_from_file(extracted / "install.sh", env)
    assert installed.returncode == 0, installed.stderr
    app = Path(env["DEFAULT_INSTALL_DIR"])
    config = Path(env["XDG_CONFIG_HOME"]) / "dunamodmanager/settings.json"
    config.parent.mkdir()
    config.write_text("user settings")
    script = extracted / "uninstall.sh"
    script.write_text(script.read_text().replace("check_running_processes\n", ":\n"))
    if no_color:
        env["NO_COLOR"] = "1"
    else:
        env.pop("NO_COLOR", None)
    reload_log = tmp_path / "dbus-reload.log"
    env["DBUS_RELOAD_LOG"] = str(reload_log)
    result, output = run_terminal(["bash", str(script), "--keep-data"], env)
    assert result.returncode == 0, result.stderr
    assert b"\\033" not in output
    assert (b"\x1b[" in output) is not no_color
    assert not app.exists()
    assert not (Path(env["HOME"]) / ".local/bin/dmm").exists()
    assert config.read_text() == "user settings"
    assert (
        "busctl --user call org.freedesktop.DBus /org/freedesktop/DBus "
        "org.freedesktop.DBus ReloadConfig" in reload_log.read_text().splitlines()
    )


RELEASE_API = "https://api.github.com/repos/dunarand/dunamodmanager/releases"
RELEASE_DOWNLOADS = "https://github.com/dunarand/dunamodmanager/releases/download"


@pytest.fixture
def release_bootstrap(archive_environment, installer_tools, tmp_path):
    # Intercept HTTPS below urllib's opener. Every request must match a fixture.
    transport = tmp_path / "fixture_transport.py"
    transport.write_text(
        """import io
import json
import sys
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path

routes_file = Path(sys.argv.pop(1))
routes = json.loads(routes_file.read_text())

def https_open(self, request):
    with routes_file.with_suffix(".log").open("a") as log:
        print(request.full_url, file=log)
    route = routes.get(request.full_url)
    if route is None:
        raise urllib.error.URLError("Unexpected request: " + request.full_url)
    if isinstance(route, int):
        raise urllib.error.HTTPError(request.full_url, route, "Fixture HTTP error", {}, None)
    response = urllib.response.addinfourl(
        io.BytesIO(routes_file.with_name(route).read_bytes()), Message(), request.full_url, 200
    )
    response.msg = "OK"
    return response

urllib.request.HTTPSHandler.https_open = https_open
sys.argv[0] = "-"
exec(compile(sys.stdin.read(), "<release bootstrap>", "exec"))
"""
    )
    routes_file = tmp_path / "routes.json"
    log = routes_file.with_suffix(".log")
    python = installer_tools / "python3"
    local_python = python.rename(installer_tools / "python3-local")
    python.write_text(
        "#!/bin/bash\n"
        'if [[ "${1:-}" == "-I" && "${2:-}" == "-" ]]; then\n'
        f"    exec {shlex.quote(sys.executable)} -I {shlex.quote(str(transport))} "
        f'{shlex.quote(str(routes_file))} "${{@:3}}"\n'
        "fi\n"
        f'exec {shlex.quote(str(local_python))} "$@"\n'
    )
    python.chmod(0o755)
    downloads = tmp_path / "downloads"
    downloads.mkdir()

    def run(routes, *args, **overrides):
        route_map = {}
        for index, (url, payload) in enumerate(routes.items()):
            if isinstance(payload, int):
                route_map[url] = payload
                continue
            path = tmp_path / f"response-{index}"
            if isinstance(payload, bytes):
                path.write_bytes(payload)
            else:
                path.write_text(json.dumps(payload))
            route_map[url] = path.name
        routes_file.write_text(json.dumps(route_map))
        log.unlink(missing_ok=True)
        result = subprocess.run(
            ["bash", "-s", "--", "--yes", *args],
            input=(ROOT / "install.sh").read_text(),
            cwd=tmp_path,
            env={**archive_environment, "TMPDIR": str(downloads), **overrides},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert not list(downloads.iterdir())
        return result, log.read_text().splitlines() if log.exists() else []

    return run


def release_metadata(tag, prerelease=True, **overrides):
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "draft": False,
        "published_at": "2026-01-01T00:00:00Z",
        **overrides,
    }


def published_release(tmp_path, tag, *, prerelease=True, verification="checksum", unsafe=False):
    prefix = f"dunamodmanager-{tag}"
    payload = tmp_path / prefix
    (payload / "src/dunamodmanager").mkdir(parents=True)
    (payload / "src/dunamodmanager/__init__.py").write_text(f"VERSION = {tag[1:]!r}\n")
    (payload / "pyproject.toml").write_text(
        f'[project]\nname = "dunamodmanager"\nversion = "{tag[1:]}"\n'
    )
    shutil.copy2(ROOT / "install.sh", payload / "install.sh")
    shutil.copy2(ROOT / "uninstall.sh", payload / "uninstall.sh")
    shutil.copytree(ROOT / "share", payload / "share")
    (payload / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts/uninstall_data.py", payload / "scripts/uninstall_data.py")

    name = f"{prefix}.tar.gz"
    package = io.BytesIO()
    with tarfile.open(fileobj=package, mode="w:gz") as archive:
        archive.add(payload, arcname=prefix)
        if unsafe:
            archive.addfile(tarfile.TarInfo(f"{prefix}/../outside"))
    package_bytes = package.getvalue()
    digest = hashlib.sha256(package_bytes).hexdigest()
    assets = {name: package_bytes}
    if verification == "manifest":
        assets["release-manifest.json"] = {
            "stage": "alpha" if prerelease else "stable",
            "tag": tag,
            "version": tag[1:],
            "tarball_name": name,
            "tarball_url": f"{RELEASE_DOWNLOADS}/{tag}/{name}",
            "sha256": digest,
        }
    else:
        if verification == "mismatch":
            digest = "0" * 64
        assets[f"{name}.sha256"] = f"{digest}  {name}\n".encode()

    downloads = {f"{RELEASE_DOWNLOADS}/{tag}/{name}": content for name, content in assets.items()}
    metadata = release_metadata(
        tag,
        prerelease,
        assets=[{"name": url.rsplit("/", 1)[1], "browser_download_url": url} for url in downloads],
    )
    return metadata, downloads


def assert_installed_release(env, version):
    app = Path(env["DEFAULT_INSTALL_DIR"])
    assert (app / "src/dunamodmanager/__init__.py").read_text() == f"VERSION = {version!r}\n"
    assert (app / ".dmm_install_marker").read_text() == "dunamodmanager-install-v1\n"
    assert (app / "uninstall.sh").is_file()
    assert (app / "scripts/uninstall_data.py").is_file()
    assert (app / ".venv/bin/python").is_file()
    assert (Path(env["HOME"]) / ".local/bin/dmm").is_file()
    assert not (app / ".git").exists()


def test_preview_bootstrap_installs_highest_version_across_release_pages(
    release_bootstrap, archive_environment, tmp_path
):
    entry, downloads = published_release(tmp_path, "v0.1.10")
    first_page = [
        release_metadata("v9.9.9", draft=True),
        release_metadata("v8.8.8", published_at=None),
        release_metadata("v5.0.0-alpha"),
        *(release_metadata(f"v0.1.{patch}") for patch in range(9, 2, -1)),
    ]
    page1 = f"{RELEASE_API}?per_page=10&page=1"
    page2 = f"{RELEASE_API}?per_page=10&page=2"
    result, requests = release_bootstrap(
        {**downloads, page1: first_page, page2: [entry]}, "--channel", "preview"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert requests[:2] == [page1, page2]
    assert set(requests[2:]) == set(downloads)
    assert_installed_release(archive_environment, "0.1.10")


@pytest.mark.parametrize("channel", [None, "preview"])
def test_bootstrap_installs_stable_release(
    release_bootstrap, archive_environment, tmp_path, channel
):
    entry, downloads = published_release(tmp_path, "v1.2.0", prerelease=False)
    if channel == "preview":
        endpoint = f"{RELEASE_API}?per_page=10&page=1"
        payload = [release_metadata("v1.1.5"), entry]
        args = ("--channel", "preview")
    else:
        endpoint = f"{RELEASE_API}/latest"
        payload = entry
        args = ()
    result, requests = release_bootstrap({**downloads, endpoint: payload}, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert requests[0] == endpoint
    assert_installed_release(archive_environment, "1.2.0")


def test_bootstrap_installs_exact_prerelease_tag_using_manifest(
    release_bootstrap, archive_environment, tmp_path
):
    tag = "v0.1.2"
    entry, downloads = published_release(tmp_path, tag, verification="manifest")
    endpoint = f"{RELEASE_API}/tags/{tag}"
    result, requests = release_bootstrap({**downloads, endpoint: entry}, "--tag", tag)
    assert result.returncode == 0, result.stdout + result.stderr
    assert requests[0] == endpoint
    assert set(requests[1:]) == set(downloads)
    assert_installed_release(archive_environment, "0.1.2")


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("mismatch", "SHA-256 verification failed"),
        ("unsafe", "Unsafe member in release archive"),
        ("download", "HTTP Error 503"),
        ("setup", "previous application and desktop files were restored"),
    ],
)
def test_bootstrap_failure_preserves_existing_installation(
    release_bootstrap, archive_environment, tmp_path, failure, message
):
    env = archive_environment
    app = Path(env["DEFAULT_INSTALL_DIR"])
    original = extract_release(tmp_path, "original")
    result = install_from_file(original / "install.sh", env)
    assert result.returncode == 0, result.stdout + result.stderr
    (app / ".venv/keep").write_text("previous environment")
    launcher = Path(env["HOME"]) / ".local/bin/dmm"
    original_launcher = launcher.read_bytes()

    tag = "v0.1.11"
    entry, downloads = published_release(
        tmp_path,
        tag,
        verification="mismatch" if failure == "mismatch" else "checksum",
        unsafe=failure == "unsafe",
    )
    if failure == "download":
        downloads[f"{RELEASE_DOWNLOADS}/{tag}/dunamodmanager-{tag}.tar.gz"] = 503
    setup_status = "23" if failure == "setup" else "0"
    result, _ = release_bootstrap(
        {**downloads, f"{RELEASE_API}/tags/{tag}": entry},
        "--tag",
        tag,
        UV_PIP_STATUS=setup_status,
    )
    assert result.returncode == (23 if failure == "setup" else 1)
    assert message in result.stderr
    assert (app / ".venv/keep").read_text() == "previous environment"
    assert (app / "src/original.txt").read_text() == "original"
    assert not (app / "src/dunamodmanager").exists()
    assert launcher.read_bytes() == original_launcher
    assert not list(app.parent.glob("app.candidate.*"))
    assert not list(app.parent.glob("app.backup.*"))


def test_bootstrap_without_stable_release_points_to_preview(release_bootstrap, archive_environment):
    endpoint = f"{RELEASE_API}/latest"
    result, requests = release_bootstrap({endpoint: 404})
    assert result.returncode == 1
    assert "Use --channel preview" in result.stderr
    assert requests == [endpoint]
    assert not Path(archive_environment["DEFAULT_INSTALL_DIR"]).exists()


def test_extracted_release_installs_and_updates_without_git(archive_environment, tmp_path):
    env = archive_environment
    target = Path(env["DEFAULT_INSTALL_DIR"])
    original = extract_release(tmp_path, "original")
    (original / "unrelated.txt").write_text("keep with downloads")

    result = install_from_file(original / "install.sh", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (target / "src/original.txt").read_text() == "original"
    assert (target / ".dmm_install_marker").read_text() == "dunamodmanager-install-v1\n"
    assert (target / ".venv/bin/python").is_file()
    assert not (original / ".venv").exists()
    assert not (target / "unrelated.txt").exists()
    assert not (target / ".git").exists()

    (target / "user-file").write_text("keep with previous tree")
    update = extract_release(tmp_path, "update")
    result = install_from_file(update / "install.sh", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (target / "src/update.txt").read_text() == "update"
    assert not (target / "src/original.txt").exists()
    assert (target / ".dmm_install_marker").read_text() == "dunamodmanager-install-v1\n"
    (backup,) = target.parent.glob("app.backup.*")
    assert (backup / "user-file").read_text() == "keep with previous tree"
    assert (backup / "src/original.txt").read_text() == "original"

    wrapped = target.parent / "app.backup.wrapped" / "app"
    wrapped.mkdir(parents=True)
    shutil.copy2(target / ".dmm_install_marker", wrapped)
    newer = extract_release(tmp_path, "newer")
    helper = Path("src/dunamodmanager/core/services/release_backups.py")
    (newer / helper).parent.mkdir(parents=True)
    shutil.copy2(ROOT / helper, newer / helper)
    failed = install_from_file(newer / "install.sh", {**env, "UV_PIP_STATUS": "23"})
    assert failed.returncode != 0
    assert backup.exists() and wrapped.exists()
    result = install_from_file(newer / "install.sh", env)
    assert result.returncode == 0, result.stdout + result.stderr
    (remaining,) = target.parent.glob("app.backup.*")
    assert (remaining / "src/update.txt").read_text() == "update"
    assert (target / "src/newer.txt").read_text() == "newer"


@pytest.mark.parametrize("already_installed", [False, True])
@pytest.mark.parametrize("failure", ["python_download", "dependency_sync"])
def test_failed_release_install_rolls_back_managed_tree(
    archive_environment, tmp_path, already_installed, failure
):
    env = archive_environment
    target = Path(env["DEFAULT_INSTALL_DIR"])
    if already_installed:
        original = extract_release(tmp_path, "original")
        result = install_from_file(original / "install.sh", env)
        assert result.returncode == 0, result.stdout + result.stderr
        (target / ".venv/keep").write_text("previous environment")
    update = extract_release(tmp_path, "update")
    failure_key = "UV_PYTHON_STATUS" if failure == "python_download" else "UV_PIP_STATUS"
    result = install_from_file(update / "install.sh", {**env, failure_key: "23"})
    assert result.returncode == 23, result.stdout + result.stderr
    assert not list(target.parent.glob("app.candidate.*"))
    assert not list(target.parent.glob("app.backup.*"))
    if already_installed:
        assert (target / ".venv/keep").read_text() == "previous environment"
        assert (target / "src/original.txt").read_text() == "original"
        assert (target / ".dmm_install_marker").read_text() == "dunamodmanager-install-v1\n"
        assert not (target / "src/update.txt").exists()
    else:
        assert not target.exists()


def test_install_reinstall_and_uninstall_preserve_preexisting_icon_aliases(
    archive_environment, installer_tools, tmp_path
):
    env = archive_environment
    icons = Path(env["ICONS_DIR"])
    icons.mkdir(parents=True)
    canonical = icons / "com.github.dunarand.dunamodmanager.svg"
    personal = icons / "dmm.svg"
    personal.write_bytes(b"personal icon")
    same_target = icons / "dunamodmanager.svg"
    same_target.symlink_to(canonical.name)
    initial_link = same_target.lstat()
    launcher = Path(env["HOME"]) / ".local/bin/dmm"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("personal launcher")
    extracted = extract_release(tmp_path, "original")

    mime = installer_tools / "xdg-mime"
    mime.write_text('#!/bin/bash\n[ "$1" = query ] || exit "${MIME_STATUS:-0}"\n')
    result = install_from_file(extracted / "install.sh", {**env, "MIME_STATUS": "23"})
    assert result.returncode == 23, result.stderr
    assert not canonical.exists()
    assert personal.read_bytes() == b"personal icon"
    assert os.path.samestat(same_target.lstat(), initial_link)

    for script in (extracted / "install.sh", Path(env["DEFAULT_INSTALL_DIR"]) / "install.sh"):
        result = install_from_file(script, env)
        assert result.returncode == 0, result.stderr
        assert personal.read_bytes() == b"personal icon"
        assert os.path.samestat(same_target.lstat(), initial_link)
        assert same_target.read_bytes() == canonical.read_bytes()
        assert launcher.read_text() == "personal launcher"

    result = uninstall_without_host_process_scan(
        {**env, "PATH": f"{env['PATH']}:{os.environ['PATH']}"}, "--keep-data"
    )
    assert result.returncode == 0, result.stderr
    assert not canonical.exists()
    assert personal.read_bytes() == b"personal icon"
    assert os.path.samestat(same_target.lstat(), initial_link)
    assert launcher.read_text() == "personal launcher"


@pytest.mark.parametrize("reinstall", [False, True])
def test_icon_alias_ownership_survives_interruption_and_replacement(
    archive_environment, installer_tools, tmp_path, reinstall
):
    env = archive_environment
    icons = Path(env["ICONS_DIR"])
    canonical = icons / "com.github.dunarand.dunamodmanager.svg"
    owned = icons / "dunamodmanager.svg"
    interrupted = icons / "dmm.svg"
    extracted = extract_release(tmp_path, "original")

    ln = installer_tools / "ln"
    original_ln = ln.resolve()
    ln.unlink()
    ln.write_text(
        "#!/bin/bash\n"
        'if [[ "${KILL_ALIAS_INSTALL:-}" == yes && "$1" == -PT && "${@: -1}" == */dmm.svg ]]; then\n'
        '    kill -KILL "$PPID"\n'
        "    exit 23\n"
        "fi\n"
        f'exec {shlex.quote(str(original_ln))} "$@"\n'
    )
    ln.chmod(0o755)
    result = install_from_file(
        extracted / "install.sh", {**env, "KILL_ALIAS_INSTALL": "yes", "TMPDIR": str(tmp_path)}
    )
    assert result.returncode == -9, result.stdout + result.stderr
    assert owned.readlink() == Path(canonical.name)
    assert not os.path.lexists(interrupted)
    assert canonical.is_file()
    assert_installed = Path(env["DEFAULT_INSTALL_DIR"])
    assert (assert_installed / ".dmm_install_marker").is_file()

    if reinstall:
        result = install_from_file(assert_installed / "install.sh", env)
        assert result.returncode == 0, result.stderr
        assert interrupted.readlink() == Path(canonical.name)
        interrupted.unlink()
        interrupted.symlink_to(canonical.name)

    result = uninstall_without_host_process_scan(
        {**env, "PATH": f"{env['PATH']}:{os.environ['PATH']}"}, "--keep-data"
    )
    assert result.returncode == 0, result.stderr
    assert not os.path.lexists(owned)
    assert not canonical.exists()
    assert interrupted.is_symlink() is reinstall
    assert not list(icons.glob(".com.github.dunarand.dunamodmanager.svg.*"))


def test_extracted_release_refuses_linked_payload(archive_environment, tmp_path):
    release = extract_release(tmp_path, "linked")
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_text("personal data")
    (release / "src/link").symlink_to(unrelated)
    result = install_from_file(release / "install.sh", archive_environment)
    target = Path(archive_environment["DEFAULT_INSTALL_DIR"])
    assert result.returncode != 0
    assert "Unexpected linked or special file" in result.stderr
    assert unrelated.read_text() == "personal data"
    assert not target.exists()
    assert not list(target.parent.glob("app.candidate.*"))


def test_reinstall_keeps_tagged_checkout_when_branch_is_ahead(legacy_install, upstream):
    target, install = legacy_install
    install()
    git(upstream, "tag", "v1.0.0")
    git(upstream, "commit", "--allow-empty", "-m", "Unreleased branch tip")
    git(target, "fetch", "--tags", "origin")
    git(target, "checkout", "--detach", "refs/tags/v1.0.0")
    selected = revision(upstream, "refs/tags/v1.0.0^{commit}")
    assert selected != revision(upstream)

    install()
    assert revision(target) == selected


def test_managed_install_applies_successive_selected_releases(
    legacy_install, isolated_environment, tmp_path, upstream, monkeypatch
):
    target, install = legacy_install
    install()
    original = revision(target)
    tracked_file = target / "pyproject.toml"
    original_contents = tracked_file.read_text()
    service = DmmUpdateService(
        app_root=target, current_version="1.0.0", cache_file=tmp_path / "release-cache.json"
    )
    refresh_log = tmp_path / "uv-revisions"
    monkeypatch.setenv("UV_REVISION_LOG", str(refresh_log))
    launcher = Path(isolated_environment["HOME"]) / ".local/bin/dmm"
    desktop = (
        Path(isolated_environment["DESKTOP_DIR"]) / "com.github.dunarand.dunamodmanager.desktop"
    )
    desktop_template = upstream / "share/com.github.dunarand.dunamodmanager.desktop.in"
    original_desktop = desktop_template.read_text()

    init_file = upstream / "src/dunamodmanager/__init__.py"
    init_file.parent.mkdir(parents=True, exist_ok=True)
    init_file.write_text("", encoding="utf-8")
    (upstream / "pyproject.toml").write_text(
        '[project]\nname = "dunamodmanager"\nversion = "1.1.0"\n', encoding="utf-8"
    )
    desktop_template.write_text(original_desktop.replace("Test application", "First release"))
    git(upstream, "add", "src/dunamodmanager/__init__.py")
    git(upstream, "commit", "-am", "First release")
    git(upstream, "tag", "-a", "v1.1.0", "-m", "First release")
    (upstream / "pyproject.toml").write_text(
        '[project]\nname = "dunamodmanager"\nversion = "1.2.0"\n', encoding="utf-8"
    )
    desktop_template.write_text(original_desktop.replace("Test application", "Second release"))
    git(upstream, "commit", "-am", "Second release")
    git(upstream, "tag", "v1.2.0")
    git(upstream, "commit", "--allow-empty", "-m", "Unreleased branch tip")
    first = DmmReleaseInfo("1.1.0", "v1.1.0", "", "", is_newer=True)
    second = DmmReleaseInfo("1.2.0", "v1.2.0", "", "", is_newer=True)

    tracked_file.write_text(original_contents + "# user edit\n")
    blocked = service.apply_update(first)
    assert not blocked.success and not blocked.needs_restart
    assert "uncommitted local changes" in blocked.message
    assert revision(target) == original
    assert tracked_file.read_text().endswith("# user edit\n")
    assert not refresh_log.exists()
    tracked_file.write_text(original_contents)

    refreshed = []
    for release, desktop_name in ((first, "First release"), (second, "Second release")):
        selected = revision(upstream, f"refs/tags/{release.tag_name}^{{commit}}")
        assert selected != revision(upstream)
        launcher.write_text("#!/usr/bin/env bash\n# DMM_MANAGED_LAUNCHER v1\nexit 99\n")
        result = service.apply_update(release)
        assert result.success and result.needs_restart, result.message
        assert result.new_version == release.version
        assert revision(target) == selected
        refreshed.append(selected)
        assert refresh_log.read_text().splitlines() == refreshed
        assert f"Name={desktop_name}\n" in desktop.read_text()
        command = next(
            line[5:] for line in desktop.read_text().splitlines() if line.startswith("Exec=")
        )
        assert shlex.split(command) == [
            str(target / ".venv/bin/python"),
            "-m",
            "dunamodmanager.cli",
        ]
        interpreter = shlex.quote(str(target / ".venv/bin/python"))
        assert f'exec {interpreter} -m dunamodmanager.cli "$@"' in launcher.read_text()
        assert launcher.stat().st_mode & 0o100
        install()
        assert revision(target) == selected
        service = DmmUpdateService(
            app_root=target, current_version=release.version, cache_file=service.cache_file
        )


def test_installer_rerun_succeeds_after_managed_update_dependency_rollback(
    legacy_install, tmp_path, upstream, monkeypatch
):
    target, install = legacy_install
    install()
    git(upstream, "tag", "v1.0.0")
    git(upstream, "commit", "--allow-empty", "-m", "Next release")
    git(upstream, "tag", "v1.1.0")
    git(target, "fetch", "--no-tags", "origin", "refs/tags/v1.0.0:refs/tags/v1.0.0")
    git(target, "checkout", "--detach", "refs/tags/v1.0.0")
    v1_commit = revision(target)

    sentinel = target / ".venv/working_v1"
    sentinel.write_text("v1 environment")

    def mutate_then_fail(self):
        (self.app_root / ".venv/working_v1").write_text("corrupted by v1.1.0")
        raise subprocess.CalledProcessError(1, ["uv"])

    monkeypatch.setattr(DmmUpdateService, "_refresh_virtualenv", mutate_then_fail)
    service = DmmUpdateService(
        app_root=target, current_version="1.0.0", cache_file=tmp_path / "release-cache.json"
    )
    failed = service.apply_update(DmmReleaseInfo("1.1.0", "v1.1.0", "", "", is_newer=True))
    assert not failed.success and not failed.needs_restart
    assert revision(target) == v1_commit
    assert sentinel.read_text() == "v1 environment"

    install()
    assert revision(target) == v1_commit


def test_failed_dependency_install_restores_old_managed_tree(isolated_environment, upstream):
    target = managed_install(isolated_environment, upstream)
    (upstream / "new.txt").write_text("new version")
    git(upstream, "add", ".")
    git(upstream, "commit", "-m", "New fixture version")
    result = run_bash(
        LOG_FUNCTIONS
        + SOURCE_FUNCTION
        + INSTALL_FUNCTIONS
        + "\ntrap finish_installation EXIT\ndetermine_source_directory\nexit 23",
        {**isolated_environment, "REPO_URL": str(upstream)},
    )
    assert result.returncode == 23
    assert not (target / "new.txt").exists()
    assert (target / ".venv/keep").read_text() == "original environment"
    assert not list(target.parent.glob("app.backup.*"))
    assert not list(target.parent.glob("app.candidate.*"))


@pytest.mark.parametrize("failure", ["network", "dirty", "diverged"])
def test_failed_update_never_reclones_over_current_files(isolated_environment, upstream, failure):
    target = managed_install(isolated_environment, upstream)
    if failure == "dirty":
        (target / "personal.txt").write_text("keep")
    if failure == "diverged":
        git(target, "config", "user.name", "Test Author")
        git(target, "config", "user.email", "test@example.invalid")
        (target / "local.txt").write_text("local commit")
        git(target, "add", "local.txt")
        git(target, "commit", "-m", "Local fixture version")
        (upstream / "remote.txt").write_text("remote commit")
        git(upstream, "add", ".")
        git(upstream, "commit", "-m", "Remote fixture version")
    original = (target / "pyproject.toml").read_bytes()
    result = run_bash(
        LOG_FUNCTIONS
        + SOURCE_FUNCTION
        + INSTALL_FUNCTIONS
        + "\ntrap finish_installation EXIT\ndetermine_source_directory",
        {
            **isolated_environment,
            "REPO_URL": str(upstream / "missing" if failure == "network" else upstream),
        },
    )
    assert result.returncode != 0
    assert (target / "pyproject.toml").read_bytes() == original
    assert (target / ".venv/keep").exists()
    if failure == "dirty":
        assert (target / "personal.txt").read_text() == "keep"
    if failure == "diverged":
        assert (target / "local.txt").read_text() == "local commit"
        assert not (target / "remote.txt").exists()


def test_unowned_install_directory_is_preserved(isolated_environment):
    target = Path(isolated_environment["DEFAULT_INSTALL_DIR"])
    target.mkdir(parents=True)
    (target / "personal").write_text("keep")
    (target / "pyproject.toml").write_text('name = "dunamodmanager"\n')
    (target / ".git").mkdir()
    result = run_bash(
        LOG_FUNCTIONS
        + SOURCE_FUNCTION
        + INSTALL_FUNCTIONS
        + "\ntrap finish_installation EXIT\ndetermine_source_directory",
        {**isolated_environment, "SCRIPT_DIR": str(target), "REPO_URL": "unused"},
    )
    assert result.returncode != 0
    assert "unowned installation path" in result.stderr
    assert (target / "personal").read_text() == "keep"


def test_local_source_is_relative_to_script_not_cwd(isolated_environment, tmp_path):
    repo = tmp_path / "local repo"
    repo.mkdir()
    git(repo, "init")
    (repo / "pyproject.toml").write_text('name = "dunamodmanager"\n')
    source = (
        (ROOT / "install.sh")
        .read_text()
        .replace('main "$@"', 'determine_source_directory\nprintf "SOURCE=%s\\n" "$SRC_DIR"')
    )
    script = repo / "install.sh"
    script.write_text(source)
    result = subprocess.run(
        ["bash", str(script), "--yes"],
        cwd=tmp_path,
        env=isolated_environment,
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert f"SOURCE={repo}" in result.stdout


def test_process_identity_detects_gui_without_python_arguments(isolated_environment):
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from setproctitle import setproctitle; setproctitle('com.github.dunarand.dunamodmanager'); print('ready', flush=True); input()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        source = section("uninstall.sh", "is_dmm_process() {", "check_running_processes() {")
        result = run_bash(
            source + '\nis_dmm_process "$1"',
            {**isolated_environment, "CLONED_REPO_DIR": ""},
            str(process.pid),
        )
        assert result.returncode == 0
        unrelated = run_bash(
            source + '\nis_dmm_process "$1"',
            {**isolated_environment, "CLONED_REPO_DIR": ""},
            str(os.getpid()),
        )
        assert unrelated.returncode == 1
    finally:
        process.communicate("\n", timeout=5)


def make_mod(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / ".dmm_staged").write_text("synthetic-mod.zip")
    (path / "payload").write_text("mod data")
    return path


def test_shared_staging_parent_preserves_unrelated_files(tmp_path):
    shared = tmp_path / "shared"
    mod = make_mod(shared / "test_game" / "mod")
    personal = shared / "personal.txt"
    personal.write_text("keep")
    assert not uninstall_data.delete_staging(shared, tmp_path / "data")
    assert personal.read_text() == "keep"
    assert not mod.exists()


def test_staging_path_is_data_and_supports_apostrophes(tmp_path):
    root = tmp_path / "user's staging"
    make_mod(root / "test_game" / "mod")
    assert uninstall_data.delete_staging(root, tmp_path / "data")
    assert not root.exists()
    sentinel = tmp_path / "injected"
    payload = f"/tmp/')); __import__('pathlib').Path('{sentinel}').touch(); #"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/uninstall_data.py"),
            "staging",
            str(tmp_path / "data"),
            payload,
        ],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0
    assert not sentinel.exists()


@pytest.mark.parametrize("kind", ["home", "data", "ancestor", "symlink"])
def test_unsafe_staging_roots_are_rejected(tmp_path, monkeypatch, kind):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    data = home / "data"
    data.mkdir()
    target = {"home": home, "data": data, "ancestor": tmp_path, "symlink": tmp_path / "link"}[kind]
    if kind == "symlink":
        real = tmp_path / "real"
        real.mkdir()
        target.symlink_to(real, target_is_directory=True)
    with pytest.raises(uninstall_data.UnsafeCleanupError):
        uninstall_data.safe_root(target, data)


@pytest.mark.parametrize("fault", [errno.EACCES, errno.ENOSPC])
def test_staging_cleanup_failure_preserves_data_and_reports_error(tmp_path, monkeypatch, fault):
    root = tmp_path / "staging"
    mod = make_mod(root / "test_game" / "mod")

    def fail_remove(path):
        raise OSError(fault, os.strerror(fault))

    monkeypatch.setattr(shutil, "rmtree", fail_remove)
    with pytest.raises(OSError) as failure:
        uninstall_data.delete_staging(root, tmp_path / "data")
    assert failure.value.errno == fault
    assert (mod / "payload").read_text() == "mod data"


@pytest.mark.parametrize("kind", ["database", "manifest", "corrupt_database", "corrupt_manifest"])
def test_deployment_preflight_refuses_active_or_unreadable_state(tmp_path, kind):
    data = tmp_path / "data"
    data.mkdir()
    mod = make_mod(tmp_path / "staging" / "test_game" / "mod")
    if kind == "database":
        with sqlite3.connect(data / "dmm.sqlite") as db:
            db.execute("CREATE TABLE local_files (status TEXT)")
            db.execute("INSERT INTO local_files VALUES ('Enabled')")
    elif kind == "corrupt_database":
        (data / "dmm.sqlite").write_text("not a database")
    else:
        (mod / ".dmm_manifest.json").write_text(
            "broken"
            if kind == "corrupt_manifest"
            else json.dumps({"deployed_files": [{"rel_path": "file", "strategy": "symlink"}]})
        )
    with pytest.raises((ValueError, sqlite3.Error)):
        uninstall_data.check_deployments(data, [mod.parent.parent])
    assert (mod / "payload").exists()


def test_discovery_reports_custom_downloads_and_plugin_staging(tmp_path):
    config = tmp_path / "config"
    (config / "plugins/test_game").mkdir(parents=True)
    (config / "settings.json").write_text(
        json.dumps(
            {
                "downloaded_mods_root": str(tmp_path / "custom downloads"),
                "staging_root": str(tmp_path / "global staging"),
            }
        )
    )
    (config / "plugins/test_game/game.yaml").write_text(
        f'staging_root: "{tmp_path / "plugin staging"}"\n'
    )
    roots = uninstall_data.discover_roots(config)
    assert ("downloads", tmp_path / "custom downloads") in roots
    assert ("staging", tmp_path / "global staging") in roots
    assert ("staging", tmp_path / "plugin staging") in roots


@pytest.mark.parametrize(
    ("scalar", "expected"),
    [
        ("~/mods with spaces # comment", "mods with spaces"),
        ("'~/user''s # staging' # comment", "user's # staging"),
        ('"~/mods \\u0023 staging"', "mods # staging"),
        ("null", None),
    ],
)
def test_discovery_reads_simple_plugin_scalar_without_pyyaml(tmp_path, scalar, expected):
    result = discover_without_pyyaml(
        tmp_path, f"# Plugin override\nname: Test Game\nstaging_root: {scalar}\n"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == (f"staging\0{tmp_path / expected}\0" if expected else "")


@pytest.mark.parametrize(
    "contents",
    [
        "staging_root: >\n  /tmp/test staging\n",
        "staging_root: /tmp/one\nstaging_root: /tmp/two\n",
        '"staging_root": /tmp/test staging\n',
        "defaults: &shared {staging_root: /tmp/test_staging}\n<<: *shared\n",
        "staging_root:\t/tmp/test_staging\n",
    ],
)
def test_discovery_fails_closed_for_complex_plugins_without_pyyaml(tmp_path, contents):
    result = discover_without_pyyaml(tmp_path, contents)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "python3-yaml" in result.stderr
    assert "--keep-data" in result.stderr


def discover_without_pyyaml(tmp_path, contents):
    config = tmp_path / "config"
    (config / "plugins").mkdir(parents=True)
    (config / "plugins/test_game.yaml").write_text(contents)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy, sys; sys.modules['yaml'] = None; "
            "sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name='__main__')",
            str(ROOT / "scripts/uninstall_data.py"),
            "discover",
            str(tmp_path / "data"),
            str(config),
        ],
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_custom_download_cleanup_only_removes_recorded_archives(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    downloads = tmp_path / "shared downloads"
    game = downloads / "test_game"
    game.mkdir(parents=True)
    archive = game / "mod.zip"
    archive.write_text("archive")
    personal = downloads / "personal.txt"
    personal.write_text("keep")
    with sqlite3.connect(data / "dmm.sqlite") as db:
        db.execute("CREATE TABLE downloaded_archives (game_id TEXT, file_name TEXT)")
        db.execute("INSERT INTO downloaded_archives VALUES (?, ?)", ("test_game", "mod.zip"))
    assert not uninstall_data.delete_downloads(downloads, data)
    assert not archive.exists()
    assert personal.read_text() == "keep"


def uninstall_without_host_process_scan(env, *options, shutdown_code=":"):
    # Exercise the complete script against isolated HOME/XDG data. Process
    # identity has separate live-child tests; never signal the user's GUI.
    source = (ROOT / "uninstall.sh").read_text()
    source = source.replace(
        "check_running_processes\n",
        f"check_running_processes() {{ {shutdown_code}; }}\ncheck_running_processes\n",
    )
    # Preserve the real script path so its packaged helper is found.
    source = source.replace(
        'SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)',
        f"SCRIPT_DIR={shlex.quote(str(ROOT))}",
    )
    return subprocess.run(
        ["bash", "-c", source, "uninstall.sh", *options],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize("options", [("--purge",), ("--purge-all",), ("--keep-data",), ("--yes",)])
def test_uninstall_cleans_database_locks_and_owned_backups_only_when_requested(
    isolated_environment, options
):
    env = isolated_environment
    data = Path(env["XDG_DATA_HOME"]) / "dunamodmanager"
    data.mkdir()
    for name in ("dmm.sqlite", "dunamodmanager.db"):
        with sqlite3.connect(data / name):
            pass
        (data / f"{name}.cleanup.lock").touch()
    for name, nested in (("app.backup.installer", False), ("app.backup.updater", True)):
        backup = data / name
        tree = backup / "app" if nested else backup
        tree.mkdir(parents=True)
        (tree / ".dmm_install_marker").write_text("dunamodmanager-install-v1\n")
        (tree / "old-install").write_text("previous version")
        if nested:
            (backup / ".dmm_update_recovery.json").write_text("{}")
    result = uninstall_without_host_process_scan(env, *options)
    assert result.returncode == 0, result.stderr
    if options[0].startswith("--purge"):
        assert not data.exists()
    else:
        assert len(list(data.glob("*.cleanup.lock"))) == 2
        assert len(list(data.glob("app.backup.*"))) == 2
        assert (data / "app.backup.updater/app/old-install").read_text() == "previous version"


def test_purge_reports_recovery_files_and_preserves_database(isolated_environment):
    data = Path(isolated_environment["XDG_DATA_HOME"]) / "dunamodmanager"
    roots = [data / name for name in ("originals", "version_user_files", "lifecycle_journals")]
    for root in roots:
        root.mkdir(parents=True)
        (root / "payload").write_text("recover me")
    with sqlite3.connect(data / "dmm.sqlite"):
        pass
    result = uninstall_without_host_process_scan(isolated_environment, "--purge")
    assert result.returncode == 2
    assert (data / "dmm.sqlite").exists()
    for root in roots:
        assert str(root) in result.stdout
        assert (root / "payload").read_text() == "recover me"


@pytest.mark.parametrize("kind", ["unmarked", "wrong", "linked-marker", "unknown-contents"])
def test_backup_cleanup_preserves_unconfirmed_contents(tmp_path, kind):
    data = tmp_path / "data"
    backup = data / "app.backup.previous"
    tree = backup / "app" if kind == "unknown-contents" else backup
    tree.mkdir(parents=True)
    personal = backup / "personal"
    personal.write_text("keep")
    marker = tree / ".dmm_install_marker"
    if kind == "wrong":
        marker.write_text("unrelated")
    elif kind == "linked-marker":
        external = tmp_path / "marker"
        external.write_text("dunamodmanager-install-v1\n")
        marker.symlink_to(external)
    elif kind == "unknown-contents":
        marker.write_text("dunamodmanager-install-v1\n")
    assert not uninstall_data.delete_backups(data)
    assert personal.read_text() == "keep"


@pytest.mark.parametrize("boundary", ["symlink", "mount", "EACCES"])
def test_backup_cleanup_rejects_unsafe_paths_and_reports_io_failure(
    tmp_path, monkeypatch, boundary
):
    data = tmp_path / "data"
    backup = data / "app.backup.previous"
    backup.mkdir(parents=True)
    (backup / ".dmm_install_marker").write_text("dunamodmanager-install-v1\n")
    if boundary == "symlink":
        external = tmp_path / "external"
        backup.rename(external)
        backup.symlink_to(external, target_is_directory=True)
        with pytest.raises(uninstall_data.UnsafeCleanupError):
            uninstall_data.delete_backups(data)
        assert (external / ".dmm_install_marker").exists()
    elif boundary == "mount":
        monkeypatch.setattr(uninstall_data, "mount_points", lambda: {backup / "mounted"})
        with pytest.raises(uninstall_data.UnsafeCleanupError):
            uninstall_data.delete_backups(data)
    else:

        def denied(path):
            raise PermissionError(errno.EACCES, "permission denied", str(path))

        monkeypatch.setattr(uninstall_data.shutil, "rmtree", denied)
        monkeypatch.setattr(sys, "argv", ["uninstall_data", "backups", str(data), str(data)])
        assert uninstall_data.main() == 1
    assert backup.exists()


@pytest.mark.parametrize("failure", ["metadata", "backup", "query", "restore", "EACCES", "ENOSPC"])
def test_uninstall_preserves_application_and_can_retry_after_desktop_cleanup_failure(
    isolated_environment, installer_tools, tmp_path, failure
):
    env = {**isolated_environment, "TEST_UNINSTALL_FAILURE": failure}
    extracted = extract_release(tmp_path, "original")
    installed = install_from_file(extracted / "install.sh", env)
    assert installed.returncode == 0, installed.stderr
    data = Path(env["XDG_DATA_HOME"]) / "dunamodmanager"
    app = Path(env["DEFAULT_INSTALL_DIR"])
    desktop = Path(env["DESKTOP_DIR"]) / "com.github.dunarand.dunamodmanager.desktop"
    launcher = Path(env["HOME"]) / ".local/bin/dmm"
    backup = data / ".prev_nxm_handler"
    backup.write_text("previous.desktop")
    state = tmp_path / "protocol-state"
    state.write_text("com.github.dunarand.dunamodmanager.desktop")
    env["TEST_PROTOCOL_STATE"] = str(state)
    mimeapps = Path(env["XDG_CONFIG_HOME"]) / "mimeapps.list"
    original_mimeapps = (
        "[Default Applications]\n"
        "x-scheme-handler/nxm=com.github.dunarand.dunamodmanager.desktop;\n"
        "x-scheme-handler/ror2mm=other.desktop;\n"
    )
    mimeapps.write_text(original_mimeapps)
    original_desktop = desktop.read_bytes()
    original_launcher = launcher.read_bytes()
    head = shutil.which("head")
    sed = shutil.which("sed")
    assert head and sed
    stubs = {
        "head": (
            'case "${TEST_UNINSTALL_FAILURE:-}:${@: -1}" in\n'
            '    metadata:*/.install_location|backup:*/.prev_nxm_handler) echo "Permission denied" >&2; exit 1 ;;\n'
            "esac\n"
            f'exec {shlex.quote(head)} "$@"\n'
        ),
        "sed": (
            'if [[ "${1:-}" != --version && "${TEST_UNINSTALL_FAILURE:-}" =~ ^(EACCES|ENOSPC)$ ]]; then\n'
            '    echo "$TEST_UNINSTALL_FAILURE" >&2; exit 1\n'
            "fi\n"
            f'exec {shlex.quote(sed)} "$@"\n'
        ),
        "xdg-mime": (
            'if [[ "$1" == query ]]; then\n'
            '    [[ "${TEST_UNINSTALL_FAILURE:-}" != query ]] || exit 1\n'
            '    cat "$TEST_PROTOCOL_STATE"\n'
            "else\n"
            '    [[ "${TEST_UNINSTALL_FAILURE:-}" != restore ]] || exit 1\n'
            '    printf "%s" "$2" > "$TEST_PROTOCOL_STATE"\n'
            "fi\n"
        ),
    }
    for name, contents in stubs.items():
        stub = installer_tools / name
        stub.write_text("#!/bin/bash\n" + contents)
        stub.chmod(0o755)

    result = uninstall_without_host_process_scan(env, "--keep-data")
    assert result.returncode == 1, result.stdout + result.stderr
    assert app.is_dir()
    assert desktop.read_bytes() == original_desktop
    assert launcher.read_bytes() == original_launcher
    assert mimeapps.read_text() == original_mimeapps
    assert (data / ".install_location").is_file()
    if failure in {"metadata", "backup", "query", "restore"}:
        assert backup.read_text() == "previous.desktop"
        assert state.read_text() == "com.github.dunarand.dunamodmanager.desktop"
    else:
        assert failure in result.stderr
        assert state.read_text() == "previous.desktop"

    result = uninstall_without_host_process_scan(
        {**env, "TEST_UNINSTALL_FAILURE": ""}, "--keep-data"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not app.exists()
    assert not desktop.exists()
    assert not launcher.exists()
    assert not backup.exists()
    assert state.read_text() == "previous.desktop"
    assert "com.github.dunarand.dunamodmanager.desktop" not in mimeapps.read_text()
    assert "x-scheme-handler/ror2mm=other.desktop;" in mimeapps.read_text()


def test_managed_release_reruns_and_purges_under_linked_home_ancestor(
    archive_environment, tmp_path
):
    home = tmp_path / "var/home/test_user"
    home.mkdir(parents=True)
    alias = tmp_path / "home-alias"
    alias.symlink_to(home.parent, target_is_directory=True)
    logical_home = alias / home.name
    env = {**archive_environment, "HOME": str(logical_home)}
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        env.pop(name)
    data = logical_home / ".local/share/dunamodmanager"
    target = data / "app"
    release = extract_release(tmp_path, "original")
    result = install_from_file(release / "install.sh", env)
    assert result.returncode == 0, result.stdout + result.stderr

    result = install_from_file(target / "install.sh", env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Reinstalling managed release" in result.stdout
    assert (target / ".dmm_install_marker").read_text() == "dunamodmanager-install-v1\n"
    location = data / ".install_location"
    assert location.read_text() == f"{target.resolve()}\n"
    location.write_text(f"{target}\n")
    make_mod(data / "staging/test_game/test_mod")
    downloads = data / "downloads"
    downloads.mkdir()
    (downloads / "mod.zip").write_text("archive")
    config = logical_home / ".config/dunamodmanager"
    config.mkdir(parents=True)
    custom_staging = logical_home / "custom staging"
    make_mod(custom_staging / "test_game/test_mod")
    (config / "settings.json").write_text(json.dumps({"staging_root": str(custom_staging)}))

    result = uninstall_without_host_process_scan(
        {**env, "PATH": f"{env['PATH']}:{os.environ['PATH']}"}, "--purge"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not target.exists()
    assert not data.exists()
    assert not config.exists()
    assert not custom_staging.exists()
    assert not (logical_home / ".local/bin/dmm").exists()


@pytest.mark.parametrize("kind", ["staging", "downloads"])
@pytest.mark.parametrize("linked_component", ["root", "parent"])
def test_cleanup_refuses_links_below_a_linked_home_ancestor(
    tmp_path, monkeypatch, kind, linked_component
):
    home = tmp_path / "var/home/test_user"
    home.mkdir(parents=True)
    alias = tmp_path / "home"
    alias.symlink_to(home.parent, target_is_directory=True)
    logical_home = alias / home.name
    monkeypatch.setenv("HOME", str(logical_home))
    destination = tmp_path / "other"
    destination.mkdir()
    data = logical_home / "data"
    data.mkdir()
    if linked_component == "root":
        root = data / kind
        root.symlink_to(destination, target_is_directory=True)
    else:
        (logical_home / "linked").symlink_to(destination, target_is_directory=True)
        root = logical_home / "linked" / kind
        (destination / kind).mkdir()
    with pytest.raises(uninstall_data.UnsafeCleanupError, match="through a symlink"):
        cleanup = (
            uninstall_data.delete_staging if kind == "staging" else uninstall_data.delete_downloads
        )
        cleanup(root, data)


def test_install_and_uninstall_preserve_linked_managed_application_path(
    archive_environment, tmp_path
):
    env = archive_environment
    target = Path(env["DEFAULT_INSTALL_DIR"])
    target.parent.mkdir(parents=True)
    referent = tmp_path / "other-app"
    referent.mkdir()
    marker = referent / ".dmm_install_marker"
    marker.write_text("dunamodmanager-install-v1\n")
    target.symlink_to(referent, target_is_directory=True)
    (target.parent / ".install_location").write_text(f"{target}\n")
    release = extract_release(tmp_path, "update")

    result = install_from_file(release / "install.sh", env)
    assert result.returncode != 0
    assert "Refusing to install through a symlink" in result.stderr

    result = uninstall_without_host_process_scan(
        {**env, "PATH": f"{env['PATH']}:{os.environ['PATH']}"}, "--keep-data"
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "Preserving unconfirmed installation directory" in result.stdout
    assert target.is_symlink()
    assert marker.is_file()


def test_purge_refuses_enabled_mods_before_removing_integrations(isolated_environment):
    env = isolated_environment
    data = Path(env["DEFAULT_INSTALL_DIR"]).parent
    data.mkdir(parents=True)
    desktop = Path(env["DESKTOP_DIR"]) / "com.github.dunarand.dunamodmanager.desktop"
    desktop.parent.mkdir(parents=True)
    desktop.write_text("keep launcher")
    with sqlite3.connect(data / "dmm.sqlite") as db:
        db.execute("CREATE TABLE local_files (status TEXT)")
        db.execute("INSERT INTO local_files VALUES ('Enabled')")
    result = uninstall_without_host_process_scan(env, "--purge")
    assert result.returncode != 0
    assert "Disable" in result.stderr
    assert desktop.read_text() == "keep launcher"
    assert (data / "dmm.sqlite").exists()


def test_purge_preserves_pending_game_removal_recovery(isolated_environment):
    env = isolated_environment
    data = Path(env["DEFAULT_INSTALL_DIR"]).parent
    data.mkdir(parents=True)
    desktop = Path(env["DESKTOP_DIR"]) / "com.github.dunarand.dunamodmanager.desktop"
    desktop.parent.mkdir(parents=True)
    desktop.write_text("keep launcher")
    database = data / "dmm.sqlite"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE game_removal_journal (position INTEGER, payload TEXT)")
        db.execute("INSERT INTO game_removal_journal VALUES (0, '{}')")
    result = uninstall_without_host_process_scan(env, "--purge")
    assert result.returncode != 0
    assert "Game removal recovery is pending" in result.stderr
    assert desktop.read_text() == "keep launcher"
    assert database.is_file()
    downloads = data / "downloads"
    downloads.mkdir()
    (downloads / "recovery.zip").write_bytes(b"retained archive")
    with pytest.raises(uninstall_data.UnsafeCleanupError, match="Game removal recovery is pending"):
        uninstall_data.delete_downloads(downloads, data)
    assert (downloads / "recovery.zip").read_bytes() == b"retained archive"


def test_purge_reports_shared_contents_and_keeps_recovery_metadata(isolated_environment, tmp_path):
    env = isolated_environment
    data = Path(env["DEFAULT_INSTALL_DIR"]).parent
    data.mkdir(parents=True)
    config = Path(env["XDG_CONFIG_HOME"]) / "dunamodmanager"
    config.mkdir()
    root = tmp_path / "shared"
    mod = make_mod(root / "test_game" / "mod")
    (root / "personal.txt").write_text("keep")
    settings = config / "settings.json"
    settings.write_text(json.dumps({"staging_root": str(root)}))
    with sqlite3.connect(data / "dmm.sqlite") as db:
        db.execute("CREATE TABLE local_files (status TEXT)")
    result = uninstall_without_host_process_scan(env, "--purge")
    assert result.returncode == 2, result.stderr
    assert "preserved" in result.stdout
    assert not mod.exists()
    assert (root / "personal.txt").read_text() == "keep"
    assert settings.exists()
    assert (data / "dmm.sqlite").exists()


def test_purge_removes_custom_recorded_downloads_before_database(isolated_environment, tmp_path):
    env = isolated_environment
    data = Path(env["DEFAULT_INSTALL_DIR"]).parent
    data.mkdir(parents=True)
    config = Path(env["XDG_CONFIG_HOME"]) / "dunamodmanager"
    config.mkdir()
    downloads = tmp_path / "custom downloads"
    (downloads / "test_game").mkdir(parents=True)
    (downloads / "test_game/mod.zip").write_text("archive")
    (config / "settings.json").write_text(json.dumps({"downloaded_mods_root": str(downloads)}))
    with sqlite3.connect(data / "dmm.sqlite") as db:
        db.execute("CREATE TABLE downloaded_archives (game_id TEXT, file_name TEXT)")
        db.execute("INSERT INTO downloaded_archives VALUES ('test_game', 'mod.zip')")
    result = uninstall_without_host_process_scan(env, "--purge")
    assert result.returncode == 0, result.stderr
    assert not downloads.exists()
    assert not (data / "dmm.sqlite").exists()
    assert not config.exists()


def test_keep_data_allows_uninstall_with_corrupted_settings(isolated_environment):
    config = Path(isolated_environment["XDG_CONFIG_HOME"]) / "dunamodmanager"
    config.mkdir()
    settings = config / "settings.json"
    settings.write_text("broken json")
    result = uninstall_without_host_process_scan(isolated_environment, "--keep-data")
    assert result.returncode == 0, result.stderr
    assert settings.read_text() == "broken json"


@pytest.mark.parametrize("name", ["../escape.zip", "/absolute.zip"])
def test_custom_download_records_cannot_escape_root(tmp_path, name):
    data = tmp_path / "data"
    data.mkdir()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    with sqlite3.connect(data / "dmm.sqlite") as db:
        db.execute("CREATE TABLE downloaded_archives (game_id TEXT, file_name TEXT)")
        db.execute("INSERT INTO downloaded_archives VALUES (?, ?)", ("test_game", name))
    with pytest.raises(uninstall_data.UnsafeCleanupError):
        uninstall_data.delete_downloads(downloads, data)
    assert downloads.exists()


def test_local_virtual_environment_is_restored_after_setup_failure(isolated_environment, tmp_path):
    repo = tmp_path / "local"
    repo.mkdir()
    git(repo, "init")
    (repo / "pyproject.toml").write_text('name = "dunamodmanager"\n')
    (repo / ".venv").mkdir()
    original = repo / ".venv/value"
    original.write_text("original environment")
    source = (
        (ROOT / "install.sh")
        .read_text()
        .replace(
            'main "$@"',
            "check_system_dependencies() { :; }\n"
            'setup_python_environment() { printf changed > "$SRC_DIR/.venv/value"; exit 19; }\n'
            'main "$@"',
        )
    )
    script = repo / "install.sh"
    script.write_text(source)
    result = subprocess.run(
        ["bash", str(script), "--yes"],
        env=isolated_environment,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 19
    assert original.read_text() == "original environment"
    assert not list(repo.glob(".venv-backup.*"))


def test_uninstall_preserves_alias_to_unrelated_dmm_command(isolated_environment):
    bin_dir = Path(isolated_environment["HOME"]) / ".local/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "dmm").write_text("personal dunamodmanager helper")
    (bin_dir / "dunamodmanager").symlink_to("dmm")
    result = uninstall_without_host_process_scan(isolated_environment, "--keep-data")
    assert result.returncode == 0, result.stderr
    assert (bin_dir / "dunamodmanager").read_text() == "personal dunamodmanager helper"


def test_orphan_deployment_manifest_blocks_cleanup_without_extraction_marker(tmp_path):
    root = tmp_path / "staging"
    mod = root / "test_game/mod"
    mod.mkdir(parents=True)
    (mod / ".dmm_manifest.json").write_text(
        json.dumps({"deployed_files": [{"strategy": "hardlink", "rel_path": "file"}]})
    )
    with pytest.raises(uninstall_data.UnsafeCleanupError):
        uninstall_data.check_deployments(tmp_path / "data", [root])


def test_corrupt_plugin_configuration_fails_before_any_cleanup(isolated_environment):
    env = isolated_environment
    config = Path(env["XDG_CONFIG_HOME"]) / "dunamodmanager"
    (config / "plugins").mkdir(parents=True)
    (config / "plugins/test_game.yaml").write_text("staging_root: [broken")
    result = uninstall_without_host_process_scan(env, "--purge")
    assert result.returncode != 0
    assert "No files were removed" in result.stderr
    assert "Traceback" not in result.stderr
    assert (config / "plugins/test_game.yaml").exists()


def test_failed_rollback_retains_original_tree_for_manual_recovery(isolated_environment, upstream):
    target = managed_install(isolated_environment, upstream)
    (upstream / "new.txt").write_text("new version")
    git(upstream, "add", ".")
    git(upstream, "commit", "-m", "New fixture version")
    result = run_bash(
        LOG_FUNCTIONS
        + SOURCE_FUNCTION
        + INSTALL_FUNCTIONS
        + '\nrm() { if [ "${@: -1}" = "$DEFAULT_INSTALL_DIR" ]; then return 1; fi; command rm "$@"; }\n'
        + "trap finish_installation EXIT\ndetermine_source_directory\nexit 23",
        {**isolated_environment, "REPO_URL": str(upstream)},
    )
    assert result.returncode != 0
    backups = list(target.parent.glob("app.backup.*"))
    assert len(backups) == 1
    assert (backups[0] / ".venv/keep").read_text() == "original environment"
    assert not list(target.glob("app.backup.*"))
    assert "manual recovery" in result.stderr


@pytest.mark.parametrize("marker", ["missing", "wrong", "symlink"])
def test_stale_install_location_cannot_authorize_deleting_unowned_tree(
    isolated_environment, tmp_path, marker
):
    env = isolated_environment
    target = Path(env["DEFAULT_INSTALL_DIR"])
    target.mkdir(parents=True)
    personal = target / "personal.txt"
    personal.write_text("keep")
    (target.parent / ".install_location").write_text(str(target) + "\n")
    if marker == "wrong":
        (target / ".dmm_install_marker").write_text("unrelated install")
    elif marker == "symlink":
        other = tmp_path / "other-marker"
        other.write_text("dunamodmanager-install-v1\n")
        (target / ".dmm_install_marker").symlink_to(other)
    result = uninstall_without_host_process_scan(env, "--keep-data")
    assert result.returncode == 2, result.stderr
    assert personal.read_text() == "keep"
    assert str(target) in result.stdout


def test_successful_update_keeps_ignored_files_and_git_stash(isolated_environment, upstream):
    target = managed_install(isolated_environment, upstream)
    git(target, "config", "user.name", "Test Author")
    git(target, "config", "user.email", "test@example.invalid")
    ignored = target / ".venv/personal-notes"
    ignored.write_text("keep ignored file")
    (target / "pyproject.toml").write_text("stashed work")
    git(target, "stash", "push", "-m", "Local work")
    result = run_bash(
        LOG_FUNCTIONS
        + SOURCE_FUNCTION
        + INSTALL_FUNCTIONS
        + '\ninfo() { echo "$1"; }\ntrap finish_installation EXIT\ndetermine_source_directory\nINSTALL_COMMITTED=true',
        {**isolated_environment, "REPO_URL": str(upstream)},
    )
    assert result.returncode == 0, result.stderr
    backups = list(target.parent.glob("app.backup.*"))
    assert len(backups) == 1
    assert (backups[0] / ".venv/personal-notes").read_text() == "keep ignored file"
    stash = subprocess.run(
        ["git", "-C", str(backups[0]), "stash", "show", "-p"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "stashed work" in stash.stdout
    assert str(backups[0]) in result.stdout


@pytest.mark.parametrize("operation", ["install", "uninstall"])
def test_concurrent_operation_is_rejected_before_mutating_files(
    isolated_environment, tmp_path, operation
):
    import fcntl

    env = isolated_environment
    lock = Path(env["XDG_DATA_HOME"]) / ".dunamodmanager-install.lock"
    with lock.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if operation == "uninstall":
            config = Path(env["XDG_CONFIG_HOME"]) / "dunamodmanager"
            config.mkdir()
            (config / "settings.json").write_text("{}")
            result = uninstall_without_host_process_scan(env, "--purge")
            assert (config / "settings.json").exists()
        else:
            repo = tmp_path / "local repo"
            repo.mkdir()
            (repo / "pyproject.toml").write_text('name = "dunamodmanager"\n')
            script = repo / "install.sh"
            script.write_text(
                (ROOT / "install.sh")
                .read_text()
                .replace('main "$@"', 'check_system_dependencies() { :; }\nmain "$@"')
            )
            result = subprocess.run(
                ["bash", str(script), "--yes"], env=env, capture_output=True, text=True, timeout=10
            )
            assert not (repo / ".venv").exists()
    assert result.returncode != 0
    assert "Another DMM installer or uninstaller" in result.stderr


@pytest.mark.parametrize("invocation", ["command", "script", "module"])
def test_process_identity_ignores_module_names_in_script_arguments(
    isolated_environment, tmp_path, invocation
):
    code = "print('ready', flush=True); input()"
    script = tmp_path / "unrelated.py"
    script.write_text(code)
    package = tmp_path / "dunamodmanager"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "cli.py").write_text(code)
    if invocation == "command":
        args = ["-c", code, "-m", "dunamodmanager.cli"]
    elif invocation == "script":
        args = [str(script), "-m", "dunamodmanager.cli"]
    else:
        args = ["-X", "utf8", "-m", "dunamodmanager.cli"]
    process = subprocess.Popen(
        [sys.executable, *args],
        cwd=tmp_path,
        env={**isolated_environment, "PYTHONPATH": str(tmp_path)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        source = section("uninstall.sh", "is_dmm_process() {", "check_running_processes() {")
        result = run_bash(
            source + '\nis_dmm_process "$1"',
            {**isolated_environment, "CLONED_REPO_DIR": ""},
            str(process.pid),
        )
        assert result.returncode == (0 if invocation == "module" else 1)
        assert process.poll() is None
    finally:
        process.communicate("\n", timeout=5)


@pytest.mark.parametrize("kind", ["staging", "downloads"])
def test_recursive_cleanup_refuses_nested_mounts_before_deleting_anything(
    tmp_path, monkeypatch, kind
):
    data = tmp_path / "data"
    root = data / kind
    mod = make_mod(root / "test_game/mod")
    mounted = mod / "external"
    mounted.mkdir()
    (mounted / "personal.txt").write_text("keep")
    monkeypatch.setattr(uninstall_data, "mount_points", lambda: {mounted})
    with pytest.raises(uninstall_data.UnsafeCleanupError, match="mounted contents"):
        if kind == "staging":
            uninstall_data.delete_staging(root, data)
        else:
            uninstall_data.delete_downloads(root, data)
    assert (mod / "payload").exists()
    assert (mounted / "personal.txt").read_text() == "keep"


def test_purge_refuses_overlapping_download_and_staging_roots_before_deletion(isolated_environment):
    env = isolated_environment
    data = Path(env["DEFAULT_INSTALL_DIR"]).parent
    downloads = data / "downloads"
    mod = make_mod(downloads / "custom staging/test_game/mod")
    config = Path(env["XDG_CONFIG_HOME"]) / "dunamodmanager"
    config.mkdir()
    (config / "settings.json").write_text(
        json.dumps({"staging_root": str(downloads / "custom staging")})
    )
    result = uninstall_without_host_process_scan(env, "--purge")
    assert result.returncode != 0
    assert "overlap" in result.stderr
    assert (mod / "payload").exists()
    assert (config / "settings.json").exists()


@pytest.mark.parametrize("kind", ["staging", "downloads"])
def test_cleanup_keeps_unrecognized_empty_directories(tmp_path, kind):
    data = tmp_path / "data"
    root = tmp_path / "shared"
    (root / "personal empty directory").mkdir(parents=True)
    if kind == "staging":
        make_mod(root / "test_game/mod")
        complete = uninstall_data.delete_staging(root, data)
    else:
        data.mkdir()
        with sqlite3.connect(data / "dmm.sqlite") as db:
            db.execute("CREATE TABLE downloaded_archives (game_id TEXT, file_name TEXT)")
        complete = uninstall_data.delete_downloads(root, data)
    assert not complete
    assert (root / "personal empty directory").is_dir()


def test_uninstaller_discovers_settings_saved_during_process_shutdown(
    isolated_environment, tmp_path
):
    env = isolated_environment
    config = Path(env["XDG_CONFIG_HOME"]) / "dunamodmanager"
    config.mkdir()
    old_root = tmp_path / "old staging"
    old_mod = make_mod(old_root / "test_game/old")
    new_root = tmp_path / "new staging"
    new_mod = make_mod(new_root / "test_game/new")
    (new_mod / ".dmm_manifest.json").write_text(
        json.dumps({"deployed_files": [{"rel_path": "file", "strategy": "symlink"}]})
    )
    settings = config / "settings.json"
    settings.write_text(json.dumps({"staging_root": str(old_root)}))
    final_settings = json.dumps({"staging_root": str(new_root)})
    result = uninstall_without_host_process_scan(
        env,
        "--purge",
        shutdown_code=f'printf %s {shlex.quote(final_settings)} > "$CONFIG_DIR/settings.json"',
    )
    assert result.returncode != 0
    assert "Deployed files remain" in result.stderr
    assert json.loads(settings.read_text())["staging_root"] == str(new_root)
    assert (new_mod / "payload").exists()
    assert (old_mod / "payload").exists()


def test_uninstall_requires_exact_launcher_ownership_signature(isolated_environment):
    bin_dir = Path(isolated_environment["HOME"]) / ".local/bin"
    bin_dir.mkdir(parents=True)
    launcher = bin_dir / "dmm"
    original = '#!/bin/bash\n# DMM_MANAGED_LAUNCHERISH\nprintf "personal command"\n'
    launcher.write_text(original)
    result = uninstall_without_host_process_scan(isolated_environment, "--keep-data")
    assert result.returncode == 0, result.stderr
    assert launcher.read_text() == original


@pytest.mark.parametrize("linked", [False, True])
def test_uninstall_keeps_personal_appimage_desktop_and_handlers(isolated_environment, linked):
    env = isolated_environment
    desktop = Path(env["DESKTOP_DIR"]) / "com.github.dunarand.dunamodmanager.desktop"
    desktop.parent.mkdir()
    image = Path(env["HOME"]) / "Portable copy.AppImage"
    image.write_bytes(b"portable")
    icon = Path(env["ICONS_DIR"]) / "com.github.dunarand.dunamodmanager.svg"
    icon.parent.mkdir(parents=True)
    icon.write_text("personal")
    service = (
        Path(env["XDG_DATA_HOME"]) / "dbus-1/services/com.github.dunarand.dunamodmanager.service"
    )
    service.parent.mkdir(parents=True)
    service.write_text(f'Exec="{image}" --gapplication-service\n')
    entry = f'[Desktop Entry]\nExec="{image}" %u\n'
    if linked:
        managed = image.with_suffix(".desktop")
        managed.write_text(entry)
        desktop.symlink_to(managed)
    else:
        desktop.write_text(entry)
    mimeapps = Path(env["XDG_CONFIG_HOME"]) / "mimeapps.list"
    associations = "[Default Applications]\n" + "".join(
        f"x-scheme-handler/{scheme}={desktop.name};\n" for scheme in ("nxm", "ror2mm")
    )
    mimeapps.write_text(associations)
    app = Path(env["DEFAULT_INSTALL_DIR"])
    app.mkdir(parents=True)
    (app / ".dmm_install_marker").write_text("dunamodmanager-install-v1")
    previous = app.parent / ".prev_nxm_handler"
    previous.write_text("previous.desktop")
    result = uninstall_without_host_process_scan(env, "--keep-data")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not app.exists()
    assert desktop.read_text() == entry
    assert desktop.is_symlink() == linked
    assert image.read_bytes() == b"portable"
    assert icon.read_text() == "personal"
    assert service.read_text() == f'Exec="{image}" --gapplication-service\n'
    assert mimeapps.read_text() == associations
    assert previous.read_text() == "previous.desktop"
