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
  Built for Linux desktop PCs and handhelds, with touch-friendly controls for Steam Deck. Download
  mods from Nexus Mods, Thunderstore, and GitHub or add local archives, organize loadouts per game,
  and deploy them cleanly.
</p>

![Duna Mod Manager main window showing a populated mod library, active game sidebar, and mod details pane](docs/wiki/images/dmm-modlist-mod-details.png)

<p align="center">
  <img src="docs/assets/brand/spacers/branch.png" alt="">
</p>

<a id="features"></a>

![Features](docs/assets/brand/sections/features.png)

- **Easy-to-write game configs (99 games supported out of the box)**: Works immediately with 99
  supported games plus a Universal profile. Need support for another game or custom folder rules?
  Configure it visually in the app or write a simple YAML config by following the guide—no
  programming knowledge required.
  [Supported Games](https://github.com/dunarand/dunamodmanager/wiki/Supported-Games) ·
  [Game Config Guide](https://github.com/dunarand/dunamodmanager/wiki/Game-Config-Schema)
- **Archive transforms & Mod Recipes**: Many mods come packed in non-standard folders that trip up
  other managers. DMM reshapes archive layouts on the fly so tricky mods deploy cleanly, and saves
  your layout rules and installer choices as **Mod Recipes** so updates and reinstalls replay
  automatically. [Mod Library](https://github.com/dunarand/dunamodmanager/wiki/Managing-Mods)
- **Thorough dependency tracking & checks**: Every mod's prerequisites are recorded, analyzed, and
  checked during deployment and uninstalls. Spot missing or disabled requirements in the
  **Dependency Analyzer** or explore the interactive **Dependency Graph** before launching.
  [Dependency Analyzer](https://github.com/dunarand/dunamodmanager/wiki/Dependency-Analyzer) ·
  [Dependency Graph](https://github.com/dunarand/dunamodmanager/wiki/Dependency-Graph)
- **Built-in version control**: Keep multiple versions of a mod in your library and switch between
  them cleanly whenever you need to upgrade or roll back.
  [Mod Library](https://github.com/dunarand/dunamodmanager/wiki/Managing-Mods#switch-mod-versions)
- **Mod profiles**: Save separate loadouts for the same game, preview changes safely in draft mode,
  and switch or export setups anytime.
  [Mod Profiles](https://github.com/dunarand/dunamodmanager/wiki/Mod-Profiles)
- **Guided troubleshooting & crash bisection**: Run preflight checks, inspect game and loader logs,
  and follow targeted fixes—or let DMM step you through an automated bisection of your modlist to
  pinpoint the exact mod or conflict causing a crash.
  [Game Log Parser](https://github.com/dunarand/dunamodmanager/wiki/Game-Log-Parser) ·
  [Game Troubleshooting](https://github.com/dunarand/dunamodmanager/wiki/Game-Troubleshooting-Guide)
- **Downloads, load order, tools & more**: 1-click Nexus Mods, Thunderstore, and GitHub downloads;
  conflict resolution and deploy-order control; native Linux and Proton modding tool launchers; plus
  custom user tags, analytics cards, and themes.
  [Downloads](https://github.com/dunarand/dunamodmanager/wiki/Downloads) ·
  [Deployment Health](https://github.com/dunarand/dunamodmanager/wiki/Deployment-Health) ·
  [Deploy Order](https://github.com/dunarand/dunamodmanager/wiki/Deploy-Order) ·
  [Modding Tools](https://github.com/dunarand/dunamodmanager/wiki/Modding-Tools-Guide)

<a id="requirements"></a>

![Requirements](docs/assets/brand/sections/requirements.png)

- **For the recommended AppImage**: Any modern 64-bit (`x86_64`) Linux distribution (Ubuntu 24.04+,
  Arch, Fedora, SteamOS, etc.). Python 3.14, GTK 4, and all Python bindings are already bundled
  inside the AppImage.
- **Optional archive tools** (recommended for both AppImage and source installs):
  - **7-Zip (`7z` / `7za` / `7zr`)**: 10x–30x faster `.7z` extraction on large mods (otherwise DMM
    falls back to a slower built-in extractor).
    - Arch / CachyOS: `pacman -S 7zip` · Fedora: `dnf install p7zip p7zip-plugins` · Ubuntu /
      Debian: `apt install 7zip`
  - **`unrar` or `bsdtar`**: Required to extract `.rar` mod archives.
    - Arch / CachyOS: `pacman -S libarchive` · Fedora: `dnf install bsdtar` · Ubuntu / Debian:
      `apt install libarchive-tools` · openSUSE: `zypper install bsdtar`

<details>
<summary>Source &amp; tarball installer prerequisites (not needed for the AppImage)</summary>

If you install from a release tarball or Git checkout instead of the AppImage, the installer checks
for `uv`, Python 3.11+ (for the one-liner downloader), a C toolchain (`gcc`, `pkg-config`, Cairo,
and GIRepository 2.0 dev headers for GLib 2.80+), GTK 4, Libadwaita 1, WebKitGTK 6.0,
`gsettings-desktop-schemas`, `flock`, GNU coreutils, `xdg-utils`, and `curl` or `git`. Ubuntu 24.04
is the minimum Ubuntu release.

- **Arch Linux / CachyOS / Manjaro**:

  ```bash
  pacman -S --needed uv curl util-linux coreutils xdg-utils gcc pkgconf cairo glib2-devel gobject-introspection gtk4 libadwaita webkitgtk-6.0 gsettings-desktop-schemas adwaita-icon-theme libarchive
  ```

- **Fedora**:

  ```bash
  dnf install uv curl util-linux coreutils xdg-utils gcc pkgconf-pkg-config cairo-devel cairo-gobject-devel glib2-devel gobject-introspection-devel gtk4 libadwaita webkitgtk6.0 gsettings-desktop-schemas adwaita-icon-theme bsdtar
  ```

- **Ubuntu 24.04+ / Debian 13+ / Linux Mint 22+**:

  On Ubuntu, first enable Universe with `add-apt-repository -y universe`.

  ```bash
  apt update
  apt install pipx curl util-linux coreutils xdg-utils python3 build-essential pkg-config libcairo2-dev libgirepository-2.0-dev gobject-introspection gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-webkit-6.0 gsettings-desktop-schemas adwaita-icon-theme librsvg2-common libarchive-tools
  ```

  If `uv` is missing, install it as your normal user:

  ```bash
  pipx install uv
  export PATH="$(pipx environment --value PIPX_BIN_DIR):$PATH"
  ```

- **openSUSE**:

  ```bash
  zypper install uv curl util-linux coreutils xdg-utils gcc pkg-config cairo-devel glib2-devel gobject-introspection-devel libgtk-4-1 libadwaita-1-0 typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 typelib-1_0-WebKit-6_0 gsettings-desktop-schemas adwaita-icon-theme bsdtar
  ```

See the [Installation Guide](https://github.com/dunarand/dunamodmanager/wiki/Installation-Guide) for
Alpine, immutable Fedora, and Void notes.

</details>

<a id="installation"></a>

![Installation](docs/assets/brand/sections/installation.png)

## Method 1: AppImage (recommended)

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
[AppImage notes](packaging/appimage/README.md) for details.

> **Important:** The AppImage does not register desktop integration on its own. Without installing
> it via an AppImage manager (such as **Shelly** on Arch Linux, or Gear Lever) or completing the
> [manual desktop integration setup](https://github.com/dunarand/dunamodmanager/wiki/AppImage-Desktop-Integration),
> Nexus Mods (`nxm://`) and Thunderstore (`ror2mm://`) mod manager download URLs will not work.

## Method 2: Release installer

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

- **AppImage**: Remove the app through your AppImage manager, or delete the `.AppImage` file (and
  any `.desktop` file you created manually). Your settings, staging folders, and downloads in
  `~/.config/dunamodmanager/` and `~/.local/share/dunamodmanager/` are untouched unless you remove
  them.
- **Release installer or Git checkout**: Run `./uninstall.sh` (or
  `bash ~/.local/share/dunamodmanager/app/uninstall.sh`).

The uninstaller removes the app, desktop entries, caches, and `~/.local/bin/dmm`, while keeping your
settings, staged mods, and downloaded archives by default. To also delete DMM-managed data, pass
`--purge` (disable any active mods in DMM first). See the
[Installation Guide](https://github.com/dunarand/dunamodmanager/wiki/Installation-Guide#uninstallation)
for full details and recovery options.

<p align="center">
  <img src="docs/assets/brand/spacers/branch.png" alt="">
</p>

<a id="license"></a>

![License](docs/assets/brand/sections/license.png)

Duna Mod Manager is free and open-source software licensed under the
[GNU General Public License v3.0 or later (GPL-3.0-or-later)](./LICENSE). The bundled dependency
graph libraries and Lucide icons carry their own licenses. See
[THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) for the notices and attributions.
