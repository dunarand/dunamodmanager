# Frequently Asked Questions & Known Limitations

## Do I need a GitHub token?

No. A token is optional for GitHub mod release lookups and update checks. It raises the usual REST
API quota from 60 requests/hour per IP address to 5,000 requests/hour per user, shared across your
PATs. See [Optional GitHub Token Setup](GitHub-Token-Setup.md) for creation and storage details.

## Intermittent unstage crash on older system GTK

Source installations can crash while unstaging a mod on GTK builds missing the upstream popup
surface fix. An initial crash followed by successful retries was reported on Ubuntu 24.04; the
native cause of that tarball failure remains unconfirmed. The current AppImage includes the GTK
backport, while source installations use the system library. See the
[GTK crash troubleshooting guide](DMM-Troubleshooting-Guide.md#intermittent-crash-when-unstaging-a-mod-on-older-gtk)
for the error message, affected-version guidance, and recovery steps.

---

## 1. RAR Mod Archive Extraction (`.rar`)

### Why do some RAR archives fail to extract?

Unlike `.zip` (supported natively by Python's standard library) and `.7z` (supported via `py7zr` and
system `7z`), the proprietary RAR format requires external decompression utilities due to licensing
and patent restrictions.

Duna Mod Manager uses `rarfile`, which relies on an external system tool to decompress `.rar`
archives. If neither `unrar` nor `bsdtar` is present on your system, DMM cannot extract `.rar`
files.

### How to enable RAR support

Install `unrar` (or `bsdtar`) using your Linux distribution's package manager:

- **Arch Linux / CachyOS / Manjaro**:

  ```bash
  pacman -S unrar
  # or: pacman -S libarchive
  ```

- **Fedora**:

  ```bash
  dnf install unrar
  # or: dnf install bsdtar
  ```

- **Ubuntu / Debian / Linux Mint**:

  ```bash
  apt install unrar
  # or: apt install libarchive-tools
  ```

- **openSUSE**:

  ```bash
  zypper install unrar
  # or: zypper install bsdtar
  ```

---

## 2. WebKitGTK 6.0 & Dependency Graph

### Why is WebKitGTK 6.0 required?

The interactive visual **Dependency Graph** uses an embedded HTML5/Canvas rendering engine powered
by Cytoscape.js. In GTK 4, modern HTML/WebKit content is rendered via `WebKitGTK 6.0`
(`gir1.2-webkit-6.0`).

### What happens if WebKitGTK 6.0 is not installed?

The main window can start without WebKitGTK. The Dependency Graph needs the WebKitGTK 6.0 bindings
at runtime. The installer checks those bindings before setup and stops if it cannot import them.
Install the package listed for your distribution in the [installation guide](Installation-Guide.md),
then rerun the installer. Archive tools such as `unrar` and `bsdtar` are optional for installation
and only needed for RAR extraction.

---

## 3. Steam Deck & SteamOS

### Can I install and use DMM on a Steam Deck?

Yes. Duna Mod Manager runs seamlessly in SteamOS Desktop Mode.

### Installing system libraries on SteamOS

SteamOS ships with a read-only system partition. If the installer reports missing prerequisites, you
can either:

1. Temporarily disable read-only mode with `sudo steamos-readonly disable`, install the missing
   packages using the installer's suggested `pacman` command, and restore read-only mode with
   `sudo steamos-readonly enable`.
2. Or run DMM inside a persistent user container such as
   [Distrobox](https://github.com/89luca89/distrobox).

---

## 4. Hardlinks, Cross-Device Filesystems & Staging Roots

### What happens if my game is on a separate drive or microSD card?

Hardlinks cannot cross distinct filesystem boundaries (e.g. your home directory on an NVMe SSD and a
game installed on an external drive or microSD card formatted as ext4/btrfs).

DMM handles this cleanly:

1. **Automated Fallback**: If a hardlink deployment rule encounters an `EXDEV` (cross-device link)
   error, DMM automatically falls back to symlinks or clean file copies based on the game's
   `game.yaml` configuration.
2. **Dedicated Staging Root**. Open **Preferences** (`Ctrl+,`) → **Games**, expand the game's row,
   and select its **Deployment Directory**. If DMM offers to set up staging on that drive, choose a
   folder on the same filesystem. See the [multi-drive staging guide](Multi-Drive-Staging.md) for
   the full steps.

---

## 5. Wayland vs. X11

### Does Duna Mod Manager support native Wayland?

Yes. DMM is built with pure GTK 4 and Libadwaita. It runs as a native Wayland client under GNOME
(Mutter), KDE Plasma (KWin), Hyprland, and Sway without requiring XWayland.

---

## 6. FOMOD compatibility checks

DMM checks referenced files in the configured game folder when opening a FOMOD installer or
reapplying a saved recipe. Games configured to use Bethesda load order use the configured Data
folder and the game's `plugins.txt` for plugin activation. Installed masters configured to load
automatically and installed plugins listed in the game's Creation Club list also count as active. A
plugin file on disk with a readable activation list that leaves it disabled counts as inactive. An
absent file, including a broken deployment symlink, counts as missing.

For loose files, DMM uses presence on disk. A copy held only in staging does not count as installed.
If a file's activation depends on a separate manifest or DMM cannot read a game's plugin activation
list, the activation of that file can be unknown. An unknown file state does not satisfy a FOMOD
file condition.
