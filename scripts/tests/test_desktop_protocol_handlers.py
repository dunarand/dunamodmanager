"""Exercise installer protocol registration with isolated XDG data and commands."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
APP = "com.github.dunarand.dunamodmanager.desktop"


@pytest.fixture
def desktop_environment(tmp_path):
    for name in ("bin", "data/applications", "config", "state"):
        (tmp_path / name).mkdir(parents=True)
    command = tmp_path / "bin/xdg-mime"
    command.write_text(
        "#!/bin/bash\n"
        'scheme="${@: -1}"\nscheme="${scheme##*/}"\n'
        'if [ "$1" = query ]; then cat "$PROTOCOL_STATE/$scheme" 2>/dev/null; '
        'elif [ "${FAIL_RESTORE:-}" = 1 ]; then exit 1; else printf "%s" "$2" > "$PROTOCOL_STATE/$scheme"; fi\n'
    )
    command.chmod(0o755)
    for name in ("update-desktop-database", "gtk-update-icon-cache"):
        stub = tmp_path / "bin" / name
        stub.write_text("#!/bin/bash\nexit 0\n")
        stub.chmod(0o755)
    for name in ("busctl", "gdbus", "dbus-send"):
        stub = tmp_path / "bin" / name
        env_name = f"{name.upper().replace('-', '_')}_EXIT"
        stub.write_text(
            '#!/bin/bash\nprintf "%s %s\\n" "$(basename "$0")" "$*" >> "${DBUS_TOOL_LOG:-/dev/null}"\n'
            f'exit "${{{env_name}:-${{DBUS_TOOL_EXIT:-0}}}}"\n'
        )
        stub.chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "PROTOCOL_STATE": str(tmp_path / "state"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "DATA_DIR": str(tmp_path / "data/dunamodmanager"),
        "DESKTOP_DIR": str(tmp_path / "data/applications"),
        "ICONS_DIR": str(tmp_path / "data/icons/hicolor/scalable/apps"),
        "BIN_DIR": str(tmp_path / "bin"),
        "SRC_DIR": str(ROOT),
        "DEFAULT_INSTALL_DIR": str(tmp_path / "unused"),
        "VENV_PYTHON": sys.executable,
        "NON_INTERACTIVE": "true",
    }


def run_section(script, start, end, env, suffix=""):
    source = (ROOT / script).read_text()
    section = source[source.index(start) : source.index(end, source.index(start))]
    subprocess.run(
        [
            "bash",
            "-eu",
            "-c",
            "info() { :; }; success() { :; }; warn() { :; }; error() { return 1; };\n"
            + section
            + suffix,
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )


def install(env):
    run_section(
        "install.sh",
        "install_desktop_integration() {",
        "# Execution Flow",
        env,
        "\ninstall_desktop_integration\n",
    )


def uninstall_protocols(env):
    run_section(
        "uninstall.sh",
        "# A personal AppImage can share the desktop ID",
        'icon="com.github.dunarand.dunamodmanager.svg"',
        env,
    )


def test_install_preserves_both_previous_defaults_across_reinstalls(desktop_environment):
    env = desktop_environment
    state = Path(env["PROTOCOL_STATE"])
    for scheme in ("nxm", "ror2mm"):
        (state / scheme).write_text(f"previous-{scheme}.desktop")
    install(env)
    install(env)
    for scheme in ("nxm", "ror2mm"):
        assert (state / scheme).read_text() == APP
        assert (
            Path(env["DATA_DIR"]) / f".prev_{scheme}_handler"
        ).read_text() == f"previous-{scheme}.desktop"
    uninstall_protocols(env)
    for scheme in ("nxm", "ror2mm"):
        assert (state / scheme).read_text() == f"previous-{scheme}.desktop"
        assert not (Path(env["DATA_DIR"]) / f".prev_{scheme}_handler").exists()


@pytest.mark.parametrize("legacy_backup", [False, True])
def test_uninstall_cleans_both_associations_even_with_legacy_backup(
    desktop_environment, legacy_backup
):
    env = desktop_environment
    data = Path(env["DATA_DIR"])
    data.mkdir()
    if legacy_backup:
        (data / ".prev_nxm_handler").write_text("previous-nxm.desktop")
    for scheme in ("nxm", "ror2mm"):
        (Path(env["PROTOCOL_STATE"]) / scheme).write_text(APP)
    mimeapps = Path(env["XDG_CONFIG_HOME"]) / "mimeapps.list"
    mimeapps.write_text(
        "[Default Applications]\n"
        + "".join(
            f"x-scheme-handler/{scheme}={APP};other.desktop;\n" for scheme in ("nxm", "ror2mm")
        )
    )
    uninstall_protocols(env)
    assert APP not in mimeapps.read_text()
    assert "x-scheme-handler/nxm=other.desktop;" in mimeapps.read_text()
    assert "x-scheme-handler/ror2mm=other.desktop;" in mimeapps.read_text()


@pytest.mark.parametrize("location", ["XDG_CONFIG_HOME", "DESKTOP_DIR"])
def test_uninstall_drops_empty_scheme_entries_and_keeps_colisted_handlers(
    desktop_environment, location
):
    mimeapps = Path(desktop_environment[location]) / "mimeapps.list"
    similar = f"other-{APP}"
    mimeapps.write_text(
        "[Default Applications]\n"
        f"x-scheme-handler/nxm={APP};\n"
        f"x-scheme-handler/ror2mm={APP};\n"
        "[Added Associations]\n"
        f"x-scheme-handler/nxm={similar};{APP};fallback.desktop;\n"
        f"x-scheme-handler/ror2mm=other.desktop;{APP};\n"
    )
    uninstall_protocols(desktop_environment)
    assert mimeapps.read_text().splitlines() == [
        "[Default Applications]",
        "[Added Associations]",
        f"x-scheme-handler/nxm={similar};fallback.desktop;",
        "x-scheme-handler/ror2mm=other.desktop;",
    ]


def test_uninstall_preserves_user_changed_default(desktop_environment):
    env = desktop_environment
    data = Path(env["DATA_DIR"])
    data.mkdir()
    (data / ".prev_ror2mm_handler").write_text("old.desktop")
    current = Path(env["PROTOCOL_STATE"]) / "ror2mm"
    current.write_text("user-choice.desktop")
    uninstall_protocols(env)
    assert current.read_text() == "user-choice.desktop"


def test_failed_restore_preserves_backup_for_recovery(desktop_environment):
    env = desktop_environment
    data = Path(env["DATA_DIR"])
    data.mkdir()
    backup = data / ".prev_ror2mm_handler"
    backup.write_text("previous.desktop")
    (Path(env["PROTOCOL_STATE"]) / "ror2mm").write_text(APP)
    with pytest.raises(subprocess.CalledProcessError):
        uninstall_protocols({**env, "FAIL_RESTORE": "1"})
    assert backup.read_text() == "previous.desktop"
    assert (Path(env["PROTOCOL_STATE"]) / "ror2mm").read_text() == APP
    uninstall_protocols(env)
    assert not backup.exists()
    assert (Path(env["PROTOCOL_STATE"]) / "ror2mm").read_text() == "previous.desktop"


@pytest.mark.parametrize("error_number", [13, 28])
def test_desktop_write_failure_restores_previous_files_and_handlers(
    desktop_environment, tmp_path, error_number
):
    env = desktop_environment
    desktop = Path(env["DESKTOP_DIR"]) / APP
    desktop.write_text("Exec=python -m dunamodmanager.cli %u\n")
    data = Path(env["DATA_DIR"])
    data.mkdir()
    (data / ".install_location").write_text("previous installation")
    state = Path(env["PROTOCOL_STATE"])
    for scheme in ("nxm", "ror2mm"):
        (state / scheme).write_text(f"previous-{scheme}.desktop")
    injection = tmp_path / "fault"
    injection.mkdir()
    (injection / "sitecustomize.py").write_text(
        "import os\n"
        "original = os.replace\n"
        "def replace(source, target, *args, **kwargs):\n"
        "    if str(target).endswith('.desktop'):\n"
        f"        raise OSError({error_number}, 'injected filesystem failure')\n"
        "    return original(source, target, *args, **kwargs)\n"
        "os.replace = replace\n"
    )
    source = (ROOT / "install.sh").read_text()
    section = source[source.index('INSTALL_BACKUP=""') : source.index("# Execution Flow")]
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'info() { :; }; success() { :; }; warn() { :; }; error() { echo "$1" >&2; };\n'
            + section
            + "\ntrap finish_installation EXIT\nsnapshot_desktop_integration\ninstall_desktop_integration",
        ],
        env={**env, "PYTHONPATH": str(injection)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert desktop.read_text() == "Exec=python -m dunamodmanager.cli %u\n"
    assert (data / ".install_location").read_text() == "previous installation"
    for scheme in ("nxm", "ror2mm"):
        assert (state / scheme).read_text() == f"previous-{scheme}.desktop"
        assert not (data / f".prev_{scheme}_handler").exists()
    assert not list(desktop.parent.glob("tmp*"))


def test_late_launcher_failure_rolls_back_registered_protocols(desktop_environment):
    env = desktop_environment
    unrelated = Path(env["BIN_DIR"]) / "unrelated-command"
    unrelated.write_text("keep unrelated executable")
    original_inode = unrelated.stat().st_ino
    (Path(env["BIN_DIR"]) / "dunamodmanager").symlink_to(unrelated)
    state = Path(env["PROTOCOL_STATE"])
    for scheme in ("nxm", "ror2mm"):
        (state / scheme).write_text(f"old-{scheme}.desktop")
    source = (ROOT / "install.sh").read_text()
    section = source[source.index('INSTALL_BACKUP=""') : source.index("# Execution Flow")]
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'info() { :; }; success() { :; }; warn() { :; }; error() { echo "$1" >&2; };\n'
            + section
            + '\nmv() { if [ "${@: -1}" = "$BIN_DIR/dmm" ]; then return 1; fi; command mv "$@"; }\n'
            + "trap finish_installation EXIT\nsnapshot_desktop_integration\ninstall_desktop_integration",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert not (Path(env["DESKTOP_DIR"]) / APP).exists()
    assert unrelated.read_text() == "keep unrelated executable"
    assert unrelated.stat().st_ino == original_inode
    assert not list(Path(env["BIN_DIR"]).glob("dmm.*"))
    for scheme in ("nxm", "ror2mm"):
        assert (state / scheme).read_text() == f"old-{scheme}.desktop"


@pytest.mark.parametrize("linked", [False, True])
def test_install_preserves_unrelated_canonical_launcher(desktop_environment, linked):
    env = desktop_environment
    canonical = Path(env["BIN_DIR"]) / "dunamodmanager"
    original = Path(env["BIN_DIR"]) / "other-command"
    original.write_text("personal executable")
    if linked:
        canonical.symlink_to(original)
    else:
        canonical.write_text("personal executable")
    install(env)
    assert canonical.read_text() == "personal executable"
    assert canonical.is_symlink() == linked
    assert "DMM_MANAGED_LAUNCHER" in (Path(env["BIN_DIR"]) / "dmm").read_text()


@pytest.mark.parametrize("refresh", [False, True])
def test_generic_desktop_open_delivers_protocol_url(
    desktop_environment, tmp_path, monkeypatch, refresh
):
    import json
    import shutil

    if not shutil.which("xdg-open"):
        pytest.skip("xdg-open is unavailable")
    env = {
        **desktop_environment,
        "HOME": str(tmp_path),
        "XDG_CURRENT_DESKTOP": "X-Generic",
        "DISPLAY": ":99",
    }
    source = tmp_path / "repo"
    shutil.copytree(ROOT / "share", source / "share")
    interpreter = source / ".venv/bin/python"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "if sys.argv[1:2] == ['-']:\n"
        "    sys.argv = sys.argv[1:]\n"
        "    exec(compile(sys.stdin.read(), '<installer>', 'exec'))\n"
        "else:\n"
        "    print(json.dumps(sys.argv))\n"
    )
    interpreter.chmod(0o755)
    env.update(SRC_DIR=str(source), VENV_PYTHON=str(interpreter))
    if refresh:
        from dunamodmanager.core.utils.desktop_integration import refresh_desktop_integration

        for key, value in env.items():
            monkeypatch.setenv(key, value)
        with refresh_desktop_integration(source, Path(env["XDG_DATA_HOME"])):
            pass
    else:
        install(env)
    url = "nxm://test_game/mods/1/files/2?key=test_key&expires=123"
    result = subprocess.run(["xdg-open", url], env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == [str(interpreter), "-m", "dunamodmanager.cli", url]


def test_desktop_and_dbus_launch_paths_support_reserved_characters(desktop_environment, tmp_path):
    import json
    import shutil

    from gi.repository import GLib

    env = desktop_environment
    source = tmp_path / "repo space | & % \" $ ` \\ apostrophe'"
    shutil.copytree(ROOT / "share", source / "share")
    # Exercise Exec expansion without activating the real session application.
    template = source / "share/com.github.dunarand.dunamodmanager.desktop.in"
    template.write_text(
        template.read_text().replace("DBusActivatable=true", "DBusActivatable=false")
    )
    interpreter = source / "fake python"
    interpreter.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "if sys.argv[1:2] == ['-']:\n"
        "    sys.argv = sys.argv[1:]\n"
        "    exec(compile(sys.stdin.read(), '<installer>', 'exec'))\n"
        "else:\n"
        "    print(json.dumps(sys.argv))\n"
    )
    interpreter.chmod(0o755)
    install({**env, "SRC_DIR": str(source), "VENV_PYTHON": str(interpreter)})
    service = (
        Path(env["XDG_DATA_HOME"]) / "dbus-1/services/com.github.dunarand.dunamodmanager.service"
    )
    dbus_command = next(
        line[5:] for line in service.read_text().splitlines() if line.startswith("Exec=")
    )
    success, arguments = GLib.shell_parse_argv(dbus_command)
    assert success
    assert arguments == [str(interpreter), "-m", "dunamodmanager.cli", "--gapplication-service"]
    # gio launches the generated entry, so this also checks desktop field-code
    # escaping and key-file decoding rather than comparing generated strings.
    result = subprocess.run(
        ["gio", "launch", str(Path(env["DESKTOP_DIR"]) / APP), "nxm://test_game/mod/1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    arguments = json.loads(result.stdout.strip())
    assert arguments == [str(interpreter), "-m", "dunamodmanager.cli", "nxm://test_game/mod/1"]


def test_snapshot_failure_does_not_rewrite_untouched_desktop_state(desktop_environment):
    env = desktop_environment
    desktop = Path(env["DESKTOP_DIR"]) / APP
    desktop.write_text("original desktop entry")
    original_inode = desktop.stat().st_ino
    icons = Path(env["ICONS_DIR"])
    icons.mkdir(parents=True)
    (icons / "com.github.dunarand.dunamodmanager.svg").write_text("original icon")
    source = (ROOT / "install.sh").read_text()
    section = source[source.index('INSTALL_BACKUP=""') : source.index("# Execution Flow")]
    result = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'info() { :; }; success() { :; }; warn() { :; }; error() { echo "$1" >&2; };\n'
            + section
            + '\ncp() { if [ "$3" = "$ICONS_DIR/com.github.dunarand.dunamodmanager.svg" ]; then return 28; fi; command cp "$@"; }\n'
            + "trap finish_installation EXIT\nsnapshot_desktop_integration\ninstall_desktop_integration",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 28
    assert desktop.read_text() == "original desktop entry"
    assert desktop.stat().st_ino == original_inode
    assert (icons / "com.github.dunarand.dunamodmanager.svg").read_text() == "original icon"


def test_install_requires_exact_launcher_ownership_signature(desktop_environment):
    env = desktop_environment
    launcher = Path(env["BIN_DIR"]) / "dmm"
    original = '#!/bin/bash\n# DMM_MANAGED_LAUNCHERISH\nprintf "personal command"\n'
    launcher.write_text(original)
    install(env)
    assert launcher.read_text() == original


def test_install_reloads_dbus_activation_when_service_dir_created_in_live_session(
    desktop_environment, tmp_path
):
    import shutil

    if not shutil.which("dbus-run-session"):
        pytest.skip("dbus-run-session is unavailable")

    # Strip stubbed D-Bus tools from PATH so real dbus-daemon + busctl/gdbus/dbus-send run.
    real_path = ":".join(
        entry for entry in desktop_environment["PATH"].split(":") if entry != str(tmp_path / "bin")
    )
    stub_dir = tmp_path / "desktop-only-bin"
    stub_dir.mkdir()
    for name in ("xdg-mime", "update-desktop-database", "gtk-update-icon-cache"):
        shutil.copy2(tmp_path / "bin" / name, stub_dir / name)

    env = {
        **desktop_environment,
        "PATH": f"{stub_dir}:{real_path}",
    }
    assert not (Path(env["XDG_DATA_HOME"]) / "dbus-1/services").exists()

    source = (ROOT / "install.sh").read_text()
    section = source[
        source.index("install_desktop_integration() {") : source.index("# Execution Flow")
    ]
    probe = (
        "info() { :; }; success() { :; }; warn() { :; }; error() { return 1; };\n"
        + section
        + "\ninstall_desktop_integration\n"
        + "\"$VENV_PYTHON\" - <<'PY'\n"
        + "from gi.repository import Gio, GLib\n"
        + "bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)\n"
        + "names = bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', "
        + "'org.freedesktop.DBus', 'ListActivatableNames', None, GLib.VariantType('(as)'), "
        + "Gio.DBusCallFlags.NONE, -1, None).unpack()[0]\n"
        + "assert 'com.github.dunarand.dunamodmanager' in names, names\n"
        + "PY\n"
    )
    result = subprocess.run(
        ["dbus-run-session", "--", "bash", "-eu", "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_install_dbus_reload_falls_back_and_tolerates_missing_session_bus(
    desktop_environment, tmp_path
):
    log = tmp_path / "dbus-calls.log"
    install({**desktop_environment, "DBUS_TOOL_LOG": str(log), "BUSCTL_EXIT": "1"})
    assert log.read_text().splitlines() == [
        "busctl --user call org.freedesktop.DBus /org/freedesktop/DBus "
        "org.freedesktop.DBus ReloadConfig",
        "gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus "
        "--method org.freedesktop.DBus.ReloadConfig",
    ]

    log.unlink()
    install({**desktop_environment, "DBUS_TOOL_LOG": str(log), "DBUS_TOOL_EXIT": "1"})
    assert log.read_text().splitlines() == [
        "busctl --user call org.freedesktop.DBus /org/freedesktop/DBus "
        "org.freedesktop.DBus ReloadConfig",
        "gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus "
        "--method org.freedesktop.DBus.ReloadConfig",
        "dbus-send --session --print-reply --dest=org.freedesktop.DBus /org/freedesktop/DBus "
        "org.freedesktop.DBus.ReloadConfig",
    ]


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("refresh", [False, True])
def test_install_and_refresh_protect_portable_launcher(
    desktop_environment, tmp_path, monkeypatch, linked, refresh
):
    env = {**desktop_environment, "HOME": str(tmp_path)}
    desktop = Path(env["DESKTOP_DIR"]) / APP
    entry = '[Desktop Entry]\nExec="/tmp/Personal Copy.AppImage" %u\n'
    if linked:
        managed = tmp_path / "portable.desktop"
        managed.write_text(entry)
        desktop.symlink_to(managed)
    else:
        desktop.write_text(entry)
    handler = Path(env["PROTOCOL_STATE"]) / "nxm"
    handler.write_text("other.desktop")
    if refresh:
        from dunamodmanager.core.utils.desktop_integration import refresh_desktop_integration

        for key, value in env.items():
            monkeypatch.setenv(key, value)
        with refresh_desktop_integration(ROOT, Path(env["XDG_DATA_HOME"])):
            pass
    else:
        with pytest.raises(subprocess.CalledProcessError):
            install(env)
    assert desktop.is_symlink() == linked
    assert desktop.read_text() == entry
    assert handler.read_text() == "other.desktop"
    assert not (Path(env["DATA_DIR"]) / ".prev_nxm_handler").exists()


def test_appimage_launcher_advertises_both_schemes_without_taking_defaults(tmp_path):
    import configparser
    import shutil

    tool = shutil.which("update-desktop-database")
    if not tool:
        pytest.skip("desktop-file-utils is required for desktop MIME discovery")
    applications = tmp_path / "applications"
    applications.mkdir()
    entry = applications / APP
    shutil.copyfile(ROOT / "packaging/appimage" / APP, entry)
    subprocess.run([tool, str(applications)], check=True)
    cache = configparser.ConfigParser(interpolation=None)
    cache.read(applications / "mimeinfo.cache")
    for scheme in ("nxm", "ror2mm"):
        assert APP in cache["MIME Cache"][f"x-scheme-handler/{scheme}"].split(";")
    assert not (applications / "mimeapps.list").exists()
    entry.unlink()
    subprocess.run([tool, str(applications)], check=True)
    assert APP not in (applications / "mimeinfo.cache").read_text()
