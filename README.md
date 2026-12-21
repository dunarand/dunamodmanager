<h1 align="center">
  <img src="docs/assets/dunamodmanager.png" alt="Duna Mod Manager logo" width="128" height="128">
  <br>
  Duna Mod Manager
</h1>

<p align="center">
  <strong>Native Linux mod manager built to keep complex modlists working</strong>
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#requirements">Requirements</a> ·
  <a href="#installation">Installation</a> ·
  <a href="#getting-started">Getting started</a> ·
  <a href="#help--support">Help &amp; support</a> ·
  <a href="#uninstallation">Uninstallation</a> ·
  <a href="#license">License</a>
</p>

<p align="center">
  <a href="https://github.com/dunarand/dunamodmanager/wiki">Wiki &amp; Docs</a> ·
  <a href="https://github.com/dunarand/dunamodmanager/wiki/Supported-Games">Supported Games</a> ·
  <a href="https://github.com/dunarand/dunamodmanager/wiki/Steam-Deck-Setup">Steam Deck</a> ·
  <a href="https://github.com/dunarand/dunamodmanager/releases">Releases</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="https://github.com/dunarand/dunamodmanager/issues">Issues</a>
</p>

<p align="center">
  Built for Linux desktop PCs and handhelds. Download mods from Nexus Mods, Thunderstore, and
  GitHub or add local archives, organize loadouts per game, and deploy them cleanly.
</p>

![Duna Mod Manager main window showing a populated mod library, active game sidebar, and mod details pane](docs/wiki/images/dmm-modlist-mod-details.png)

<p align="center">
  <img src="docs/assets/brand/spacers/branch.png" alt="">
</p>

<a id="features"></a>

![Features](docs/assets/brand/sections/features.png)

