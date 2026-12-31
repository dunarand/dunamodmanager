#!/usr/bin/env bash
set -eo pipefail

echo "====================================================="
echo "  Duna Mod Manager — Docker Container Smoke Tests    "
echo "====================================================="

ORIG_HOME="${HOME:-/home/dev}"
ORIG_KEYRING="${ORIG_HOME}/.config/dunamodmanager/.dev_keyring.json"
ORIG_KEYRING_HASH=""
if [ -f "${ORIG_KEYRING}" ]; then
    ORIG_KEYRING_HASH="$(sha256sum "${ORIG_KEYRING}" | awk '{print $1}')"
fi

SMOKE_TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/dmm_smoke_XXXXXX")"
trap 'rm -rf "${SMOKE_TMP_DIR}"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Establish ephemeral test directories for configuration, state, and cache isolation
SMOKE_HOME="${SMOKE_TMP_DIR}/home"
mkdir -p "${SMOKE_HOME}/.local/share" "${SMOKE_HOME}/.config" "${SMOKE_HOME}/.cache" "${SMOKE_HOME}/.local/state"

# Preserve synthetic Steam inputs by linking them into ephemeral HOME
if [ -d "${ORIG_HOME}/.local/share/Steam" ]; then
    ln -s "${ORIG_HOME}/.local/share/Steam" "${SMOKE_HOME}/.local/share/Steam"
fi
if [ -d "${ORIG_HOME}/.steam" ]; then
    ln -s "${ORIG_HOME}/.steam" "${SMOKE_HOME}/.steam"
fi

# Ensure image-owned and existing home venv tools remain available
if [ -d "/opt/venv/bin" ] && [[ ":$PATH:" != *":/opt/venv/bin:"* ]]; then
    export PATH="/opt/venv/bin:${PATH}"
fi
if [ -d "${ORIG_HOME}/.venv/bin" ] && [[ ":$PATH:" != *":${ORIG_HOME}/.venv/bin:"* ]]; then
    export PATH="${ORIG_HOME}/.venv/bin:${PATH}"
fi

export HOME="${SMOKE_HOME}"
export XDG_CONFIG_HOME="${SMOKE_HOME}/.config"
export XDG_DATA_HOME="${SMOKE_HOME}/.local/share"
export XDG_STATE_HOME="${SMOKE_HOME}/.local/state"
export XDG_CACHE_HOME="${SMOKE_HOME}/.cache"

FAILED=0

check() {
    local name="$1"
    shift
    local check_log="${SMOKE_TMP_DIR}/smoke_test.log"
    printf "Testing %-40s ... " "${name}"
    if "$@" > "${check_log}" 2>&1; then
        echo "PASS"
    else
        echo "FAIL"
        cat "${check_log}"
        FAILED=$((FAILED + 1))
    fi
}

# 1. CLI Entrypoint
check "DMM CLI execution" dmm --help

# Verify mounted source provenance if workspace is mounted
if [ -d "/workspace/dunamodmanager/src/dunamodmanager" ]; then
    check "Mounted source provenance resolution" python3 -c "
from pathlib import Path
import dunamodmanager
src_file = Path(dunamodmanager.__file__).resolve()
expected = Path('/workspace/dunamodmanager/src/dunamodmanager').resolve()
assert expected in src_file.parents, f'Expected source under {expected}, got {src_file}'
"
fi

# 2. GTK 4 & Libadwaita imports
check "PyGObject GTK4 / Libadwaita bindings" python3 -c "
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('WebKit', '6.0')
from gi.repository import Gtk, Adw, WebKit
Adw.init()
"

# 3. Bundled application icons
check "Bundled Lucide icon lookup" python3 -c "
import gi
from pathlib import Path

gi.require_version('Gtk', '4.0')
from gi.repository import Gtk
from dunamodmanager.gui import symbolic_icons as icons

theme = Gtk.IconTheme.new()
theme.add_search_path(str(Path(icons.__file__).parent / 'icons'))
icon = theme.lookup_icon(icons.JUMP_TO_MOD, None, 16, 1, Gtk.TextDirection.LTR, Gtk.IconLookupFlags.FORCE_SYMBOLIC)
source = icon.get_file()
assert source is not None and source.get_basename() == icons.JUMP_TO_MOD + '.svg'
"

# 4. Steam Primary & Secondary Library Detection
check "Steam multi-drive discovery" python3 -c "
from pathlib import Path
from dunamodmanager.core.steam import find_steam_libraries, find_all_steam_apps

