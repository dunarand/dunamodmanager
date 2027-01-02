#!/usr/bin/env bash
# ==============================================================================
# Duna Mod Manager - Installation Script
# https://github.com/dunarand/dunamodmanager
#
# Supports both:
#   1. Local run from a checkout or extracted release: ./install.sh
#   2. Remote execution via curl:        curl -fsSL https://.../install.sh | bash -s -- [OPTIONS]
#
# Options:
#   -y, --yes, --unattended   Non-interactive mode (auto-accept defaults)
#   --channel stable|preview  Select a published release channel (default: stable)
#   --tag vX.Y.Z              Install a specific published release
#   -h, --help                Show this help message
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

REPO_URL="https://github.com/dunarand/dunamodmanager.git"
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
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

NON_INTERACTIVE=false
RELEASE_CHANNEL=""
RELEASE_TAG=""

while [ "$#" -gt 0 ]; do
    case "$1" in
        -y|--yes|--unattended)
            NON_INTERACTIVE=true
            ;;
        --channel)
            if [ "${2:-}" != stable ] && [ "${2:-}" != preview ]; then
                error "Use --channel stable or --channel preview."
                exit 1
            fi
            RELEASE_CHANNEL="$2"
            shift
            ;;
        --tag)
            if [[ ! "${2:-}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
                error "Use an exact release tag in the form --tag vX.Y.Z."
                exit 1
            fi
            RELEASE_TAG="$2"
            shift
            ;;
        -h|--help)
            echo "Usage: ./install.sh [OPTIONS]"
            echo
            echo "Options:"
            echo "  -y, --yes, --unattended  Run non-interactively without prompt confirmation"
            echo "  --channel stable|preview  Install the latest stable release (default) or include prereleases"
            echo "  --tag vX.Y.Z              Install that exact published release"
            echo "  -h, --help               Show this help message"
            exit 0
            ;;
        *)
            error "Unknown option: '$1'"
            echo "Run './install.sh --help' for usage."
            exit 1
            ;;
    esac
    shift
done

if [ -n "$RELEASE_CHANNEL" ] && [ -n "$RELEASE_TAG" ]; then
    error "Choose one of --channel and --tag."
    exit 1
fi

# Safe prompt file descriptor (handles `curl ... | bash` without eating script stdin)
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

# ------------------------------------------------------------------------------
# 1. OS & Package Manager Detection
# ------------------------------------------------------------------------------
detect_os_pkg_manager() {
    local d_id="" d_like=""
    if [ -f /etc/os-release ]; then
        # shellcheck source=/dev/null
        d_id=$( ( . /etc/os-release 2>/dev/null; printf "%s" "${ID:-}" ) )
        # shellcheck source=/dev/null
        d_like=$( ( . /etc/os-release 2>/dev/null; printf "%s" "${ID_LIKE:-}" ) )
    fi

    OS_ID_CORPUS=" ${d_id} ${d_like} "
    local immutable=false
    if [ -e /run/ostree-booted ] && command -v rpm-ostree &>/dev/null; then immutable=true; fi
    select_package_manager "$OS_ID_CORPUS" "$immutable"
}

select_package_manager() {
    local corpus="$1" immutable="$2" candidate
    PKG_MGR=unknown
    PKG_MGR_CMD=""

    # Native OS identity takes precedence over foreign package-manager binaries.
    case "$corpus" in
        *" arch "*|*" steamos "*) PKG_MGR=pacman ;;
        *" fedora "*|*" rhel "*|*" centos "*) PKG_MGR=dnf ;;
        *" debian "*|*" ubuntu "*) PKG_MGR=apt ;;
        *" suse "*|*" opensuse"*) PKG_MGR=zypper ;;
        *" alpine "*) PKG_MGR=apk ;;
        *" void "*) PKG_MGR=xbps ;;
    esac
    if [ "$PKG_MGR" = unknown ]; then
        for candidate in pacman dnf dnf5 apt-get apt zypper apk xbps-install rpm-ostree; do
            if command -v "$candidate" &>/dev/null; then
                case "$candidate" in
                    apt-get|apt) PKG_MGR=apt ;;
                    dnf5|rpm-ostree) PKG_MGR=dnf ;;
                    xbps-install) PKG_MGR=xbps ;;
                    *) PKG_MGR="$candidate" ;;
                esac
                if [ "$candidate" = rpm-ostree ]; then immutable=true; fi
                break
            fi
        done
    fi
    case "$PKG_MGR" in
        pacman) PKG_MGR_CMD="pacman -S --needed" ;;
        dnf)
            if [ "$immutable" = true ]; then
                PKG_MGR_CMD="rpm-ostree install"
            elif command -v dnf5 &>/dev/null && ! command -v dnf &>/dev/null; then
                PKG_MGR_CMD="dnf5 install"
            else
                PKG_MGR_CMD="dnf install"
            fi
            ;;
        apt) PKG_MGR_CMD="apt install" ;;
        zypper) PKG_MGR_CMD="zypper install" ;;
        apk) PKG_MGR_CMD="apk add" ;;
        xbps) PKG_MGR_CMD="xbps-install -S" ;;
    esac
}

install_source_kind() {
    if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/pyproject.toml" ] &&
        { [ -d "$SCRIPT_DIR/src/dunamodmanager" ] ||
            grep -q 'name = "dunamodmanager"' "$SCRIPT_DIR/pyproject.toml"; }; then
        if [ ! -e "$SCRIPT_DIR/.git" ] && [ ! -L "$SCRIPT_DIR/.git" ]; then
            echo release
            return
        elif [ ! "$SCRIPT_DIR" -ef "$DEFAULT_INSTALL_DIR" ]; then
            echo checkout
            return
        fi
        echo git
        return
    fi
    echo bootstrap
}

installation_path_is_unlinked() {
    local path="$1"
    while [ -n "$path" ]; do
        [ ! -L "$path" ] || return 1
        path="${path%/*}"
    done
}

print_package_repository_guidance() {
    local package needs_universe=false
    for package in "$@"; do
        case "$package" in
            pipx|libgirepository-2.0-dev|libarchive-tools|libwebkitgtk-6.0-4|gir1.2-webkit-6.0) needs_universe=true ;;
        esac
    done
    if [ "$PKG_MGR" = apt ]; then
        if [[ "$OS_ID_CORPUS" = *" ubuntu "* ]] && [ "$needs_universe" = true ]; then
            info "Ubuntu needs the Universe repository for the suggested packages."
            if ! command -v add-apt-repository &>/dev/null; then
                printf '    apt update\n'
                printf '    apt install software-properties-common\n'
            fi
            printf '    add-apt-repository -y universe\n'
        fi
        info "Refresh package lists before installing dependencies:"
        printf '    apt update\n\n'
    elif [ "$PKG_MGR" = apk ]; then
        info "Enable your release's community repository in /etc/apk/repositories, then refresh package lists:"
        printf '    apk update\n\n'
    fi
}

