#!/usr/bin/env bash
# ==============================================================================
# Duna Mod Manager - Uninstallation Script
# https://github.com/dunarand/dunamodmanager
#
# Strictly unprivileged (NO sudo required).
# ==============================================================================

set -euo pipefail

# ANSI Colors (only if connected to terminal and NO_COLOR is unset)
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    BOLD=$'\033[1m'
    GREEN=$'\033[0;32m'
    BLUE=$'\033[0;34m'
    YELLOW=$'\033[1;33m'
    RED=$'\033[0;31m'
    RESET=$'\033[0m'
else
    BOLD=""
    GREEN=""
    BLUE=""
    YELLOW=""
    RED=""
    RESET=""
fi

info() {
    printf "${BLUE}${BOLD}[*]${RESET} %s\n" "$1"
}

success() {
    printf "${GREEN}${BOLD}[✓]${RESET} %s\n" "$1"
}

warn() {
    printf "${YELLOW}${BOLD}[!]${RESET} %s\n" "$1"
}

error() {
    printf "${RED}${BOLD}[✗]${RESET} %s\n" "$1" >&2
}

NON_INTERACTIVE=false
PURGE_ALL=false
KEEP_ALL=false

for arg in "$@"; do
    case "$arg" in
        --purge|--purge-all)
            PURGE_ALL=true
            NON_INTERACTIVE=true
            ;;
        -y|--yes|--unattended)
            NON_INTERACTIVE=true
            ;;
        --keep-data)
            KEEP_ALL=true
            NON_INTERACTIVE=true
            ;;
        -h|--help)
            echo "Usage: ./uninstall.sh [OPTIONS]"
            echo
            echo "Options:"
            echo "  -y, --yes             Unattended mode (removes app & desktop integrations, preserves user data unless --purge is specified)"
            echo "  --purge, --purge-all  Remove owned data, caches, databases, staging, downloads, and app backups (disable mods first)"
            echo "  --keep-data           Preserve user configuration, database, staging data, and app backups"
            echo "  -h, --help            Show this help message"
            exit 0
            ;;
        *)
            error "Unknown option: '$arg'"
            echo "Run './uninstall.sh --help' for usage."
            exit 1
            ;;
    esac
done

if [ "$PURGE_ALL" = true ] && [ "$KEEP_ALL" = true ]; then
    error "Cannot specify both --purge and --keep-data."
    exit 1
fi