libs = find_steam_libraries()
lib_paths = [str(p) for p in libs]
assert any('.local/share/Steam' in p for p in lib_paths), f'Primary Steam library not found in {lib_paths}'
assert any('secondary_drive' in p for p in lib_paths), f'Secondary Steam library not found in {lib_paths}'

apps = find_all_steam_apps()
app_ids = {str(a.get('appid')) for a in apps}
assert '1091500' in app_ids, f'Cyberpunk 2077 (1091500) not found in {app_ids}'
assert '489830' in app_ids, f'Skyrim SE (489830) not found in {app_ids}'
"

# 5. Dev Keyring Roundtrip and Restrictive Permissions
check "Dev plaintext keyring storage" python3 -c "
import os
import stat
from pathlib import Path
os.environ['DMM_DEV_PLAINTEXT_KEYRING'] = '1'
from dunamodmanager.core.api.auth import set_api_key, get_api_key, delete_api_key, _get_dev_keyring_file

test_key = 'smoke_test_secret_key_12345'
set_api_key(test_key)
assert get_api_key() == test_key, 'Dev keyring get_api_key failed to match set_api_key'

key_file = _get_dev_keyring_file()
assert key_file.is_file(), f'Keyring file {key_file} not found'
mode = stat.S_IMODE(key_file.stat().st_mode)
assert mode == 0o600, f'Expected 0600 mode on dev keyring, got {oct(mode)}'

delete_api_key()
assert get_api_key() is None, 'Dev keyring delete_api_key failed to clear key'
"

# 6. Preexisting Dev Keyring Preservation Check
# shellcheck disable=SC2317,SC2329
verify_keyring_isolation() {
    if [ -n "${ORIG_KEYRING_HASH}" ]; then
        local curr_hash
        curr_hash="$(sha256sum "${ORIG_KEYRING}" 2>/dev/null | awk '{print $1}')"
        if [ "${ORIG_KEYRING_HASH}" != "${curr_hash}" ]; then
            echo "Preexisting development keyring was modified during smoke test!"
            return 1
        fi
    else
        if [ -f "${ORIG_KEYRING}" ]; then
            echo "Development keyring was leaked into original home volume during smoke test!"
            return 1
        fi
    fi
    return 0
}
check "Preexisting dev keyring isolation" verify_keyring_isolation

# 7. Bounded Real Application-Start Smoke Test
check "Bounded real GUI application startup" python3 -c "
import sys
from pathlib import Path

repo_root = Path('/workspace/dunamodmanager')
if repo_root.exists() and str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from scripts.test_display import headless_display
with headless_display():
    from gi.repository import GLib
    from dunamodmanager.core.utils.process_identity import set_gui_process_identity
    from dunamodmanager.gui.app import DunaModManagerApp

    set_gui_process_identity()
    app = DunaModManagerApp()
    activation_error = []
    def on_activate(a):
        try:
            assert a.win is not None, 'Application activated without an initialized main window'
            assert a.win.is_visible(), 'Application main window is not visible'
            assert hasattr(a.win, 'main_paned') and a.win.main_paned is not None, 'Main window hierarchy incomplete'
            assert getattr(a, 'exit_code', 0) == 0, f'Application recorded error exit code: {a.exit_code}'
            print('DMM App Activated successfully with initialized main window in headless display')
        except Exception as exc:
            activation_error.append(exc)
        finally:
            def quit_when_settled():
                if not a.startup_ready and not a.exit_code:
                    return GLib.SOURCE_CONTINUE
                a.quit()
                return GLib.SOURCE_REMOVE
            GLib.timeout_add(25, quit_when_settled)
    app.connect_after('activate', on_activate)
    def startup_timeout():
        activation_error.append(TimeoutError('Application startup did not settle within 15 seconds'))
        app.quit()
        return GLib.SOURCE_REMOVE
    deadline = GLib.timeout_add_seconds(15, startup_timeout)
    try:
        exit_code = app.run([])
    finally:
        if GLib.MainContext.default().find_source_by_id(deadline):
            GLib.source_remove(deadline)
    if activation_error:
        raise activation_error[0]
    assert exit_code == 0, f'Application run exited with {exit_code}'
    assert app.exit_code == 0, f'Application recorded error exit code: {app.exit_code}'
"

echo "====================================================="
if [ "$FAILED" -eq 0 ]; then
    echo "  ALL CONTAINER CHECKS PASSED ✅"
    echo "====================================================="
    exit 0
else
    echo "  ${FAILED} CONTAINER CHECKS FAILED ❌"
    echo "====================================================="
    exit 1
fi