dependency_packages() {
    case "$PKG_MGR:$1" in
        apt:uv) command -v pipx &>/dev/null || printf 'pipx\n' ;;
        pacman:uv|dnf:uv|zypper:uv|apk:uv|xbps:uv) printf 'uv\n' ;;
        pacman:python_bootstrap) printf 'python\n' ;;
        dnf:python_bootstrap|apt:python_bootstrap|zypper:python_bootstrap|apk:python_bootstrap|xbps:python_bootstrap) printf 'python3\n' ;;
        pacman:git|dnf:git|apt:git|zypper:git|apk:git|xbps:git) printf 'git\n' ;;
        pacman:flock|dnf:flock|apt:flock|zypper:flock|apk:flock|xbps:flock) printf 'util-linux\n' ;;
        pacman:desktop|dnf:desktop|apt:desktop|zypper:desktop|apk:desktop|xbps:desktop) printf 'xdg-utils\n' ;;
        pacman:filetools|dnf:filetools|apt:filetools|zypper:filetools|apk:filetools|xbps:filetools) printf 'coreutils\n' ;;
        pacman:compiler|dnf:compiler|zypper:compiler) printf 'gcc\n' ;;
        apt:compiler) printf 'build-essential\n' ;;
        apk:compiler) printf 'build-base\n' ;;
        xbps:compiler) printf 'base-devel\n' ;;
        pacman:pkgconfig|apk:pkgconfig) printf 'pkgconf\n' ;;
        dnf:pkgconfig) printf 'pkgconf-pkg-config\n' ;;
        apt:pkgconfig|zypper:pkgconfig|xbps:pkgconfig) printf 'pkg-config\n' ;;
        pacman:gi) printf 'glib2 glib2-devel gobject-introspection\n' ;;
        dnf:gi|zypper:gi) printf 'glib2-devel gobject-introspection-devel\n' ;;
        apt:gi) printf 'libgirepository-2.0-dev gobject-introspection\n' ;;
        apk:gi) printf 'glib-dev gobject-introspection-dev\n' ;;
        xbps:gi) printf 'glib-devel gobject-introspection\n' ;;
        pacman:typelib_tools|apt:typelib_tools|apk:typelib_tools|xbps:typelib_tools) printf 'gobject-introspection\n' ;;
        dnf:typelib_tools|zypper:typelib_tools) printf 'gobject-introspection-devel\n' ;;
        pacman:cairo|pacman:cairo_gobject) printf 'cairo\n' ;;
        dnf:cairo|zypper:cairo|zypper:cairo_gobject|xbps:cairo|xbps:cairo_gobject) printf 'cairo-devel\n' ;;
        dnf:cairo_gobject) printf 'cairo-gobject-devel\n' ;;
        apt:cairo|apt:cairo_gobject) printf 'libcairo2-dev\n' ;;
        apk:cairo|apk:cairo_gobject) printf 'cairo-dev\n' ;;
        pacman:gtk4_adw|dnf:gtk4_adw|xbps:gtk4_adw) printf 'gtk4 libadwaita\n' ;;
        apt:gtk4_adw) printf 'libgtk-4-1 libadwaita-1-0 gir1.2-gtk-4.0 gir1.2-adw-1 librsvg2-common\n' ;;
        zypper:gtk4_adw) printf 'libgtk-4-1 libadwaita-1-0 typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1\n' ;;
        apk:gtk4_adw) printf 'gtk4.0 libadwaita\n' ;;
        pacman:webkitgtk) printf 'webkitgtk-6.0\n' ;;
        dnf:webkitgtk) printf 'webkitgtk6.0\n' ;;
        apt:webkitgtk) printf 'libwebkitgtk-6.0-4 gir1.2-webkit-6.0\n' ;;
        zypper:webkitgtk) printf 'typelib-1_0-WebKit-6_0\n' ;;
        apk:webkitgtk) printf 'webkit2gtk-6.0\n' ;;
        pacman:schemas|dnf:schemas|apt:schemas|zypper:schemas|apk:schemas|xbps:schemas) printf 'gsettings-desktop-schemas\n' ;;
        pacman:settings_tools|dnf:settings_tools) printf 'glib2\n' ;;
        apt:settings_tools) printf 'libglib2.0-bin\n' ;;
        zypper:settings_tools) printf 'glib2-tools\n' ;;
        apk:settings_tools|xbps:settings_tools) printf 'glib\n' ;;
        pacman:rar) printf 'libarchive\n' ;;
        dnf:rar|zypper:rar|xbps:rar) printf 'bsdtar\n' ;;
        apt:rar|apk:rar) printf 'libarchive-tools\n' ;;
        pacman:icons|dnf:icons|apt:icons|zypper:icons|apk:icons|xbps:icons) printf 'adwaita-icon-theme\n' ;;
        *) return 1 ;;
    esac
}