# Consistent XDG Base Directory specification with absolute path validation (Fix #18)
validate_xdg_path() {
    local val="$1"
    local fallback="$2"
    if [ -n "$val" ] && [[ "$val" = /* ]]; then
        printf "%s" "$val"
    else
        printf "%s" "$fallback"
    fi
}

XDG_DATA_HOME=$(validate_xdg_path "${XDG_DATA_HOME:-}" "${HOME}/.local/share")
XDG_CONFIG_HOME=$(validate_xdg_path "${XDG_CONFIG_HOME:-}" "${HOME}/.config")
XDG_STATE_HOME=$(validate_xdg_path "${XDG_STATE_HOME:-}" "${HOME}/.local/state")
XDG_CACHE_HOME=$(validate_xdg_path "${XDG_CACHE_HOME:-}" "${HOME}/.cache")

# Resolve the home prefix without following links inside the installation path.
DEFAULT_INSTALL_DIR="${XDG_DATA_HOME%/}/dunamodmanager/app"
if [[ "$DEFAULT_INSTALL_DIR" = "${HOME%/}/"* ]] && [ -d "$HOME" ]; then
    PHYSICAL_HOME=$(cd -- "$HOME" && pwd -P)
    DEFAULT_INSTALL_DIR="${PHYSICAL_HOME%/}${DEFAULT_INSTALL_DIR#"${HOME%/}"}"
fi
DESKTOP_DIR="${XDG_DATA_HOME}/applications"
ICONS_DIR="${XDG_DATA_HOME}/icons/hicolor/scalable/apps"
BIN_DIR="${HOME}/.local/bin"

CONFIG_DIR="${XDG_CONFIG_HOME}/dunamodmanager"
DATA_DIR="${XDG_DATA_HOME}/dunamodmanager"
STATE_DIR="${XDG_STATE_HOME}/dunamodmanager"
CACHE_DIR="${XDG_CACHE_HOME}/dunamodmanager"

DOWNLOADS_DIR="${DATA_DIR}/downloads"
STAGING_DIR="${DATA_DIR}/staging"
DB_FILE_SQLITE="${DATA_DIR}/dmm.sqlite"
DB_FILE_LEGACY="${DATA_DIR}/dunamodmanager.db"
LOGS_DIR="${DATA_DIR}/logs"

installation_path_is_unlinked() {
    local path="$1"
    while [ -n "$path" ]; do
        [ ! -L "$path" ] || return 1
        path="${path%/*}"
    done
}

# Keep the inode outside the app tree and never unlink it: removing a held lock
# would allow a second invocation to lock a different inode at the same path.
acquire_installation_lock() {
    if ! command -v flock &>/dev/null; then
        error "Install util-linux (flock) before running installation or removal."
        exit 1
    fi
    mkdir -p -- "$XDG_DATA_HOME"
    local lock_file="$XDG_DATA_HOME/.dunamodmanager-install.lock"
    if [ -L "$lock_file" ] || { [ -e "$lock_file" ] && [ ! -f "$lock_file" ]; }; then
        error "Refusing an unsafe installation lock path: $lock_file"
        exit 1
    fi
    exec 9>>"$lock_file"
    if ! flock -n 9; then
        error "Another DMM installer or uninstaller is running. Retry after it finishes."
        exit 1
    fi
}

acquire_installation_lock

if [ -d "$DEFAULT_INSTALL_DIR" ] && installation_path_is_unlinked "$DEFAULT_INSTALL_DIR"; then
    DEFAULT_INSTALL_DIR=$(cd -- "$DEFAULT_INSTALL_DIR" && pwd -P)
fi

# Check whether install metadata exists (identifies cloned repo vs default install dir) (Fix #1)
RECORDED_LOC=""
CLONED_REPO_DIR=""
if [ -f "${DATA_DIR}/.install_location" ]; then
    if ! RECORDED_LOC=$(head -n 1 "${DATA_DIR}/.install_location"); then
        error "Cannot read ${DATA_DIR}/.install_location. Fix file permissions and retry; no files were removed."
        exit 1
    fi
    if [[ "$RECORDED_LOC" = /* ]] && [ -d "$RECORDED_LOC" ]; then
        if [ "$RECORDED_LOC" -ef "$DEFAULT_INSTALL_DIR" ]; then
            RECORDED_LOC="$DEFAULT_INSTALL_DIR"
        else
            RECORDED_LOC=$(cd -- "$RECORDED_LOC" && pwd -P)
            CLONED_REPO_DIR="$RECORDED_LOC"
        fi
    fi
fi

# TTY detection & Safe prompt reader
if [ ! -t 0 ]; then
    if [ -r /dev/tty ] && { exec 3</dev/tty; } 2>/dev/null; then
        PROMPT_FD=3
    else
        NON_INTERACTIVE=true
        PROMPT_FD=0
    fi
else
    PROMPT_FD=0
fi

# Clean prompt reader without eval (Fix #17)
prompt_read() {
    local prompt_msg="$1"
    local var_name="$2"
    if [ "$NON_INTERACTIVE" = true ]; then
        printf -v "$var_name" '%s' ""
        return 0
    fi
    read -r -p "$prompt_msg" "${var_name?}" <&"$PROMPT_FD"
}

printf "%s\n" "${BOLD}====================================================${RESET}"
printf "%s\n" "${BOLD}         Duna Mod Manager Uninstaller              ${RESET}"
printf "%s\n" "${BOLD}====================================================${RESET}"
echo

# ------------------------------------------------------------------------------
# 0. Check for Active Running Processes with Precise Inspection (Fix #2)
# ------------------------------------------------------------------------------
is_dmm_process() {
    local pid="$1"
    [ -O "/proc/$pid" ] && [ -r "/proc/$pid/cmdline" ] || return 1
    local args=() index name
    mapfile -d '' -t args < "/proc/$pid/cmdline" 2>/dev/null || return 1
    [ ${#args[@]} -gt 0 ] || return 1
    # The GUI deliberately replaces argv with its desktop identity.
    if [ "${args[0]}" = "com.github.dunarand.dunamodmanager" ]; then
        return 0
    fi
    name=${args[0]##*/}
    [[ "$name" = python* ]] || return 1
    # Only interpreter options select a module. A -m appearing after -c or a
    # script name is application data and must never identify a process to kill.
    index=1
    while [ "$index" -lt "${#args[@]}" ]; do
        case "${args[index]}" in
            -m)
                [ "$((index+1))" -lt "${#args[@]}" ] || return 1
                case "${args[index+1]}" in dunamodmanager.cli|dunamodmanager) return 0 ;; esac
                return 1 ;;
            -c|-) return 1 ;;
            -W|-X) index=$((index+2)) ;;
            --) index=$((index+1)); break ;;
            -*) index=$((index+1)) ;;
            *) break ;;
        esac
    done
    # Also recognize the package's generated Python console entry points.
    if [ "$index" -lt "${#args[@]}" ]; then
        local arg="${args[index]}"
        case "$arg" in
            "$DEFAULT_INSTALL_DIR/.venv/bin/dmm"|"$DEFAULT_INSTALL_DIR/.venv/bin/dunamodmanager") return 0 ;;
        esac
        if [ "$arg" -ef "$DEFAULT_INSTALL_DIR/.venv/bin/dmm" ] || [ "$arg" -ef "$DEFAULT_INSTALL_DIR/.venv/bin/dunamodmanager" ]; then
            return 0
        fi
        if [ -n "$CLONED_REPO_DIR" ]; then
            case "$arg" in
                "$CLONED_REPO_DIR/.venv/bin/dmm"|"$CLONED_REPO_DIR/.venv/bin/dunamodmanager") return 0 ;;
            esac
            if [ "$arg" -ef "$CLONED_REPO_DIR/.venv/bin/dmm" ] || [ "$arg" -ef "$CLONED_REPO_DIR/.venv/bin/dunamodmanager" ]; then
                return 0
            fi
        fi
    fi
    return 1
}

