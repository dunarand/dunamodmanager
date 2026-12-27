# Installation & System Prerequisites

**Duna Mod Manager (DMM)** runs on any modern 64-bit (`x86_64`) Linux distribution. The recommended
**AppImage** bundles Python 3.14, GTK 4, and all Python bindings, so no system Python or build tools
are needed.

---

## Installation Methods

### Method 1: AppImage (Recommended)

Download `dunamodmanager-vX.Y.Z-x86_64.AppImage` and its matching `.sha256` file from
[GitHub Releases](https://github.com/dunarand/dunamodmanager/releases), then verify and run it:

```bash
sha256sum -c dunamodmanager-vX.Y.Z-x86_64.AppImage.sha256
chmod +x dunamodmanager-vX.Y.Z-x86_64.AppImage
./dunamodmanager-vX.Y.Z-x86_64.AppImage
```

> [!TIP]
> The AppImage does not register desktop integration on its own. Install or integrate it using an
> AppImage manager (such as **Shelly** on Arch Linux, or Gear Lever) so that desktop integration and
> `nxm://` / `ror2mm://` URL handlers work with Nexus Mods and Thunderstore mod manager installs.
> Without a manager or manual setup, 1-click mod manager download URLs will not work. If you prefer
> not to use a manager, follow the
> [Manual AppImage Desktop Integration](AppImage-Desktop-Integration.md) guide.

---

### Method 2: Release Installer (Source / Tarball)

> [!NOTE]
> The release installer and local Git checkout build Python bindings locally and require the
> [Source & Tarball System Prerequisites](#system-requirements-for-source-and-tarball-installs)
> below.

Use the preview channel to install during alpha. It picks the highest published version across
alpha, beta, and stable releases.

```bash
curl -fsSL https://raw.githubusercontent.com/dunarand/dunamodmanager/main/install.sh | bash -s -- --channel preview
```

For a non-interactive installation, add `-y`.

```bash
curl -fsSL https://raw.githubusercontent.com/dunarand/dunamodmanager/main/install.sh | bash -s -- --channel preview -y
```

The default channel is stable. Use `--channel stable` or omit the option to install GitHub’s latest
stable release. For a specific release, replace the channel option with its exact published tag, for
example `--tag vX.Y.Z`.

The script verifies the tarball’s published SHA-256 and extracts it in a temporary directory before
running the included installer. That installer checks system libraries and installs the application
and its Python virtual environment into `~/.local/share/dunamodmanager/app` by default. It also adds
the desktop launcher, the `nxm://` and `ror2mm://` handlers, and the `~/.local/bin/dmm` launcher. It
runs as your user.

If you already have a managed Git installation, run its local `install.sh` to keep using it. To
switch to a release tarball, run its `uninstall.sh --keep-data` first. Save any local checkout
changes before switching.

---

### Method 3: Manual Release Tarball

Download `dunamodmanager-vX.Y.Z.tar.gz` and its matching `.sha256` file into the same directory.
Replace `vX.Y.Z` below with your chosen tag.
[GitHub Releases](https://github.com/dunarand/dunamodmanager/releases)

```bash
tag=vX.Y.Z
archive="dunamodmanager-${tag}.tar.gz"
sha256sum -c "${archive}.sha256" &&
  tar -xzf "$archive" &&
  (cd "dunamodmanager-${tag}" && ./install.sh)
```

To verify cryptographic build provenance for a downloaded release tarball or AppImage with the
[GitHub CLI](https://cli.github.com/):

```bash
gh attestation verify dunamodmanager-vX.Y.Z.tar.gz \
  --repo dunarand/dunamodmanager \
  --signer-workflow dunarand/dunamodmanager/.github/workflows/release.yml
```

### Method 4: Local Git Checkout

Install Git if you want to inspect the source or develop locally.

```bash
# 1. Clone repository
git clone https://github.com/dunarand/dunamodmanager.git
cd dunamodmanager

# 2. Run local installer
./install.sh
```

For an editable checkout without desktop integration, use the virtual environment directly.

```bash
uv sync --frozen --python 3.14
.venv/bin/python -m dunamodmanager.cli --help
```

Use `./install.sh --yes` to add desktop integration while preserving any unrelated
`~/.local/bin/dmm` launcher. You can still open Duna Mod Manager from the application menu or use
the virtual environment command above.

---

## Optional Performance Packages

Recommended for both AppImage and source installs:

* **7-Zip (`7z` / `7za` / `7zr`)**: Highly recommended. Provides 10x–30x faster decompression on
  multi-gigabyte `.7z` archives compared to pure-Python extraction.
  * Arch: `sudo pacman -S 7zip`
  * Fedora: `sudo dnf install p7zip p7zip-plugins`
  * Ubuntu / Debian: `sudo apt install 7zip`
* **`unrar` or `bsdtar`**: Required for extracting `.rar` mod archives (due to proprietary RAR
  licensing, pure Python cannot unpack them natively).
  * Arch: `pacman -S libarchive`
  * Fedora: `dnf install bsdtar`
  * Ubuntu / Debian: `apt install libarchive-tools` (provides `bsdtar`; no Multiverse/non-free
    repository needed)
  * openSUSE: `zypper install bsdtar`

---

## System Requirements for Source and Tarball Installs

Only required if you use the release installer, tarball, or a local Git checkout instead of the
AppImage. Ubuntu 24.04 is the minimum Ubuntu release.

The installer checks for these system prerequisites before it sets up DMM:

* **[uv](https://docs.astral.sh/uv/getting-started/installation/)** to provision private Python 3.14
  and locked dependencies
* **A C compiler, pkg-config, Cairo and Cairo GObject development files, and GIRepository 2.0
  development files** (GLib >=2.80) to build matching PyGObject/Cairo bindings
* **GTK 4, Libadwaita 1, and WebKitGTK 6.0** with their GObject Introspection bindings. The
  installer requires WebKitGTK for the Dependency Graph.
* **Desktop GSettings schemas** (`gsettings-desktop-schemas`) and **`flock`** (`util-linux`)
* **GNU coreutils** for managed installation/rollback and **xdg-utils** for mod-manager URL handlers
* **curl** for the release one-liner or **Git** for source checkouts
* **System Python 3.11+** for the release one-liner's downloader; extracted tarballs use the private
  interpreter supplied by uv

DMM ships its interface icons. The installer warns if the Adwaita icon theme is missing because GTK
and Libadwaita also use theme icons for standard controls.

### 1. Install System Dependencies

Select your distribution below and run the corresponding command:

#### Arch Linux / CachyOS / Manjaro / EndeavourOS

```bash
pacman -S --needed uv curl util-linux coreutils xdg-utils gcc pkgconf cairo glib2-devel gobject-introspection gtk4 libadwaita webkitgtk-6.0 gsettings-desktop-schemas adwaita-icon-theme libarchive
```

#### Fedora

```bash
dnf install uv curl util-linux coreutils xdg-utils gcc pkgconf-pkg-config cairo-devel cairo-gobject-devel glib2-devel gobject-introspection-devel gtk4 libadwaita webkitgtk6.0 gsettings-desktop-schemas adwaita-icon-theme bsdtar
```

#### Ubuntu 24.04+ / Debian 13+ / Linux Mint 22+

On Ubuntu, first enable Universe with `add-apt-repository -y universe`. If that command is missing,
install `software-properties-common` first.

```bash
apt update
apt install pipx curl util-linux coreutils xdg-utils python3 build-essential pkg-config libcairo2-dev libgirepository-2.0-dev gobject-introspection gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-webkit-6.0 gsettings-desktop-schemas adwaita-icon-theme librsvg2-common libarchive-tools
```

On Ubuntu, `libgirepository-2.0-dev` and `libarchive-tools` are in Universe. Debian users should
enable their release's `main` repository. `libgirepository1.0-dev` is an older API and cannot
replace `libgirepository-2.0-dev` for DMM's current Python bindings.

If `uv` is missing, run these commands as your normal desktop user after the system packages have
been installed:

```bash
pipx install uv
export PATH="$(pipx environment --value PIPX_BIN_DIR):$PATH"
```

The export updates the current terminal, so you can immediately rerun `./install.sh`. If pipx was
already installed, the installer skips the system package step when only `uv` is missing.
`pipx ensurepath` can make its binary directory available in future terminal sessions.

#### openSUSE

```bash
zypper install uv curl util-linux coreutils xdg-utils gcc pkg-config cairo-devel glib2-devel gobject-introspection-devel libgtk-4-1 libadwaita-1-0 typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 typelib-1_0-WebKit-6_0 gsettings-desktop-schemas adwaita-icon-theme bsdtar
```

#### Alpine

Enable the `community` repository for your installed Alpine release in `/etc/apk/repositories`; do
not mix stable and edge repositories. Install Bash before running the Bash-based installer.

```bash
apk update
apk add bash uv coreutils xdg-utils util-linux build-base pkgconf glib-dev gobject-introspection-dev gobject-introspection cairo-dev gtk4.0 libadwaita webkit2gtk-6.0 gsettings-desktop-schemas adwaita-icon-theme libarchive-tools
```

#### Immutable Fedora and SteamOS

On an OSTree-booted Fedora system with `rpm-ostree`, the installer uses `rpm-ostree install` with
the Fedora package names above. Reboot into the new deployment before rerunning the installer.
SteamOS has a read-only system partition; use the AppImage to avoid changing the base system.

#### Void and other distributions

Void is detected and receives XBPS package suggestions for known dependencies. There is currently no
verified WebKitGTK 6.0 package mapping for Void, so the installer reports that limitation
explicitly. Its WebKitGTK 4.1 package cannot satisfy DMM's WebKitGTK 6.0 requirement. Use the
AppImage on a compatible glibc system if the required native library is unavailable.

Unknown package managers receive a list of missing requirements and an explicit manual-installation
notice. The installer does not print other distributions' commands as a fallback. A distribution
must provide GLib 2.80 or newer and the required GTK/Libadwaita/WebKitGTK APIs to use the native
source installer.

---

Run package-manager commands with the privileges your system requires. Run the DMM installer as your
normal desktop user. It checks all required native build dependencies before changing an existing
installation and suggests missing packages together. Optional RAR and icon-theme packages are
identified separately and included in the same suggested command when available. The standalone
download path checks its system-Python requirement alongside application prerequisites before
starting a download.

The installer explicitly provisions private Python 3.14 with `uv python install --no-bin 3.14`
before installing locked dependencies. This works with Fedora's uv configuration that requires
explicit Python downloads. It does not add Python executables to your shell's PATH or replace system
Python. An internet connection is needed unless the interpreter and dependencies are already cached.

---

## Verifying Your Installation

If you installed via the release installer or Git checkout, verify the `dmm` CLI in a terminal (for
AppImage users, launch the `.AppImage` file or open **Duna Mod Manager** from your application
menu):

```bash
dmm --version
```

If your `~/.local/bin` is not yet in your `$PATH`, add the following to your `~/.bashrc` or
`~/.zshrc`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

To launch the graphical interface:

```bash
dmm
```

Or search for **Duna Mod Manager** in your desktop application launcher (GNOME, KDE Plasma, XFCE,
etc.).

![Empty mod library after adding a game showing Browse Nexus Mods, Add Mod, Game Settings, and framework setup guidance](images/dmm-initial-empty-library.png)

Once the app opens, follow the [first mod quickstart](Quickstart-Tutorial.md). If the installer
reports a missing dependency, install the package listed for your distribution and rerun the
installer. For rendering or icon issues after launch, see
[DMM Troubleshooting](DMM-Troubleshooting-Guide.md).

---

## Uninstallation

### AppImage

Close DMM. For an externally managed copy, remove the app through your AppImage manager. For a
personal copy, delete the AppImage and undo any
[manual desktop integration](AppImage-Desktop-Integration.md#removing-the-manual-launcher).
Show hidden files in the image folder to find backups such as `.dmm-….previous`. Remove only backups
you recognize from the update confirmation.

Deleting an AppImage leaves settings, downloads, staged files and deployed mods in place. Disable
mods in DMM first if you also want to remove them from your games. All installations under the same
user profile can share these data. Avoid purging them when switching installation methods.

### Release installer or Git checkout

Run the uninstaller for the installation you want to remove. If it cannot read installation
metadata, restore a previous protocol handler, or update MIME associations, it stops before removing
application files. Resolve the reported problem and rerun the same command; previous handler backups
are retained when restoration fails.

```bash
# If installed via the one-liner:
bash ~/.local/share/dunamodmanager/app/uninstall.sh

# Or from inside a cloned repository:
./uninstall.sh
```

The uninstaller:

* Removes the desktop entry, DMM icons, and the managed `~/.local/bin/dmm` launcher.
* Removes application caches (`~/.cache/dunamodmanager/`).
* Preserves user data by default. The interactive prompt lets you choose which data to remove,
  including configuration, state, the mod database, staging folders, and downloads.
* With `--purge`, removes owned data, including downloaded mod archives. Disable deployed mods
  before purging.
* If original game files, saved user edits or lifecycle journals remain, reports their locations and
  exits with status 2. It keeps the database and configuration for recovery. Review the reported
  files before removing them or retrying the purge.

If the uninstaller reports pending game removal recovery, start Duna Mod Manager to recover the game
removal before purging its data.
