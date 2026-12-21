# Changelog

All notable changes to **dunamodmanager** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [0.2.0] - 2026-12-21

### Added

- Added a batched Nexus Mods download metadata and requirements queue (up to four mods per GraphQL
  request) with a live queue banner, countdown controls, and preference toggles to cut API usage
  during multi-mod downloads.
- Replaced the Add Game dialog with a Steam library discovery card view during onboarding.

### Changed

- **Nexus, Thunderstore & GitHub API compliance and optimization**:
  - Removed legacy HTML requirements scraping and added proper application identification on Nexus
    Mods requests.
  - Packed update checks, download metadata, and requirement lookups into batched GraphQL calls
    while reusing cached game info and preserving cached state across incomplete responses.
  - Hardened Thunderstore and GitHub clients with request pacing, safe retries, conditional caching,
    and preserved release snapshots.
- **Documentation & AppImage focus**: Set AppImage as the recommended install method (and primary
  option for Steam Deck), added a manual desktop integration guide for `nxm://` and `ror2mm://`
  links, and refreshed user guides across the README, Nexus BBCode, and wiki.

### Fixed

- **GTK 4 crash fixes**: Fixed retained popover surface, focus, and teardown crashes across mod
  rows, menus, sidebars, and game context popovers—resolving crashes on older GTK 4 systems and
  removing the need for a custom GTK patch in the AppImage.
- **UI & desktop integration**: Adapted layouts to constrained windows, prevented right-pane
  overflow, preserved AppImage window decorations, avoided false activity description overflow, and
  removed unnecessary quotes in protocol desktop launchers.
- **Installer**: Added `glib2` to the Arch/pacman GI dependency check and updated SteamOS unminimize
  guidance.

## [0.1.4] - 2026-12-18

### Changed

- Use sidebar progress tasks instead of redundant loading spinners.
- Updated PyGObject to 3.58.1.

### Fixed

- Show link destination previews consistently in rich text, including spoilers and tables.
- Remeasure rich text after width changes to keep layout correct.
- Prevent automatic title selection in mod properties.
- Hide the staging action for mods that are already staged.
- Use the supported typelib inspector version flag during installation.

## [0.1.3] - 2026-12-17

### Added

- Enabled the interactive Dependency Graph in the AppImage via a WebKitGTK 6.0 relocation shim, with
  a sandbox preflight check and Ubuntu AppArmor Bubblewrap troubleshooting guidance.
- Added an automatic application update check preference in General Preferences.

### Fixed

- Guide AppImage users to the release page with manual replacement instructions when checking for
  application updates.
- Clear Dependency Graph selection on `Escape` instead of closing the window, and allow the graph
  window to stack behind the main window.
- Show an empty activity feed when no game is selected and discard stale pending feed queries.
- Clean up SQLite WAL/SHM lock files and application backups during `uninstall.sh`.

## [0.1.2] - 2026-12-16

### Added

- Show preset available tags during onboarding Steam discovery.
- GitHub artifact build provenance attestations for release artifacts.

### Fixed

- Resolved concurrency races in downloads, file watchers, cache, and cleanup.
- Hardened incremental GTK layout, `LogsPane` scroll restore, and async lifecycles.
- Stabilized FOMOD preview sizing and skipped redundant re-renders.
- Support multi-selection batch actions and `Space` key toggle in mod list keybinds.
- Treat active tools as enabled dependencies during dependency resolution.
- Wrapped update dialog status text and sanitized restart `argv`.

## [0.1.1] - 2026-12-15

### Fixed

- Reload the session D-Bus configuration on install, update, and uninstall so desktop integration
  and URL handlers take effect immediately without a reboot or re-login.

### Changed

- Updated Wiki & Docs links in `README.md` and the Nexus Mods description to point to the GitHub
  Wiki.
- Updated contributor documentation and protected-path rules in `CONTRIBUTING.md`.

## [0.1.0] - 2026-12-15

First public Alpha preview of **Duna Mod Manager**. Please back up existing mod setups before
testing, and share compatibility results or bug reports in GitHub Discussions and Issues.

### Added

- Native GTK 4 / Libadwaita desktop GUI and full `dmm` CLI for managing Linux and Proton modlists.
- Mod downloads and imports from Nexus Mods (`nxm://`), Thunderstore (`ror2mm://`), GitHub Releases,
  and local archives (`.zip`, `.7z`, `.rar`, `.tar.*`), with FOMOD installer support.
- Non-destructive staging deployment with per-game Mod Profiles, custom deploy and load order,
  multi-drive staging, and reusable Mod Recipes.
- Conflict resolution, Deployment Health diagnostics, Dependency Analyzer, and interactive
  Dependency Graph.
- Guided crash bisection troubleshooter, Game Log Parser, and native Linux / Proton modding tool
  launcher.
- Declarative YAML game plugins with built-in discovery across Steam, Lutris, Heroic, and custom
  installs.
- Release packaging via an x86_64 AppImage (with bundled Python 3.14) and verified source tarballs
  with `install.sh` / `uninstall.sh`.

### Known Limitations

- The interactive Dependency Graph is currently disabled in the alpha AppImage (it requires
  WebKitGTK 6.0; available in source and tarball installations).
- Source and tarball installations running on system GTK older than 4.18 without the upstream popup
  surface backport may hit an intermittent crash when unstaging a mod (the AppImage includes the
  backport).