check_running_processes() {
    if [ ! -d /proc ]; then
        error "Cannot verify running applications without /proc. Close DMM and run on Linux."
        exit 1
    fi
    local running_pids=() pid_dir pid
    for pid_dir in /proc/[0-9]*; do
        pid=${pid_dir##*/}
        if [ "$pid" != "$$" ] && [ "$pid" != "${PPID:-0}" ] && is_dmm_process "$pid"; then
            running_pids+=("$pid")
        fi
    done
    [ ${#running_pids[@]} -gt 0 ] || return 0
    warn "Detected active Duna Mod Manager process(es): ${running_pids[*]}"
    if [ "$NON_INTERACTIVE" != true ]; then
        local response=""
        prompt_read "Close DMM now? [y/N]: " response
        if [[ ! "${response:-}" =~ ^[yY]([eE][sS])?$ ]]; then
            error "Close DMM before uninstalling."
            exit 1
        fi
    fi
    for pid in "${running_pids[@]}"; do
        if is_dmm_process "$pid"; then
            kill "$pid" || { error "Could not close DMM process $pid."; exit 1; }
        fi
    done
    local attempt active
    for ((attempt=0; attempt<50; attempt++)); do
        active=false
        for pid in "${running_pids[@]}"; do
            if is_dmm_process "$pid"; then active=true; fi
        done
        [ "$active" = true ] || return 0
        sleep 0.1
    done
    error "DMM did not exit cleanly. Close it before retrying; no files were removed."
    exit 1
}

# Choose data operations before removing anything, so deployment preflight can
# preserve a usable installation when cleanup would strand game files.
DELETE_CONFIG=false
DELETE_STATE=false
DELETE_DATABASE=false
DELETE_STAGING=false
DELETE_LOGS=false
DELETE_DOWNLOADS=false
DELETE_BACKUPS=false
CLEANUP_INCOMPLETE=false
CUSTOM_STAGING_DIRS=()
CUSTOM_DOWNLOAD_DIRS=()

if [ "$PURGE_ALL" = true ]; then
    DELETE_CONFIG=true
    DELETE_STATE=true
    DELETE_DATABASE=true
    DELETE_STAGING=true
    DELETE_LOGS=true
    DELETE_DOWNLOADS=true
    DELETE_BACKUPS=true
elif [ "$NON_INTERACTIVE" != true ]; then
    printf 'Select data to delete (unselected data is preserved):\n'
    printf '  [1] Configuration and plugins: %s\n' "$CONFIG_DIR"
    printf '  [2] Window state: %s\n' "$STATE_DIR"
    printf '  [3] Mod database: %s\n' "$DB_FILE_SQLITE"
    printf '  [4] Staging (default and configured custom locations)\n'
    printf '  [5] Application logs: %s\n' "$LOGS_DIR"
    printf '  [6] Downloads (default and configured custom locations)\n'
    printf '  [7] Previous application installation backups\n'
    printf '  [A] All above   [N] Keep all (default)\n'
    selection=""
    prompt_read "Enter comma-separated numbers, A, or N: " selection
    selection=$(printf '%s' "${selection:-n}" | tr '[:upper:]' '[:lower:]' | tr -d ' ')
    if [ "$selection" = a ] || [ "$selection" = all ]; then
        confirmation=""
        prompt_read "Delete all listed data including downloaded archives? [y/N]: " confirmation
        if [[ "${confirmation:-}" =~ ^[yY]([eE][sS])?$ ]]; then selection=1,2,3,4,5,6,7; else selection=n; fi
    fi
    IFS=',' read -r -a choices <<< "$selection"
    for choice in "${choices[@]}"; do
        case "$choice" in
            1) DELETE_CONFIG=true ;;
            2) DELETE_STATE=true ;;
            3) DELETE_DATABASE=true ;;
            4) DELETE_STAGING=true ;;
            5) DELETE_LOGS=true ;;
            7) DELETE_BACKUPS=true ;;
            6)
                confirmation=""
                prompt_read "Delete archives in default and configured download locations? [y/N]: " confirmation
                if [[ "${confirmation:-}" =~ ^[yY]([eE][sS])?$ ]]; then DELETE_DOWNLOADS=true; fi ;;
            n|no) : ;;
            *) error "Unknown selection: $choice. No files were removed."; exit 1 ;;
        esac
    done