print_dependency_installation_steps() {
    local key mapped pkg needs_pipx=false unresolved=false
    local packages=() mapped_packages=() unique_packages=()
    for key in "$@"; do
        if [ "$key" = uv ] && { [ "$PKG_MGR" = apt ] || command -v pipx &>/dev/null; }; then
            needs_pipx=true
            if command -v pipx &>/dev/null; then continue; fi
        fi
        if mapped=$(dependency_packages "$key"); then
            if [ -n "$mapped" ]; then
                read -r -a mapped_packages <<< "$mapped"
                packages+=("${mapped_packages[@]}")
            fi
        else
            unresolved=true
            if [ "$PKG_MGR" = xbps ] && [ "$key" = webkitgtk ]; then
                warn "No verified WebKitGTK 6.0 package mapping is available for Void. WebKitGTK 4.1 cannot replace it; use the AppImage on a compatible glibc system."
            fi
        fi
    done
    if [ ${#packages[@]} -gt 0 ]; then
        while IFS= read -r pkg; do
            [ -n "$pkg" ] && unique_packages+=("$pkg")
        done < <(printf '%s\n' "${packages[@]}" | sort -u)
        info "Run these system-package commands with administrative privileges:"
        print_package_repository_guidance "${unique_packages[@]}"
        printf '    %s %s\n' "$PKG_MGR_CMD" "${unique_packages[*]}"
        if [ "$PKG_MGR_CMD" = 'rpm-ostree install' ]; then
            info "Reboot into the new deployment before running the user commands below."
        fi
        echo
    fi
    if [ "$needs_pipx" = true ]; then
        info "Then install uv as your normal desktop user and add pipx's binary directory to this terminal's PATH:"
        printf '%s\n' '    pipx install uv' "    export PATH=\"\$(pipx environment --value PIPX_BIN_DIR):\$PATH\""
        echo
    fi
    if [ "$unresolved" = true ]; then
        warn "Some listed prerequisites have no verified package mapping for this system. Install them from your distribution or use a compatible AppImage; commands for other distributions are not applicable."
        if [[ " $* " = *" uv "* ]] && [ "$needs_pipx" != true ]; then
            info "uv installation methods: https://docs.astral.sh/uv/getting-started/installation/"
        fi
    fi
    if [[ "$OS_ID_CORPUS" = *" steamos "* ]]; then
        info "SteamOS has a read-only system partition and strips C headers (/usr/include) and pkg-config files (/usr/lib/pkgconfig) from pre-installed packages."
        info "The AppImage avoids changing the base system. To install natively on SteamOS, enable developer mode and restore stripped development files first:"
        printf '    steamos-devmode enable\n'
        printf '    steamos-unminimize --dev\n'
        echo
    fi
}

typelib_available() {
    if command -v g-ir-inspect &>/dev/null; then
        g-ir-inspect "$1" --version="$2" --print-shlibs &>/dev/null
    elif command -v gi-inspect-typelib &>/dev/null; then
        gi-inspect-typelib "$1" --typelib-version="$2" --print-shlibs &>/dev/null
    else
        return 1
    fi
}

# ------------------------------------------------------------------------------
# 2. System Dependencies Pre-flight Check
# ------------------------------------------------------------------------------
check_system_dependencies() {
    info "Checking system prerequisites..."
    detect_os_pkg_manager

    local missing_items=()
    local missing_keys=()
    local optional_keys=()

    if [ "$(install_source_kind)" = bootstrap ] &&
        { ! command -v python3 &>/dev/null || ! python3 -I -c 'import tomllib' &>/dev/null; }; then
        missing_items+=("System Python 3.11 or newer with tomllib (for the release downloader)")
        missing_keys+=("python_bootstrap")
    fi
    # uv supplies a private Python 3.14, including on Ubuntu 24.04.
    if ! command -v uv &>/dev/null; then
        missing_items+=("uv (https://docs.astral.sh/uv/getting-started/installation/)")
        missing_keys+=("uv")
    fi
    if ! command -v cc &>/dev/null; then
        missing_items+=("C compiler (for Python 3.14 GI/Cairo extensions)")
        missing_keys+=("compiler")
    fi
    if ! command -v pkg-config &>/dev/null; then
        missing_items+=("pkg-config")
        missing_keys+=("pkgconfig")
    fi
    if ! pkg-config --atleast-version=2.80 girepository-2.0 2>/dev/null; then
        missing_items+=("GIRepository 2.0 development files (GLib >= 2.80)")
        missing_keys+=("gi")
    fi
    if ! pkg-config --exists cairo 2>/dev/null; then
        missing_items+=("Cairo development files")
        missing_keys+=("cairo")
    fi
    if ! pkg-config --exists cairo-gobject 2>/dev/null; then
        missing_items+=("Cairo GObject development files (cairo-gobject)")
        missing_keys+=("cairo_gobject")
    fi
    if ! command -v g-ir-inspect &>/dev/null && ! command -v gi-inspect-typelib &>/dev/null; then
        missing_items+=("GObject introspection tools (g-ir-inspect or gi-inspect-typelib)")
        missing_keys+=("typelib_tools")
    fi
    if ! typelib_available Gtk 4.0 || ! typelib_available Adw 1; then
        missing_items+=("GTK 4 and Libadwaita 1 introspection typelibs")
        missing_keys+=("gtk4_adw")
    fi
    if ! typelib_available WebKit 6.0; then
        missing_items+=("WebKitGTK 6.0 introspection typelib")
        missing_keys+=("webkitgtk")
    fi

    if [ "$(install_source_kind)" = git ] && ! command -v git &>/dev/null; then
        missing_items+=("Git (required for Git-based installation)")
        missing_keys+=("git")
    fi

    if ! command -v flock &>/dev/null; then
        missing_items+=("Installation locking (flock / util-linux)")
        missing_keys+=("flock")
    fi
    if ! command -v xdg-mime &>/dev/null; then
        missing_items+=("Desktop protocol integration (xdg-mime / xdg-utils)")
        missing_keys+=("desktop")
    fi
    if ! cp --version 2>/dev/null | grep -F 'GNU coreutils' >/dev/null; then
        missing_items+=("GNU file utilities (coreutils, required for managed installation and rollback)")
        missing_keys+=("filetools")
    fi

    # Check desktop schema compilation & themes support
    if ! command -v gsettings &>/dev/null; then
        missing_items+=("GSettings command-line tools (gsettings)")
        missing_keys+=("settings_tools")
    fi
    if ! command -v gsettings &>/dev/null || ! gsettings list-schemas 2>/dev/null | grep -x 'org.gnome.desktop.interface' >/dev/null; then
        missing_items+=("Desktop GSettings schemas (gsettings-desktop-schemas)")
        missing_keys+=("schemas")
    fi

    # Optional tools check (RAR archive extraction)
    if ! command -v unrar &>/dev/null && ! command -v bsdtar &>/dev/null; then
        warn "Optional: Neither 'unrar' nor 'bsdtar' was found. RAR archive extraction will be unavailable."
        optional_keys+=("rar")
    fi

    # Soft requirement: Icon theme (adwaita-icon-theme for minimal / WM desktops)
    if [ ! -d "/usr/share/icons/Adwaita" ] && [ ! -d "${XDG_DATA_HOME:-${HOME}/.local/share}/icons/Adwaita" ]; then
        warn "Notice: 'adwaita-icon-theme' was not found. Some symbolic UI icons may show placeholder symbols."
        optional_keys+=("icons")
    fi

    if [ ${#missing_items[@]} -gt 0 ]; then
        echo
        error "Missing required system dependencies:"
        for item in "${missing_items[@]}"; do
            printf "  ${RED}•${RESET} %s\n" "${item}"
        done
        echo

        if [ ${#optional_keys[@]} -gt 0 ]; then
            info "The system-package command also includes the optional RAR/icon packages noted above."
        fi
        print_dependency_installation_steps "${missing_keys[@]}" "${optional_keys[@]}"
        if [[ " ${missing_keys[*]} " = *" gi "* ]]; then
            info "If your distribution does not provide GIRepository 2.0 (GLib >= 2.80), use the AppImage or a newer distribution release."
        fi
        if [[ " ${missing_keys[*]} " = *" python_bootstrap "* ]]; then
            info "If your release has an older system Python, use a newer distribution release or the AppImage."
        fi
        info "After resolving the listed prerequisites, rerun ./install.sh as your normal desktop user."
        echo
        exit 1
    fi

    if [ ${#optional_keys[@]} -gt 0 ]; then
        info "Optional packages can be installed with:"
        print_dependency_installation_steps "${optional_keys[@]}"
    fi
    success "All required system libraries are available."
}

# ------------------------------------------------------------------------------
# 3. Choose and Prepare the Installation Source
# ------------------------------------------------------------------------------
stage_release() {
    local member unsafe
    local members=()
    # Copy release payloads only. The extraction directory can also contain
    # unrelated downloads, an old environment, or another installation.
    for member in src share scripts docs install.sh uninstall.sh pyproject.toml uv.lock \
        README.md LICENSE THIRD_PARTY_LICENSES.md CHANGELOG.md; do
        if [ -e "$SCRIPT_DIR/$member" ] || [ -L "$SCRIPT_DIR/$member" ]; then
            members+=("$SCRIPT_DIR/$member")
        fi
    done
    unsafe=$(find "${members[@]}" ! -type f ! -type d -print -quit)
    if [ -n "$unsafe" ]; then
        error "Unexpected linked or special file in release: $unsafe"
        exit 1
    fi
    cp -a -- "${members[@]}" "$INSTALL_CANDIDATE"
}

# Build managed updates at their final path while retaining a rollback copy.
determine_source_directory() {
    local source_kind install_parent
    source_kind=$(install_source_kind)
    if [ "$source_kind" = bootstrap ]; then
        error "The local installer needs a Duna Mod Manager checkout or an extracted release."
        exit 1
    fi
    if [ "$source_kind" != checkout ] && ! installation_path_is_unlinked "$DEFAULT_INSTALL_DIR"; then
        error "Refusing to install through a symlink: $DEFAULT_INSTALL_DIR"
        exit 1
    fi
    if [ "$source_kind" = checkout ]; then
        SRC_DIR="$SCRIPT_DIR"
        info "Running from existing local repository directory: ${SRC_DIR}"
        return
    fi

    install_parent=$(dirname -- "$DEFAULT_INSTALL_DIR")
    mkdir -p -- "$install_parent"
    DEFAULT_INSTALL_DIR="$(cd -- "$install_parent" && pwd -P)/app"
    SRC_DIR="$DEFAULT_INSTALL_DIR"
    if [ -e "$SRC_DIR" ] || [ -L "$SRC_DIR" ]; then
        if [ -L "$SRC_DIR" ] ||
            [ ! -f "$SRC_DIR/.dmm_install_marker" ] || [ -L "$SRC_DIR/.dmm_install_marker" ] ||
            [ "$(cat "$SRC_DIR/.dmm_install_marker" 2>/dev/null || true)" != "dunamodmanager-install-v1" ]; then
            error "Refusing to replace an unowned installation path: $SRC_DIR"
            exit 1
        fi
    fi

    if [ "$source_kind" = release ] && [ "$SCRIPT_DIR" = "$SRC_DIR" ]; then
        info "Reinstalling managed release at: $SRC_DIR"
        return
    fi

    if [ "$source_kind" = git ]; then
        if [ ! -d "$SRC_DIR/.git" ] || [ -L "$SRC_DIR/.git" ]; then
            error "The managed checkout is missing or changed. Rerun its local installer or use the release installer."
            exit 1
        fi
        local changes
        changes=$(git -C "$SRC_DIR" status --porcelain --untracked-files=normal)
        if [ -n "$changes" ] && [ "$changes" != '?? .dmm_install_marker' ]; then
            error "Local changes exist at $SRC_DIR. Preserve or commit them before updating."
            exit 1
        fi
    elif [ -e "$SRC_DIR/.git" ] || [ -L "$SRC_DIR/.git" ]; then
        error "A managed Git checkout exists at: $SRC_DIR"
        error "Run its local install.sh to keep using Git. To switch to a release tarball, uninstall with --keep-data first."
        exit 1
    fi

    INSTALL_CANDIDATE=$(mktemp -d "${SRC_DIR}.candidate.XXXXXX")
    if [ "$source_kind" = release ]; then
        stage_release
    else
        # Prepare the replacement without modifying the installed checkout.
        git clone --no-hardlinks "$SRC_DIR" "$INSTALL_CANDIDATE"
        git -C "$INSTALL_CANDIDATE" remote set-url origin "$REPO_URL"
        if git -C "$SRC_DIR" symbolic-ref -q HEAD >/dev/null; then
            git -C "$INSTALL_CANDIDATE" pull --ff-only
        else
            # Cloning can attach HEAD to a branch that shares the release commit.
            local release_commit
            release_commit=$(git -C "$SRC_DIR" rev-parse --verify HEAD)
            if ! git -C "$INSTALL_CANDIDATE" describe --exact-match --tags "$release_commit" >/dev/null 2>&1; then
                error "Cannot reinstall a detached checkout without a release tag: $SRC_DIR"
                exit 1
            fi
            git -C "$INSTALL_CANDIDATE" checkout --detach "$release_commit"
        fi
    fi
    if [ -d "$SRC_DIR" ]; then
        INSTALL_BACKUP=$(mktemp -d "${SRC_DIR}.backup.XXXXXX")
        rmdir "$INSTALL_BACKUP"
        mv -T -- "$SRC_DIR" "$INSTALL_BACKUP"
    fi
    INSTALL_REPLACED=true
    mv -T -- "$INSTALL_CANDIDATE" "$SRC_DIR"
    INSTALL_CANDIDATE=""
}

# ------------------------------------------------------------------------------
# 4. Virtual Environment & Package Tool Setup
# ------------------------------------------------------------------------------
setup_python_environment() {
    VENV_DIR="${SRC_DIR}/.venv"
    VENV_PYTHON="${VENV_DIR}/bin/python"

    info "Installing Python 3.14 and locked dependencies into ${VENV_DIR}..."
    # Explicit installation also works with Fedora uv's manual-download policy.
    # Keep Python out of ~/.local/bin so it does not change shell interpreters.
    uv python install --no-bin 3.14
    if [ "$SRC_DIR" = "${DEFAULT_INSTALL_DIR:-}" ] && [ ! -e "$SRC_DIR/.git" ]; then
        # Editable builds include the wiki. Prune only our own cache.
        export UV_CACHE_DIR="$XDG_CACHE_HOME/dunamodmanager/uv"
    fi
    UV_PROJECT_ENVIRONMENT="$VENV_DIR" uv sync \
        --frozen --no-dev --compile-bytecode --python 3.14 --project "$SRC_DIR"
    if [ "$SRC_DIR" = "${DEFAULT_INSTALL_DIR:-}" ] && [ ! -e "$SRC_DIR/.git" ]; then
        uv cache prune || warn "Could not prune the DMM package cache."
    fi

    if ! "${VENV_PYTHON}" -c "import sys, gi; assert sys.version_info[:2] == (3, 14); assert gi.version_info >= (3, 58, 2)" &>/dev/null; then
        error "The private environment requires Python 3.14 and PyGObject >= 3.58.2."
        exit 1
    fi
    if ! "${VENV_PYTHON}" -c "import cairo; import gi; gi.require_foreign('cairo')" &>/dev/null; then
        error "The private environment cannot load Cairo and PyGObject Cairo integration."
        exit 1
    fi
    if ! "${VENV_PYTHON}" -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1'); gi.require_version('WebKit', '6.0'); from gi.repository import Gtk, Adw, WebKit" &>/dev/null; then
        error "The private environment cannot load GTK 4, Libadwaita 1, and WebKitGTK 6.0."
        exit 1
    fi

    success "Python environment prepared successfully."
}

# ------------------------------------------------------------------------------
# 5. Desktop Integration & Protocol Handler
# ------------------------------------------------------------------------------
INSTALL_BACKUP=""
INSTALL_CANDIDATE=""
INSTALL_REPLACED=false
INTEGRATION_BACKUP=""
INTEGRATION_TOUCHED=false
INSTALL_COMMITTED=false
SAVED_PATHS=()
SAVED_HANDLERS=()
INSTALL_TEMP_FILES=()
LOCAL_VENV_BACKUP=""
LOCAL_VENV_SAVED=false
LOCAL_VENV_CREATED=false

snapshot_desktop_integration() {
    INTEGRATION_BACKUP=$(mktemp -d)
    if command -v xdg-mime &>/dev/null; then
        SAVED_HANDLERS+=("$(xdg-mime query default x-scheme-handler/nxm 2>/dev/null || true)")
        SAVED_HANDLERS+=("$(xdg-mime query default x-scheme-handler/ror2mm 2>/dev/null || true)")
    fi
    local path resolved
    local paths=(
        "$DESKTOP_DIR/com.github.dunarand.dunamodmanager.desktop"
        "$ICONS_DIR/com.github.dunarand.dunamodmanager.svg"
        "$XDG_DATA_HOME/dbus-1/services/com.github.dunarand.dunamodmanager.service"
        "$XDG_DATA_HOME/dunamodmanager/.install_location"
        "$XDG_DATA_HOME/dunamodmanager/.prev_nxm_handler"
        "$XDG_DATA_HOME/dunamodmanager/.prev_ror2mm_handler"
        "$BIN_DIR/dmm" "$BIN_DIR/dunamodmanager"
        "$XDG_CONFIG_HOME/mimeapps.list" "$DESKTOP_DIR/mimeapps.list"
    )
    # Snapshot MIME referents too: xdg-mime may write through those links.
    # Other artifacts are atomically replaced, so their referents stay untouched.
    for path in "${paths[@]}"; do
        if [ -d "$path" ]; then
            error "Expected a file, found a directory: $path"
            exit 1
        fi
        if [ -L "$path" ] && { [ "$path" = "$XDG_CONFIG_HOME/mimeapps.list" ] || [ "$path" = "$DESKTOP_DIR/mimeapps.list" ]; }; then
            resolved=$("$VENV_PYTHON" -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve())' "$path")
            if [ -e "$resolved" ]; then
                cp -a -- "$resolved" "$INTEGRATION_BACKUP/${#SAVED_PATHS[@]}"
                SAVED_PATHS+=("$resolved")
            fi
        fi
        if [ -e "$path" ] || [ -L "$path" ]; then
            cp -a -- "$path" "$INTEGRATION_BACKUP/${#SAVED_PATHS[@]}"
        fi
        SAVED_PATHS+=("$path")
    done
}

finish_installation() {
    local status=$?
    trap - EXIT INT TERM
    if [ "$INSTALL_COMMITTED" != true ]; then
        local index path recovery_failed=false
        if [ "$INTEGRATION_TOUCHED" = true ]; then
            local schemes=(nxm ror2mm)
            for ((index=0; index<${#SAVED_HANDLERS[@]}; index++)); do
                if [ -n "${SAVED_HANDLERS[index]}" ]; then
                    xdg-mime default "${SAVED_HANDLERS[index]}" "x-scheme-handler/${schemes[index]}" || recovery_failed=true
                fi
            done
            for ((index=${#SAVED_PATHS[@]}-1; index>=0; index--)); do
                path=${SAVED_PATHS[index]}
                rm -f -- "$path" || recovery_failed=true
                if [ -e "$INTEGRATION_BACKUP/$index" ] || [ -L "$INTEGRATION_BACKUP/$index" ]; then
                    cp -a -- "$INTEGRATION_BACKUP/$index" "$path" || recovery_failed=true
                fi
            done
            reload_dbus_session_config
        fi
        if [ "$LOCAL_VENV_SAVED" = true ]; then
            if rm -rf -- "$SRC_DIR/.venv"; then
                mv -- "$LOCAL_VENV_BACKUP/environment" "$SRC_DIR/.venv" || recovery_failed=true
            else
                recovery_failed=true
            fi
        elif [ "$LOCAL_VENV_CREATED" = true ]; then
            rm -rf -- "$SRC_DIR/.venv" || recovery_failed=true
        fi
        if [ "$INSTALL_REPLACED" = true ] || [ -n "$INSTALL_BACKUP" ]; then
            if ! installation_path_is_unlinked "$DEFAULT_INSTALL_DIR"; then
                recovery_failed=true
            else
                # A candidate still at its staging path means the final rename failed.
                if [ "$INSTALL_REPLACED" = true ] && { [ -z "$INSTALL_CANDIDATE" ] || [ ! -d "$INSTALL_CANDIDATE" ]; }; then
                    rm -rf -- "$DEFAULT_INSTALL_DIR" || recovery_failed=true
                fi
                if [ -n "$INSTALL_BACKUP" ] && [ -d "$INSTALL_BACKUP" ]; then
                    if [ -e "$DEFAULT_INSTALL_DIR" ] || [ -L "$DEFAULT_INSTALL_DIR" ]; then
                        recovery_failed=true
                    else
                        mv -T -- "$INSTALL_BACKUP" "$DEFAULT_INSTALL_DIR" || recovery_failed=true
                    fi
                fi
            fi
        fi
        if [ "$recovery_failed" = true ]; then
            error "Rollback needs manual recovery. Backups: $INSTALL_BACKUP $INTEGRATION_BACKUP $LOCAL_VENV_BACKUP"
            exit 1
        fi
        error "Installation failed; previous application and desktop files were restored."
    elif [ -n "$INSTALL_BACKUP" ]; then
        # Retain user files in the previous tree, including ignored files,
        # stashes, and extra refs in a Git installation.
        info "Previous installation retained for recovery: $INSTALL_BACKUP"
        if [ ! -e "$SRC_DIR/.git" ]; then
            "$VENV_PYTHON" -I "$SRC_DIR/src/dunamodmanager/core/services/release_backups.py" \
                "$INSTALL_BACKUP" || warn "Could not rotate older application backups."
        fi
    fi
    local temporary
    for temporary in "${INSTALL_TEMP_FILES[@]}"; do
        rm -f -- "$temporary" || warn "Could not remove temporary file: $temporary"
    done
    [ -z "$LOCAL_VENV_BACKUP" ] || rm -rf -- "$LOCAL_VENV_BACKUP"
    [ -z "$INSTALL_CANDIDATE" ] || rm -rf -- "$INSTALL_CANDIDATE"
    [ -z "$INTEGRATION_BACKUP" ] || rm -rf -- "$INTEGRATION_BACKUP"
    exit "$status"
}

install_desktop_integration() {
    # Personal AppImages and external managers may use the same desktop ID.
    local desktop_entry="${DESKTOP_DIR}/com.github.dunarand.dunamodmanager.desktop"
    if [ -L "$desktop_entry" ] || { [ -e "$desktop_entry" ] &&
        { [ ! -f "$desktop_entry" ] || ! grep -Eq '^Exec=.* -m dunamodmanager\.cli([[:space:]]|$)' "$desktop_entry"; }; }; then
        error "An independent desktop entry already exists at $desktop_entry. Remove it through its manager or move it aside before installing."
        exit 1
    fi
    INTEGRATION_TOUCHED=true
    info "Configuring desktop integration and Nexus/Thunderstore protocol handlers..."

    mkdir -p "${DESKTOP_DIR}"
    mkdir -p "${ICONS_DIR}"
    mkdir -p "${BIN_DIR}"
    local dbus_dir="${XDG_DATA_HOME}/dbus-1/services"
    mkdir -p "${dbus_dir}"

    # Verify desktop template files exist before proceeding (Fix #15)
    local main_template="${SRC_DIR}/share/com.github.dunarand.dunamodmanager.desktop.in"

    if [ ! -f "${main_template}" ]; then
        error "Desktop entry template file is missing from ${SRC_DIR}/share/."
        exit 1
    fi

    # Install the application icon used by the desktop entry.
    local icon_src="${SRC_DIR}/share/icons/hicolor/scalable/apps/com.github.dunarand.dunamodmanager.svg"
    if [ -f "${icon_src}" ]; then
        local temporary_icon
        temporary_icon=$(mktemp "${ICONS_DIR}/.dmm-icon.XXXXXX")
        INSTALL_TEMP_FILES+=("$temporary_icon")
        cp "${icon_src}" "$temporary_icon"
        mv -f -- "$temporary_icon" "${ICONS_DIR}/com.github.dunarand.dunamodmanager.svg"
    fi

    mkdir -p "${XDG_DATA_HOME}/dunamodmanager"
    local previous_nxm="" previous_ror2mm=""
    if command -v xdg-mime &>/dev/null; then
        previous_nxm=$(xdg-mime query default x-scheme-handler/nxm 2>/dev/null || true)
        previous_ror2mm=$(xdg-mime query default x-scheme-handler/ror2mm 2>/dev/null || true)
    fi

    # Apply format-specific escaping, then flush and replace each file atomically.
    "$VENV_PYTHON" - "$SRC_DIR" "$VENV_PYTHON" "$DESKTOP_DIR" "$dbus_dir" "$XDG_DATA_HOME/dunamodmanager" "$DEFAULT_INSTALL_DIR" "$previous_nxm" "$previous_ror2mm" <<'PYTHON'
import os
import sys
import tempfile
from pathlib import Path

source, interpreter, desktop, dbus, data, default = map(Path, sys.argv[1:7])

def atomic_write(path, text):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = stream.name
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)

def quoted_argument(value):
    value = str(value)
    # xdg-open's generic launcher treats unnecessary quotes as literal characters.
    if value and all(char.isascii() and (char.isalnum() or char in "/._-") for char in value):
        return value
    return '"' + ''.join('\\' + char if char in '\\"`$' else char for char in str(value)) + '"'

def keyfile_string(value):
    return str(value).replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')

for scheme, handler in zip(("nxm", "ror2mm"), sys.argv[7:]):
    backup = data / f".prev_{scheme}_handler"
    if handler and handler != "com.github.dunarand.dunamodmanager.desktop" and not backup.exists():
        atomic_write(backup, handler)

entry = (source / "share/com.github.dunarand.dunamodmanager.desktop.in").read_text()
entry = entry.replace("@VENV_PYTHON@", keyfile_string(quoted_argument(str(interpreter).replace('%', '%%'))))
entry = entry.replace("@PROJECT_DIR@", keyfile_string(source))
atomic_write(desktop / "com.github.dunarand.dunamodmanager.desktop", entry)
service = source / "share/dbus-1/services/com.github.dunarand.dunamodmanager.service.in"
if service.is_file():
    atomic_write(dbus / "com.github.dunarand.dunamodmanager.service", service.read_text().replace("@VENV_PYTHON@", quoted_argument(interpreter)))
atomic_write(data / ".install_location", str(source) + "\n")
if source == default:
    atomic_write(source / ".dmm_install_marker", "dunamodmanager-install-v1\n")
PYTHON

    # Register default x-scheme-handler/nxm and x-scheme-handler/ror2mm
    if command -v xdg-mime &>/dev/null; then
        xdg-mime default com.github.dunarand.dunamodmanager.desktop x-scheme-handler/nxm
        xdg-mime default com.github.dunarand.dunamodmanager.desktop x-scheme-handler/ror2mm
    fi

    # Update desktop database
    if command -v update-desktop-database &>/dev/null; then
        update-desktop-database "${DESKTOP_DIR}" &>/dev/null || true
    fi

    reload_dbus_session_config

    # Install CLI launcher with explicit ownership signature (Fix #16)
    local target_bin="${BIN_DIR}/dmm"
    if { [ -e "$target_bin" ] || [ -L "$target_bin" ]; } && { [ -L "$target_bin" ] || ! grep -qx '# DMM_MANAGED_LAUNCHER v1' "$target_bin" 2>/dev/null; }; then
        warn "Warning: An unrelated binary '${target_bin}' already exists."
        local overwrite_bin=false
        if [ "$NON_INTERACTIVE" = true ]; then
            overwrite_bin=false
        else
            local resp=""
            prompt_read "Overwrite '${target_bin}' with Duna Mod Manager launcher? [y/N]: " resp
            if [[ "${resp:-}" =~ ^[yY]([eE][sS])?$ ]]; then
                overwrite_bin=true
            fi
        fi
        if [ "$overwrite_bin" = false ]; then
            warn "Skipping installation of ${target_bin}."
            return 0
        fi
    fi

    local quoted_py
    quoted_py=$(printf '%q' "${VENV_PYTHON}")
    local tmp_bin
    tmp_bin=$(mktemp "${target_bin}.XXXXXX")
    INSTALL_TEMP_FILES+=("$tmp_bin")
    cat <<EOF > "${tmp_bin}"
#!/usr/bin/env bash
# DMM_MANAGED_LAUNCHER v1
exec ${quoted_py} -m dunamodmanager.cli "\$@"
EOF
    chmod +x "${tmp_bin}"
    mv -f "${tmp_bin}" "${target_bin}"

    # Symlink canonical binary name
    local canonical="${BIN_DIR}/dunamodmanager"
    if [ -L "$canonical" ] && [ "$(readlink "$canonical")" = "dmm" ]; then
        : # Already points to our launcher.
    elif [ -e "$canonical" ] || [ -L "$canonical" ]; then
        warn "Preserving unrelated launcher: $canonical"
    else
        ln -s "dmm" "$canonical"
    fi

    success "Desktop integration installed."
}

reload_dbus_session_config() {
    # dbus-broker does not watch newly created user service directories until reloaded.
    if command -v busctl &>/dev/null &&
        busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus ReloadConfig &>/dev/null; then
        return 0
    fi
    if command -v gdbus &>/dev/null &&
        gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.ReloadConfig &>/dev/null; then
        return 0
    fi
    if command -v dbus-send &>/dev/null &&
        dbus-send --session --print-reply --dest=org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus.ReloadConfig &>/dev/null; then
        return 0
    fi
    return 0
}

install_icon_aliases() {
    local icon="com.github.dunarand.dunamodmanager.svg"
    local name alias owner
    [ -f "$ICONS_DIR/$icon" ] || return 0
    for name in dunamodmanager.svg dmm.svg; do
        alias="$ICONS_DIR/$name"
        owner="$ICONS_DIR/.$icon.$name"
        if [ -e "$alias" ] || [ -L "$alias" ]; then
            continue
        fi
        # Keep a second name for the symlink inode as proof of ownership.
        # Publish the witness first so interruption never leaves an untracked alias.
        if [ ! -L "$owner" ] && ! ln -sT -- "$icon" "$owner"; then
            warn "Could not record icon alias ownership: $alias"
            continue
        fi
        if [ "$(readlink -- "$owner")" != "$icon" ] || ! ln -PT -- "$owner" "$alias"; then
            warn "Could not install icon alias: $alias"
        fi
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

# ------------------------------------------------------------------------------
# Execution Flow
# ------------------------------------------------------------------------------
bootstrap_release() (
    # Report the downloader and application prerequisites together, before any
    # download or installation mutation, rather than failing one at a time.
    check_system_dependencies

    local temporary source
    if ! temporary=$(mktemp -d -- "${TMPDIR:-/tmp}/dmm-release.XXXXXX"); then
        error "Could not create a temporary download directory. Check TMPDIR and free disk space."
        exit 1
    fi
    trap 'rm -rf -- "$temporary"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    # A piped installer must work before the app or its dependencies are present.
    source=$(python3 -I - "$temporary" "${RELEASE_CHANNEL:-stable}" "$RELEASE_TAG" <<'PYTHON'
import hashlib
import http.client
import json
import re
import shutil
import sys
import tarfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

repository = "dunarand/dunamodmanager"
api = f"https://api.github.com/repos/{repository}/releases"
releases = f"https://github.com/{repository}/releases"
tag_pattern = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
metadata_limit = 1024 * 1024
digest_limit = 64 * 1024
download_limit = 128 * 1024 * 1024
# Match the archive quotas used by the installed updater.
archive_size_limit = 5 * 1024 * 1024 * 1024
archive_file_limit = 50000


class ReleaseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (
            not req.full_url.startswith(f"{releases}/download/")
            or target.scheme != "https"
            or target.netloc not in {
                "release-assets.githubusercontent.com",
                "objects.githubusercontent.com",
            }
        ):
            fp.close()
            raise ValueError(f"Unexpected redirect while downloading {urlsplit(req.full_url).path}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


opener = urllib.request.build_opener(ReleaseRedirects())


def open_url(url):
    headers = {"User-Agent": "DunaModManager-Installer"}
    if url.startswith(api):
        headers["Accept"] = "application/vnd.github.v3+json"
    return opener.open(urllib.request.Request(url, headers=headers), timeout=30)


def read_metadata(url, limit):
    with open_url(url) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Release metadata exceeds its size limit: {urlsplit(url).path}")
    return data


def published_version(entry):
    if not isinstance(entry, dict) or entry.get("draft") is not False:
        return None
    tag = entry.get("tag_name")
    published = entry.get("published_at")
    if not isinstance(tag, str) or not isinstance(published, str) or not published:
        return None
    match = tag_pattern.fullmatch(tag)
    if match:
        return tuple(map(int, match.groups()))
    return None


def select_release(channel, tag):
    if tag or channel == "stable":
        endpoint = f"tags/{tag}" if tag else "latest"
        try:
            entry = json.loads(read_metadata(f"{api}/{endpoint}", metadata_limit))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            message = (
                f"No published release found for {tag}. Check the tag."
                if tag else
                "No stable release is available. Use --channel preview to include prereleases."
            )
            raise ValueError(message) from exc
        if (
            published_version(entry) is None
            or (tag and entry["tag_name"] != tag)
            or (not tag and entry.get("prerelease") is not False)
        ):
            raise ValueError("GitHub did not return a matching published release.")
        return entry

    # Alpha and beta installations share the preview policy with the updater.
    # GitHub's release listing can be in a different order from version order.
    latest_version = None
    latest_entry = None
    page_size = 10
    page = 1
    while True:
        entries = json.loads(
            read_metadata(f"{api}?per_page={page_size}&page={page}", metadata_limit)
        )
        if not isinstance(entries, list):
            raise ValueError("Expected a list of releases from GitHub.")
        for entry in entries:
            version = published_version(entry)
            if version is not None and (latest_version is None or version > latest_version):
                latest_version = version
                latest_entry = entry
        if len(entries) < page_size:
            break
        page += 1
    if latest_entry is None:
        raise ValueError("No published release is available on the preview channel.")
    return latest_entry


def asset_url(entry, name):
    assets = entry.get("assets")
    if not isinstance(assets, list):
        raise ValueError("Expected a list of release assets from GitHub.")
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == name]
    if not matches:
        return None
    expected = f"{releases}/download/{entry['tag_name']}/{name}"
    if len(matches) != 1 or matches[0].get("browser_download_url") != expected:
        raise ValueError(f"Unexpected download URL or duplicate asset for {name}.")
    return expected


def release_digest(entry, name, url):
    if checksum_url := asset_url(entry, f"{name}.sha256"):
        checksum = read_metadata(checksum_url, digest_limit).decode("ascii").rstrip("\n")
        digest, _, filename = checksum.partition("  ")
        if filename != name:
            raise ValueError(f"Published checksum does not name {name}.")
    elif manifest_url := asset_url(entry, "release-manifest.json"):
        manifest = json.loads(read_metadata(manifest_url, digest_limit))
        tag = entry["tag_name"]
        expected = {"version": tag[1:], "tag": tag, "tarball_name": name, "tarball_url": url}
        if not isinstance(manifest, dict) or any(
            manifest.get(key) != value for key, value in expected.items()
        ):
            raise ValueError(f"Release manifest does not match {name}.")
        digest = manifest.get("sha256")
    else:
        raise ValueError(f"No published checksum or release manifest found for {name}.")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
        raise ValueError(f"Invalid published SHA-256 for {name}.")
    return digest.lower()


def download_package(url, package, expected_digest):
    digest = hashlib.sha256()
    with open_url(url) as response, package.open("xb") as output:
        while chunk := response.read(256 * 1024):
            if output.tell() + len(chunk) > download_limit:
                raise ValueError(f"Download exceeds the size limit: {package.name}.")
            output.write(chunk)
            digest.update(chunk)
    if digest.hexdigest() != expected_digest:
        raise ValueError(f"SHA-256 verification failed for {package.name}. Retry the download.")


def unpack_package(package, root, tag):
    prefix = package.name.removesuffix(".tar.gz")
    total_size = 0
    members = set()
    with tarfile.open(package, "r:gz") as archive:
        for member in archive:
            path = Path(member.name)
            target = root / path
            total_size += member.size
            if (
                path.parts[:1] != (prefix,)
                or ".." in path.parts
                or "\\" in member.name
                or "\x00" in member.name
                or PureWindowsPath(member.name).drive
                or {".git", ".venv", ".dmm_install_marker"}.intersection(path.parts)
                or (not member.isdir() and member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE))
                or member.size < 0
                or not target.resolve().is_relative_to(root)
                or path in members
            ):
                raise ValueError(f"Unsafe member in release archive: {member.name!r}.")
            if len(members) >= archive_file_limit or total_size > archive_size_limit:
                raise ValueError(f"Release archive exceeds its extraction limits: {package.name}.")

            members.add(path)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                if member.mode & 0o111:
                    target.chmod(0o755)

    source = root / prefix
    required = (
        "install.sh", "uninstall.sh", "scripts/uninstall_data.py", "pyproject.toml",
        "share/com.github.dunarand.dunamodmanager.desktop.in",
    )
    if not all((source / name).is_file() for name in required) or not (
        source / "src/dunamodmanager"
    ).is_dir():
        raise ValueError(f"{package.name} is missing required installation files.")
    with (source / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream).get("project")
    if (
        not isinstance(project, dict)
        or project.get("name") != "dunamodmanager"
        or project.get("version") != tag[1:]
    ):
        raise ValueError(f"The packaged project name or version does not match {tag}.")
    return source


try:
    temporary, channel, exact_tag = sys.argv[1:]
    root = Path(temporary).resolve()
    print(f"Checking GitHub for {exact_tag or f'the latest {channel} release'}...", file=sys.stderr)
    entry = select_release(channel, exact_tag)
    tag = entry["tag_name"]
    name = f"dunamodmanager-{tag}.tar.gz"
    url = asset_url(entry, name)
    if not url:
        raise ValueError(f"{tag} has no published {name} asset. Choose another tag.")
    expected_digest = release_digest(entry, name, url)
    print(f"Downloading and verifying {name}...", file=sys.stderr)
    package = root / name
    download_package(url, package, expected_digest)
    print(unpack_package(package, root, tag))
except (OSError, EOFError, ValueError, tarfile.TarError, http.client.HTTPException) as exc:
    sys.exit(f"Could not prepare the Duna Mod Manager release: {exc}\nRelease downloads: {releases}")
PYTHON
)

    local args=()
    if [ "$NON_INTERACTIVE" = true ]; then
        args=(--yes)
    fi
    bash "$source/install.sh" "${args[@]}"
)

main() {
    if [ "$(install_source_kind)" = bootstrap ]; then
        bootstrap_release
        return
    fi
    if [ -n "$RELEASE_CHANNEL" ] || [ -n "$RELEASE_TAG" ]; then
        error "Use --channel or --tag when running the standalone release installer."
        exit 1
    fi

    printf "%s\n" "${BOLD}====================================================${RESET}"
    printf "%s\n" "${BOLD}          Duna Mod Manager Installer               ${RESET}"
    printf "%s\n" "${BOLD}====================================================${RESET}"
    echo

    check_system_dependencies
    acquire_installation_lock
    trap finish_installation EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    determine_source_directory
    if [ "$INSTALL_REPLACED" != true ]; then
        if [ -d "$SRC_DIR/.venv" ] && [ ! -L "$SRC_DIR/.venv" ]; then
            LOCAL_VENV_BACKUP=$(mktemp -d "$SRC_DIR/.venv-backup.XXXXXX")
            cp -a --reflink=auto -- "$SRC_DIR/.venv" "$LOCAL_VENV_BACKUP/environment"
            LOCAL_VENV_SAVED=true
        elif [ -e "$SRC_DIR/.venv" ] || [ -L "$SRC_DIR/.venv" ]; then
            error "Refusing to modify a linked or non-directory virtual environment."
            exit 1
        else
            LOCAL_VENV_CREATED=true
        fi
    fi
    setup_python_environment
    snapshot_desktop_integration
    install_desktop_integration
    INSTALL_COMMITTED=true
    install_icon_aliases
    if command -v gtk-update-icon-cache &>/dev/null; then
        gtk-update-icon-cache -f -t "${XDG_DATA_HOME}/icons/hicolor" &>/dev/null || true
    fi

    echo
    printf "%s\n" "${GREEN}${BOLD}====================================================${RESET}"
    printf "%s\n" "${GREEN}${BOLD}      Duna Mod Manager Installed Successfully!     ${RESET}"
    printf "%s\n" "${GREEN}${BOLD}====================================================${RESET}"
    echo
    printf "Launch options:\n"
    printf "  • %bApplication Launcher:%b Open 'Duna Mod Manager' from your desktop application menu\n" "${BOLD}" "${RESET}"
    printf "  • %bTerminal:%b             Run 'dmm'\n" "${BOLD}" "${RESET}"
    printf "  • %bNexus Mods:%b           Clicking 'Vortex / Mod Manager' download buttons will trigger DMM\n\n" "${BOLD}" "${RESET}"

    if [[ ":$PATH:" != *":${BIN_DIR}:"* ]]; then
        warn "Notice: ${BIN_DIR} is not currently in your PATH."
        printf "  Add it to your ~/.bashrc or ~/.zshrc:\n"
        printf "  %bexport PATH=\"\$HOME/.local/bin:\$PATH\"%b\n\n" "${BOLD}" "${RESET}"
    fi
}

main "$@"