- Import local mods and manage downloads from Nexus Mods, Thunderstore, and GitHub —
  [Mod Library](https://github.com/dunarand/dunamodmanager/wiki/Managing-Mods) ·
  [Downloads](https://github.com/dunarand/dunamodmanager/wiki/Downloads)
- Save separate loadouts for the same game and switch between them cleanly —
  [Mod Profiles](https://github.com/dunarand/dunamodmanager/wiki/Mod-Profiles)
- Fix non-standard archive layouts once with reusable Mod Recipes, resolve shared file conflicts,
  and check for missing prerequisites —
  [Deployment Health](https://github.com/dunarand/dunamodmanager/wiki/Deployment-Health) ·
  [Dependency Analyzer](https://github.com/dunarand/dunamodmanager/wiki/Dependency-Analyzer) ·
  [Dependency Graph](https://github.com/dunarand/dunamodmanager/wiki/Dependency-Graph)
- Adjust game-specific load order and launch native Linux or Proton modding tools —
  [Deploy Order](https://github.com/dunarand/dunamodmanager/wiki/Deploy-Order) ·
  [Modding Tools](https://github.com/dunarand/dunamodmanager/wiki/Modding-Tools-Guide)
- Read game logs and investigate crashes with guided bisection diagnostics —
  [Game Log Parser](https://github.com/dunarand/dunamodmanager/wiki/Game-Log-Parser) ·
  [Game Troubleshooting](https://github.com/dunarand/dunamodmanager/wiki/Game-Troubleshooting-Guide)

Check [Supported Games](https://github.com/dunarand/dunamodmanager/wiki/Supported-Games) for
game-specific deployment and launch notes.

<a id="requirements"></a>

![Requirements](docs/assets/brand/sections/requirements.png)

Ubuntu 24.04 is the minimum Ubuntu release. The AppImage bundles Python 3.14 and its Python
dependencies, including matching PyGObject and Cairo bindings. It does not use the system Python.

**Known GTK issue:** tarball and Git installations use system GTK. Stable GTK versions older than
4.18 without the upstream popup surface backport may crash when unstaging a mod; successful retries
do not establish that it is resolved. The current AppImage includes the backport. See
[GTK crash troubleshooting](https://github.com/dunarand/dunamodmanager/wiki/DMM-Troubleshooting-Guide#intermittent-crash-when-unstaging-a-mod-on-older-gtk).

## Source installer prerequisites

The source installer checks for these prerequisites (not needed for the AppImage):

- **[uv](https://docs.astral.sh/uv/getting-started/installation/)** to provision a private Python
  3.14 environment and install locked dependencies
- **A C compiler, pkg-config, Cairo and Cairo GObject development files, and GIRepository 2.0
  development files** (GLib 2.80 or newer), for building Python 3.14 bindings
- **GTK 4, Libadwaita 1, and WebKitGTK 6.0** with their GObject Introspection bindings. The
  Dependency Graph uses WebKitGTK, and the installer checks for it even if you only plan to use the
  main window.
- **Desktop GSettings schemas** (`gsettings-desktop-schemas`) and **`flock`** (`util-linux`)
- **GNU coreutils** for managed installation/rollback and **xdg-utils** for mod-manager URL handlers
- **curl** for the release one-liner or **Git** for source checkouts
- **System Python 3.11+** for the release one-liner's downloader; extracted tarballs use the private
  interpreter supplied by uv

## Install dependencies via your package manager

- **Arch Linux / CachyOS / Manjaro**:

  ```bash
  pacman -S --needed uv curl util-linux coreutils xdg-utils gcc pkgconf cairo glib2-devel gobject-introspection gtk4 libadwaita webkitgtk-6.0 gsettings-desktop-schemas adwaita-icon-theme libarchive
  ```

- **Fedora**:

  ```bash
  dnf install uv curl util-linux coreutils xdg-utils gcc pkgconf-pkg-config cairo-devel cairo-gobject-devel glib2-devel gobject-introspection-devel gtk4 libadwaita webkitgtk6.0 gsettings-desktop-schemas adwaita-icon-theme bsdtar
  ```

- **Ubuntu 24.04+ / Debian 13+ / Linux Mint 22+**:

  On Ubuntu, first enable Universe with `add-apt-repository -y universe`. If that command is
  missing, install `software-properties-common` first.

  ```bash
  apt update
  apt install pipx curl util-linux coreutils xdg-utils python3 build-essential pkg-config libcairo2-dev libgirepository-2.0-dev gobject-introspection gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-webkit-6.0 gsettings-desktop-schemas adwaita-icon-theme librsvg2-common libarchive-tools
  ```

  If `uv` is missing, install it as your normal desktop user:

  ```bash
  pipx install uv
  export PATH="$(pipx environment --value PIPX_BIN_DIR):$PATH"
  ```

- **openSUSE**:

  ```bash
  zypper install uv curl util-linux coreutils xdg-utils gcc pkg-config cairo-devel glib2-devel gobject-introspection-devel libgtk-4-1 libadwaita-1-0 typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 typelib-1_0-WebKit-6_0 gsettings-desktop-schemas adwaita-icon-theme bsdtar
  ```

See the [Installation Guide](https://github.com/dunarand/dunamodmanager/wiki/Installation-Guide) for
Alpine, immutable Fedora, and Void limitations. The installer reports only missing dependencies for
the detected system; unknown systems receive requirements without commands for unrelated
distributions.

Run package-manager commands with the privileges your system requires. Run `./install.sh` as your
normal desktop user. The installer explicitly downloads private Python 3.14 when needed, including
with Fedora's manual-download uv configuration, without adding Python executables to your shell's
PATH.

<p align="center">
  <img src="docs/assets/brand/spacers/rule.png" alt="">
</p>

## Interface icons

Duna Mod Manager ships its Lucide icons with the application. GTK recolors them to match the
selected appearance.

## Optional dependencies (performance & formats)

- **7-Zip (`7z` / `7za` / `7zr`)**: Recommended for high-speed `.7z` mod extraction (10x–30x faster
  than pure-Python extraction on multi-gigabyte archives). If not installed, `dunamodmanager` falls
  back to the built-in pure-Python extractor automatically.
  - **Arch / CachyOS**: `pacman -S 7zip`
  - **Fedora**: `dnf install p7zip p7zip-plugins`
  - **Ubuntu / Debian**: `apt install 7zip`
- **`unrar` / `bsdtar`**: Required to extract `.rar` mod archives. If neither is installed, RAR
  archive extraction will be unavailable (see
  [FAQ](https://github.com/dunarand/dunamodmanager/wiki/FAQ)).
  - **Arch / CachyOS**: `pacman -S libarchive`
  - **Fedora**: `dnf install bsdtar`
  - **Ubuntu / Debian**: `apt install libarchive-tools` (provides `bsdtar`, without requiring the
    non-free `unrar` package)
  - **openSUSE**: `zypper install bsdtar`

<a id="installation"></a>

![Installation](docs/assets/brand/sections/installation.png)

## Method 1: Release installer (recommended)

**Option A — One-line installer (`curl | bash`)**

Install the latest published build during alpha with the preview channel:

```bash
curl -fsSL https://raw.githubusercontent.com/dunarand/dunamodmanager/main/install.sh | bash -s -- --channel preview
```

**Option B — Release tarball (`./install.sh`)**

Download `dunamodmanager-vX.Y.Z.tar.gz` and its matching `.sha256` file from
[Releases](https://github.com/dunarand/dunamodmanager/releases), replace `vX.Y.Z` with your chosen
tag, and run the included installer:

```bash
tag=vX.Y.Z
archive="dunamodmanager-${tag}.tar.gz"
sha256sum -c "${archive}.sha256" &&
  tar -xzf "$archive" &&
  (cd "dunamodmanager-${tag}" && ./install.sh)
```

Both install-script methods verify the release tarball against its published SHA-256 before
installing into `~/.local/share/dunamodmanager/app`, and set up the desktop launcher, mod manager
URL handlers, and the `dmm` command. They run as your user and use no Git checkout.

To verify cryptographic build provenance for a downloaded release tarball or AppImage (whether
obtained from GitHub Releases or Nexus Mods), use the [GitHub CLI](https://cli.github.com/):

```bash
gh attestation verify dunamodmanager-vX.Y.Z.tar.gz \
  --repo dunarand/dunamodmanager \
  --signer-workflow dunarand/dunamodmanager/.github/workflows/release.yml
```

Use `--channel stable` for stable releases only. Stable is the default when you omit the channel.
Replace `--channel preview` with `--tag vX.Y.Z` to install a specific published release. See the
[Installation Guide](https://github.com/dunarand/dunamodmanager/wiki/Installation-Guide) for
non-interactive options and details.

## Method 2: AppImage (early alpha)

> **Note:** AppImage builds may have compatibility issues in early alpha across distributions. Until
> those are ironed out, the `install.sh` methods above are recommended.

Download the `x86_64` AppImage and its SHA-256 file from the
[Releases](https://github.com/dunarand/dunamodmanager/releases) page, then verify and run it from
the download directory:

```bash
sha256sum -c dunamodmanager-vX.Y.Z-x86_64.AppImage.sha256
chmod +x dunamodmanager-vX.Y.Z-x86_64.AppImage
./dunamodmanager-vX.Y.Z-x86_64.AppImage
```

Replace the version with the downloaded release. The AppImage supplies Python 3.14 and the GTK
stack; the source-install build prerequisites above are not needed. See the
[AppImage notes](packaging/appimage/README.md) for current limitations.

## Method 3: Local Git checkout

Install Git if you want to work from a local checkout:

```bash
# 1. Clone the repository
git clone https://github.com/dunarand/dunamodmanager.git
cd dunamodmanager

# 2. Run the local installer
./install.sh
```

For an editable checkout without desktop integration, use the virtual environment directly:

```bash
uv sync --frozen --python 3.14
.venv/bin/python -m dunamodmanager.cli --help
```

Use `./install.sh --yes` to add desktop integration while preserving any unrelated
`~/.local/bin/dmm` launcher. You can still open Duna Mod Manager from the application menu or use
the virtual environment command above.

<a id="getting-started"></a>

![Getting started](docs/assets/brand/sections/getting-started.png)

1. Follow the
   [Installation Guide](https://github.com/dunarand/dunamodmanager/wiki/Installation-Guide) for your
   distribution or the
   [Steam Deck guide](https://github.com/dunarand/dunamodmanager/wiki/Steam-Deck-Setup) for SteamOS.
2. Launch **Duna Mod Manager** from your desktop application menu or run `dmm` in a terminal.
3. Follow the
   [First Mod Quickstart](https://github.com/dunarand/dunamodmanager/wiki/Quickstart-Tutorial) to
   add a game and launch it with your first mod enabled.
4. Connect your Nexus Mods account if you want 1-click browser downloads and update checks —
   [Nexus Mods setup](https://github.com/dunarand/dunamodmanager/wiki/Nexus-Mods-Integration).

<a id="help--support"></a>

![Help & support](docs/assets/brand/sections/support.png)

Open **Help** from the Settings menu inside DMM for the bundled offline guides, or browse online:

- [Documentation Home](https://github.com/dunarand/dunamodmanager/wiki/Home) — full feature guides
  and reference pages
- [Supported Games](https://github.com/dunarand/dunamodmanager/wiki/Supported-Games) — per-game
  deployment, loader, and Proton notes
- [FAQ](https://github.com/dunarand/dunamodmanager/wiki/FAQ) — archive formats, SteamOS, and storage
  across drives
- [CLI Reference](https://github.com/dunarand/dunamodmanager/wiki/CLI-Reference) — terminal launch,
  inspection, logs, and updates
- [DMM Troubleshooting](https://github.com/dunarand/dunamodmanager/wiki/DMM-Troubleshooting-Guide) —
  GTK, rendering, and icon fixes
- [Issue Tracker](https://github.com/dunarand/dunamodmanager/issues) — bug reports and feature
  requests
- [Contributing](CONTRIBUTING.md) — game plugins, bug reports, and development

<a id="uninstallation"></a>

![Uninstallation](docs/assets/brand/sections/uninstallation.png)

To cleanly remove desktop integrations, application binaries, and optionally clear DMM-generated
internal files:

```bash
./uninstall.sh
```

Or if installed via the release one-liner:

```bash
bash ~/.local/share/dunamodmanager/app/uninstall.sh
```

The uninstaller:

- Removes desktop entries, icons, and terminal shortcuts (`~/.local/bin/dmm`).
- Cleans application caches (`~/.cache/dunamodmanager/`).
- Prompts whether you want to delete DMM-generated internal files (settings in
  `~/.config/dunamodmanager/`, window state in `~/.local/state/dunamodmanager/`, database, and all
  default and custom-partition staging roots).
- Preserves settings, staging, databases, and downloaded archives by default, including with `--yes`
  or `--keep-data`.
- With `--purge`, removes owned data, including downloaded archives. Custom download locations are
  discovered from settings; only database-recorded archives are removed from shared custom
  directories.
- Refuses destructive metadata or staging cleanup while mods are enabled or deployment manifests
  still contain game files. Disable those mods in DMM first, then rerun the uninstaller. Keeping
  data leaves deployed mods in place for a later reinstall.
- Removes verified staged mod directories while preserving unrecognized files in shared roots. Exit
  status `2` means some data or integration cleanup was incomplete; the printed paths identify what
  needs review. When shared data remains, configuration/database records are retained for recovery.

Managed updates restore the previous application on failure. After a successful update, the original
tree remains at the printed `app.backup.*` path so ignored files, stashes, and other Git branches
remain recoverable. Remove that backup manually after verifying the update; uninstall and purge
preserve recovery backups. Updates refuse to replace an installation with local changes. Local
repository installs keep their source directory and virtual environment on uninstall.

Installation and removal require `flock` (util-linux) and share a lock to prevent concurrent
operations. Cleanup refuses nested mounts and overlapping download/staging directories; use separate
directories before purging.

<p align="center">
  <img src="docs/assets/brand/spacers/branch.png" alt="">
</p>

<a id="license"></a>

![License](docs/assets/brand/sections/license.png)

Duna Mod Manager is free and open-source software licensed under the
[GNU General Public License v3.0 or later (GPL-3.0-or-later)](./LICENSE). The bundled dependency
graph libraries and Lucide icons carry their own licenses. See
[THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) for the notices and attributions.