fi

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
DATA_HELPER="$SCRIPT_DIR/scripts/uninstall_data.py"
DATA_PYTHON=python3
if [ -n "$CLONED_REPO_DIR" ] && [ -x "$CLONED_REPO_DIR/.venv/bin/python" ]; then
    DATA_PYTHON="$CLONED_REPO_DIR/.venv/bin/python"
elif installation_path_is_unlinked "$DEFAULT_INSTALL_DIR" &&
    [ -x "$DEFAULT_INSTALL_DIR/.venv/bin/python" ]; then
    DATA_PYTHON="$DEFAULT_INSTALL_DIR/.venv/bin/python"
fi

# Read final persisted settings only after all application writers have exited.
check_running_processes

if [ "$DELETE_CONFIG" = true ] || [ "$DELETE_DATABASE" = true ] ||
    [ "$DELETE_STAGING" = true ] || [ "$DELETE_DOWNLOADS" = true ]; then
    # A real temporary output preserves discovery's exit status and NUL paths.
    discovered=$(mktemp)
    if ! "$DATA_PYTHON" "$DATA_HELPER" discover "$DATA_DIR" "$CONFIG_DIR" > "$discovered"; then
        rm -f -- "$discovered"
        error "Cannot discover all data locations. No files were removed. Repair configuration or use --keep-data."
        exit 1
    fi
    while IFS= read -r -d '' kind && IFS= read -r -d '' location; do
        case "$kind" in
            staging) CUSTOM_STAGING_DIRS+=("$location") ;;
            downloads) CUSTOM_DOWNLOAD_DIRS+=("$location") ;;
        esac
        info "Configured $kind location: $location"
    done < "$discovered"
    rm -f -- "$discovered"
fi
if [ "$DELETE_CONFIG" = true ] || [ "$DELETE_DATABASE" = true ] || [ "$DELETE_STAGING" = true ]; then
    "$DATA_PYTHON" "$DATA_HELPER" check-deployments "$DATA_DIR" "$STAGING_DIR" "${CUSTOM_STAGING_DIRS[@]}"
fi

# Complete fallible data cleanup while the application and launchers still exist.
STAGING_ARGUMENTS=(--staging-root "$STAGING_DIR")
for location in "${CUSTOM_STAGING_DIRS[@]}"; do
    STAGING_ARGUMENTS+=(--staging-root "$location")
done
if [ "$DELETE_DOWNLOADS" = true ]; then
    # Validate all download roots before staging deletion changes the tree.
    "$DATA_PYTHON" "$DATA_HELPER" check-downloads "$DATA_DIR" "$DOWNLOADS_DIR" "${CUSTOM_DOWNLOAD_DIRS[@]}" "${STAGING_ARGUMENTS[@]}"
fi
run_data_cleanup() {
    local status=0
    if [ "$1" = downloads ]; then
        "$DATA_PYTHON" "$DATA_HELPER" "$1" "$DATA_DIR" "$2" "${STAGING_ARGUMENTS[@]}" || status=$?
    else
        "$DATA_PYTHON" "$DATA_HELPER" "$1" "$DATA_DIR" "$2" || status=$?
    fi
    if [ "$status" -eq 2 ]; then
        CLEANUP_INCOMPLETE=true
    elif [ "$status" -ne 0 ]; then
        error "Cleanup failed. Application and remaining metadata were preserved; resolve the error before retrying."
        exit "$status"
    fi
}

if [ "$DELETE_STAGING" = true ]; then
    run_data_cleanup staging "$STAGING_DIR"
    for location in "${CUSTOM_STAGING_DIRS[@]}"; do
        if [ "$location" != "$STAGING_DIR" ]; then run_data_cleanup staging "$location"; fi
    done
fi
if [ "$DELETE_DOWNLOADS" = true ]; then
    run_data_cleanup downloads "$DOWNLOADS_DIR"
    for location in "${CUSTOM_DOWNLOAD_DIRS[@]}"; do
        if [ "$location" != "$DOWNLOADS_DIR" ]; then run_data_cleanup downloads "$location"; fi
    done
fi
if [ "$DELETE_BACKUPS" = true ]; then
    run_data_cleanup backups "$DATA_DIR"
fi
if [ "$DELETE_DATABASE" = true ]; then
    for name in originals version_user_files lifecycle_journals; do
        recovery="$DATA_DIR/$name"
        if [ -L "$recovery" ] || [ -e "$recovery" ]; then
            # Only remove empty directories. These trees may be the sole copy
            # of original game files or user edits needed for recovery.
            if ! rmdir -- "$recovery" 2>/dev/null; then
                warn "Preserving recovery files for manual review: $recovery"
                CLEANUP_INCOMPLETE=true
            fi
        fi
    done
fi
if [ "$CLEANUP_INCOMPLETE" = true ]; then
    warn "Some unrecognized or shared data was preserved. Keeping configuration and database for recovery."
else
    if [ "$DELETE_CONFIG" = true ]; then rm -rf -- "$CONFIG_DIR"; fi
    if [ "$DELETE_DATABASE" = true ]; then
        rm -f -- "$DB_FILE_SQLITE" "$DB_FILE_SQLITE-wal" "$DB_FILE_SQLITE-shm" "$DB_FILE_SQLITE-journal"
        rm -f -- "$DB_FILE_LEGACY" "$DB_FILE_LEGACY-wal" "$DB_FILE_LEGACY-shm" "$DB_FILE_LEGACY-journal"
        rm -f -- "$DB_FILE_SQLITE.cleanup.lock" "$DB_FILE_LEGACY.cleanup.lock"
    fi
fi
if [ "$DELETE_STATE" = true ]; then rm -rf -- "$STATE_DIR"; fi
if [ "$DELETE_LOGS" = true ]; then rm -rf -- "$LOGS_DIR"; fi


# ------------------------------------------------------------------------------
# 2. Remove Desktop Integrations & Protocol Associations
# ------------------------------------------------------------------------------
info "Removing desktop integration and launcher scripts..."

# A personal AppImage can share the desktop ID. Only the source launcher
# invokes the Python module. A symlink may belong to an external manager.
desktop_entry="${DESKTOP_DIR}/com.github.dunarand.dunamodmanager.desktop"
if [ -L "$desktop_entry" ] || { [ -e "$desktop_entry" ] &&
    { [ ! -f "$desktop_entry" ] || ! grep -Eq '^Exec=.* -m dunamodmanager\.cli([[:space:]]|$)' "$desktop_entry"; }; }; then
    independent_desktop=true
    info "Preserving independently managed desktop entry and protocol associations: $desktop_entry"
else
    independent_desktop=false
    # Keep compatibility with existing .prev_nxm_handler backups, and restore
    # Thunderstore independently. Preserve defaults changed by the user after install.
    for scheme in nxm ror2mm; do
        backup_handler_file="${DATA_DIR}/.prev_${scheme}_handler"
        if [ -f "$backup_handler_file" ]; then
            if ! prev_handler=$(head -n 1 "$backup_handler_file"); then
                error "Cannot read ${backup_handler_file}. Fix file permissions and retry; application files were kept."
                exit 1
            fi
            if [ -n "$prev_handler" ] && ! command -v xdg-mime &>/dev/null; then
                error "Cannot restore ${scheme} without xdg-mime. Install xdg-utils and retry; application files and ${backup_handler_file} were kept."
                exit 1
            fi
            if [ -n "$prev_handler" ] && command -v xdg-mime &>/dev/null; then
                if ! current_handler=$(xdg-mime query default "x-scheme-handler/${scheme}"); then
                    error "Cannot query the ${scheme} protocol handler. Application files and ${backup_handler_file} were kept; retry after fixing desktop integration."
                    exit 1
                fi
                if [ "$current_handler" = "com.github.dunarand.dunamodmanager.desktop" ]; then
                    info "Restoring previous ${scheme} protocol handler: ${prev_handler}..."
                    if ! xdg-mime default "${prev_handler}" "x-scheme-handler/${scheme}"; then
                        error "Could not restore ${scheme} protocol handler. Application files and ${backup_handler_file} were kept; retry after fixing desktop integration."
                        exit 1
                    fi
                fi
            fi
            rm -f "$backup_handler_file"
        fi
    done

    # Remove exact desktop IDs and drop scheme keys whose handler list is empty.
    mimeapps_cleanup=(
        -e '/^[^#=]+=/!b'
        -e ':strip'
        -e 's/(=|;)com\.github\.dunarand\.dunamodmanager\.desktop(;|$)/\1/'
        -e 't strip'
        -e '/^x-scheme-handler\/(nxm|ror2mm)=;*$/d'
    )
    for mimeapps_file in "${XDG_CONFIG_HOME}/mimeapps.list" "${XDG_DATA_HOME}/applications/mimeapps.list"; do
        if [ -f "$mimeapps_file" ]; then
            sed_options=(-E -i)
            if sed --version 2>&1 | grep -F "GNU sed" >/dev/null; then
                sed_options=(--follow-symlinks "${sed_options[@]}")
            fi
            if ! sed "${sed_options[@]}" "${mimeapps_cleanup[@]}" "$mimeapps_file"; then
                error "Could not update ${mimeapps_file}. Application files were kept; fix file permissions or free disk space and retry."
                exit 1
            fi
        fi
    done

    rm -f -- "$desktop_entry"
fi
icon="com.github.dunarand.dunamodmanager.svg"
for name in dunamodmanager.svg dmm.svg; do
    alias="$ICONS_DIR/$name"
    owner="$ICONS_DIR/.$icon.$name"
    if [ -L "$owner" ] && [ "$(readlink -- "$owner")" = "$icon" ]; then
        # GNU stat observes the symlink inode without following it.
        if [ -L "$alias" ] && owner_inode=$(stat -c '%d:%i' -- "$owner") &&
            alias_inode=$(stat -c '%d:%i' -- "$alias") && [ "$owner_inode" = "$alias_inode" ]; then
            rm -f -- "$alias"
        fi
        rm -f -- "$owner"
    fi
done
if [ "$independent_desktop" = false ]; then
    rm -f -- "$ICONS_DIR/$icon"
fi
service_entry="${XDG_DATA_HOME}/dbus-1/services/com.github.dunarand.dunamodmanager.service"
if [ ! -L "$service_entry" ] && [ -f "$service_entry" ] &&
    grep -Eq '^Exec=.* -m dunamodmanager\.cli([[:space:]]|$)' "$service_entry"; then
    rm -f -- "$service_entry"
fi

# Remove only our signed launcher and the alias that actually points to it.
target_bin="${BIN_DIR}/dmm"
owned_launcher=false
if [ ! -L "$target_bin" ] && [ -f "$target_bin" ] && grep -qx '# DMM_MANAGED_LAUNCHER v1' "$target_bin"; then
    owned_launcher=true
    rm -f -- "$target_bin"
fi
if [ "$owned_launcher" = true ] && [ -L "$BIN_DIR/dunamodmanager" ] && [ "$(readlink "$BIN_DIR/dunamodmanager")" = dmm ]; then
    rm -f -- "$BIN_DIR/dunamodmanager"
fi

# Update desktop database
if command -v update-desktop-database &>/dev/null; then
    update-desktop-database "${DESKTOP_DIR}" &>/dev/null || true
fi

# Update icon cache
if command -v gtk-update-icon-cache &>/dev/null; then
    gtk-update-icon-cache -f -t "${XDG_DATA_HOME}/icons/hicolor" &>/dev/null || true
fi

# Refresh session D-Bus activation cache so removed services stop resolving immediately.
if command -v busctl &>/dev/null &&
    busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus ReloadConfig &>/dev/null; then
    :
elif command -v gdbus &>/dev/null &&
    gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.ReloadConfig &>/dev/null; then
    :
elif command -v dbus-send &>/dev/null &&
    dbus-send --session --print-reply --dest=org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus.ReloadConfig &>/dev/null; then
    :
fi

success "Desktop entries, icons, and 'dmm' launcher cleaned up."

# ------------------------------------------------------------------------------
# 3. Clean Caches
# ------------------------------------------------------------------------------
if [ -d "${CACHE_DIR}" ]; then
    info "Clearing cache directory: ${CACHE_DIR}"
    rm -rf "${CACHE_DIR}"
fi

# ------------------------------------------------------------------------------
# 4. Remove Application Installation Files with Ownership & Location Guards
# ------------------------------------------------------------------------------
# Recorded paths alone are not ownership evidence: the directory may have
# been replaced since installation. Require the exact marker at removal time.
should_delete_default_app=false
if [ -e "$DEFAULT_INSTALL_DIR" ] || [ -L "$DEFAULT_INSTALL_DIR" ]; then
    if [ -z "$CLONED_REPO_DIR" ] && { [ -z "$RECORDED_LOC" ] || [ "$RECORDED_LOC" = "$DEFAULT_INSTALL_DIR" ]; }; then
        if installation_path_is_unlinked "$DEFAULT_INSTALL_DIR" &&
            [ ! -L "$DEFAULT_INSTALL_DIR" ] && [ -f "$DEFAULT_INSTALL_DIR/.dmm_install_marker" ] &&
            [ ! -L "$DEFAULT_INSTALL_DIR/.dmm_install_marker" ] &&
            [ "$(cat "$DEFAULT_INSTALL_DIR/.dmm_install_marker")" = dunamodmanager-install-v1 ]; then
            should_delete_default_app=true
        else
            warn "Preserving unconfirmed installation directory: $DEFAULT_INSTALL_DIR"
            CLEANUP_INCOMPLETE=true
        fi
    fi
fi
if [ "$should_delete_default_app" = true ]; then
    info "Removing application installation directory: $DEFAULT_INSTALL_DIR"
    rm -rf -- "$DEFAULT_INSTALL_DIR"
fi

if [ -n "$CLONED_REPO_DIR" ]; then
    info "Note: Duna Mod Manager was installed from a local repository at:"
    printf "  ${BOLD}%s${RESET}\n" "$CLONED_REPO_DIR"
    printf "  The repository files and its '.venv' were NOT deleted.\n"
fi

# Clean up install metadata and empty parent DATA_DIR if empty
rm -f "${DATA_DIR}/.install_location"
if [ -d "${DATA_DIR}" ]; then
    rmdir "${DATA_DIR}" 2>/dev/null || true
fi

if [ "$CLEANUP_INCOMPLETE" = true ]; then
    warn "Uninstall completed with preserved data; review the paths above for manual cleanup."
    exit 2
fi

echo
printf "%s\n" "${GREEN}${BOLD}====================================================${RESET}"
printf "%s\n" "${GREEN}${BOLD}   Duna Mod Manager uninstalled successfully.       ${RESET}"
printf "%s\n" "${GREEN}${BOLD}====================================================${RESET}"
if [ "$PURGE_ALL" != true ]; then
    printf "\nNotice: Any unselected user data (e.g. downloaded mods, settings, database)\n"
    printf "was preserved and remains on your system.\n"
fi
echo
