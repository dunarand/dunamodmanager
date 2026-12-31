# Changelog

All notable changes to **dunamodmanager** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [0.3.2] - 2026-12-31

### Security

- **Safer RAR archive handling**: Blocked unsafe link entries when extracting RAR archives.
- **Smoother, safer mod description parsing**: Prevented crafted or malformed BBCode formatting in
  mod descriptions from slowing down or stalling the app.

### Fixed

- **Better game plugin archive handling**: Improved how mod archives are unpacked and laid out for
  Hades, Hades II, American Truck Simulator, Divinity: Original Sin 2, Mount & Blade II: Bannerlord,
  Slay the Spire, Slay the Spire 2, Dark Souls III, Monster Hunter: World, Sekiro, Baldur's Gate 3,
  Risk of Rain 2, and The Sims 4 — including direct `Content/` overrides for Hades and Hades II,
  keeping multi-variant folders intact for Baldur's Gate 3, ignoring stray project files, and fixing
  rule ordering.
- **Staging, FOMODs, and recipes**: Handled unconfigured FOMOD installers and macOS metadata files
  more reliably, and kept folders whose names contain dots treated as folders when applying mod
  recipes.
- **Game Config ignore rules**: Kept catch-all ignore rules below deployment rules when saving from
  the Game Config view.
- **Database, extraction, and sign-in reliability**: Cleaned up properly if database setup fails or
  an extraction is interrupted, and reported clearer sign-in errors when Nexus Mods returns an
  unexpected response.

### Changed

- **Faster loading**: Sped up reading configuration files and bundled game plugins.

## [0.3.1] - 2026-12-29

### Added

- **Live download progress streaming**: Stream real-time download progress over a local Unix socket
  and inspect or follow active downloads from the CLI with `dmm download status` and
  `dmm download watch` (supporting `--game`, `--until-idle`, and `--reconnect`).
- **Game artwork paths in CLI inspection**: Include resolved local `cover_image_path` and
  `icon_path` fields when inspecting games via the CLI.

### Changed

- **Cleaner user settings**: Retired internal diagnostic and policy keys (the memory logging switch,
  cache eviction override, Nexus cooldown, and OAuth client ID) from user settings. Legacy keys are
  dropped on save while preserving unrelated overrides and environment-based diagnostics.

## [0.3.0] - 2026-12-27

### Added

- **Verified AppImage self-updates**: Personal x86_64 AppImages can now download, verify against the
  published SHA-256 digest, and atomically replace themselves in place, with automatic backup
  retention, recovery guidance, and hidden `.dmm-*.receipt` fallback on filesystems without extended
  attributes.
- **Multiple versions of local mods**: Added support for keeping and managing multiple versions of
  locally imported mods in the library.
- **Template-backed new game setup**: Integrated guided, template-backed game creation into the Game
  Config view with local Steam artwork and icon previews before saving.
- **CLI configuration tools**: Added CLI commands to validate and create app and game
  configurations.
- **Translated Help & plugin localization**: Added translated Help pages with English fallback,
  owner-scoped plugin message resolution with live localized view refreshes, bundled plugin catalogs
  that preserve tool names, and locale-specific terminology and glossaries.

### Changed

- **Release backup rotation & private package cache**: The installer and built-in updater now keep
  the release just replaced and prune older verified release backups (excluding Git checkouts,
  symlinks, mountpoints, and incomplete recovery folders). Managed tarball installs use a dedicated
  `uv` package cache under `~/.cache/dunamodmanager/uv` and prune unused builds after refreshing
  dependencies.

### Fixed

- **AppImage & desktop integration**: Loaded the WebKit shim cleanly from renamed FUSE mounts and
  preserved independent AppImage launchers across source installs and updates.
- **Update dialog & game discovery layout**: Kept update action buttons reachable with long release
  notes, and centered discovered game cards with stable sizing.
- **Game config & Steam artwork**: Preserved local Steam library artwork instead of defaulting to
  Steam CDN URLs, hardened create-mode lifecycle, domain substitution, and cover persistence, and
  switched YAML viewer tabs and actions to bundled symbolic icons.
- **Archive transform warnings**: Avoided false broad-fallback warnings on specific-trigger archive
  transforms.
- **Uninstaller purge safety**: During `uninstall.sh --purge`, non-empty `originals`,
  `version_user_files`, and `lifecycle_journals` recovery directories are now preserved and reported
  (keeping configuration and database intact) and exit with status `2`.

## [0.2.2] - 2026-12-26

### Security

- **Stronger credential isolation**: Protected Nexus Mods and GitHub cache and rate-limit tracking
  with stronger salted hashing so stored scopes cannot be linked back to credentials.
- **Safer Thunderstore link checks**: Verified requirement links by their full address structure
  instead of simple text matching.
- **Cleaner OAuth and keyring logs**: Stopped writing keyring identifiers and raw backend error
  messages to debug logs.
- **Rich text parsing safety**: Replaced slow formatting patterns in mod descriptions with safer,
  predictable matching so crafted text cannot stall the app.

### Changed

- **Faster staging, scanning & batch updates**: Speeded up installing, enabling, scanning, and
  removing mods—especially on large modlists—by caching verified deployment state, reducing repeated
  folder scans and disk flushes, and avoiding unnecessary database snapshots during batch changes.

### Fixed

- **Steam Deck & touch improvements**:
  - Made draggable pane dividers and resizable handles much easier to tap and drag on touchscreens
    without stealing taps from nearby controls or blocking scrolling inside inner views.
  - Kept scrollbars visible inside nested panels, reserved space for horizontal scrollbars in code
    blocks and tables, and placed the Wiki Help scrollbar flush with the edge of the window.
  - Limited sidebar long-press menus to touch gestures and stopped them from firing when tapping
    buttons or while a dialog is open.
  - Cleared the lingering edge-scroll glow on the mod list after collapsing the details pane.
  - Sized tall dialogs to fit within the screen, improved layout spacing in framework setup cards,
    and made Steam launch options and transform rule IDs wrap cleanly and remain selectable.
- **Profiles, conflicts & relink recovery**: Preserved manual edits in staged mods when switching
  profiles, verified conflict winners more strictly, made profile exports safer against partial
  writes, and improved matching and portability across machines.
- **Load orders, `plugins.txt` & runtime switching**: Preserved manual load-order edits made outside
  the app, respected the active profile during sync, hardened Bethesda `plugins.txt` discovery,
  saving, and backup rotation, and added stronger integrity checks when switching runtime files.
- **Library scanning, updates & storage paths**: Made library scans read-only, kept file watchers
  working when library folders change, kept isolated tools showing as active when they have live
  deployments, preserved update IDs and metadata sources, and validated global library folder
  changes in the background before saving.
- **Crash recovery, troubleshooting & external tools**: Tied troubleshooting checkpoints to the
  active profile, deferred checkpoints cleanly on close, tightened restore checks, improved Proton
  prefix isolation and tool cleanup, surfaced save and credential errors in the interface, localized
  validation messages, and refined CLI exit codes.

## [0.2.1] - 2026-12-24

### Added

- **Storefront domains & game links**: Added Nexus Mods and Thunderstore storefront domain support
  across all bundled game plugins and custom game configuration, dynamically showing "Open on Nexus
  Mods" and "Open on Thunderstore" in game context menus and empty-library prompts, with automatic
  migration of legacy Thunderstore settings.
- **Crash-recoverable deployment & backup journals**: Added crash-recoverable lifecycle journals for
  mod deployment operations, durable backup storage for displaced original game files and
  version-switch user edits, and two-phase crash-recoverable backup rotation for game manifests and
  Proton registries.

### Changed

- **Deployment performance on large modlists**: Eliminated repeated per-file manifest rescans and
  full journal rewrites during mod enable, disable, and batch operations by indexing sibling
  manifests once per operation, switching lifecycle journals to append-only logs, caching
  original-backup checks per root, and streamlining path validation.
- **Nexus Mods update & rate-limit handling**: Avoided redundant metadata refreshes when no new file
  updates are present, shared rate-limit and quota tracking across update checks, stopped issuing
  fallback requests once rate-limited, and paced concurrent read requests more smoothly.
- **Dependencies**: Updated `PyGObject` to 3.58.2 and `PyYAML` to 6.0.5.

### Fixed

- **Mod deployment & lifecycle safety**: Enforced strict manifest loading and file-ownership checks
  before removing deployed files so unmanaged game files and files owned by higher-priority mods are
  protected; made repeat disables safe no-ops; surfaced offline or unreadable game and staging
  folders as repairable states instead of losing track of mods.
- **Archive extraction, reinstall & restaging**: Made mod reinstalls and batch staging transactional
  with rollback on failure; preserved unmanaged user files during restaging and backed up user edits
  when switching mod versions; disabled active same-name mods before restaging over them; hardened
  ZIP and archive extraction against conflicting paths, invalid targets, and oversized or malformed
  archives.
- **FOMOD installers & reconfiguration**: Applied FOMOD installs and reconfigurations in a single
  atomic transaction; tracked installer-generated files so user edits to other files survive reruns;
  protected FOMOD mods with missing archives by limiting edits to safe exclusions; preserved option
  group order, unified option evaluation between preview and install, fixed numeric game version
  checks, and kept internal metadata out of staging.
- **Manual staging recipes**: Prevented destructive layout edits when a mod's archive is missing
  while still supporting reversible file exclusions; made promoting profile recipes to global
  recipes atomic; separated profile-only vs. global recipe resets with clear notices when enabled
  mods refresh; bound recipe previews to the exact archive checksum; hardened literal exclusions and
  simultaneous folder remappings.
- **Deployment health, repair & cleanup**: Scoped manifest repairs strictly to confirmed damaged or
  missing files while preserving expected file inventories; added verified archive recovery for
  damaged staging folders; included mods needing repair in health scans and verification; detected
  mismatched symlink/file types and verified digests when sources are missing; hardened orphan
  record cleanup against concurrent changes, pruned orphaned mod-provided tools, fixed wildcard
  ignore rules, and preserved relative paths and IDs in tool configuration.
- **Game removal, paths & plugin configuration**: Strictly verified ownership before deleting files
  during game removal or post-launch sweeps and checked that game and staging drives are mounted
  first; reconciled mod statuses accurately when archives are deleted without removing staging;
  blocked changing game or staging paths while mods are actively deployed; rejected overlapping
  library/game paths, unsafe relative targets, and duplicate custom game identifiers; made secondary
  staging cleanup reversible via quarantine, fixed ignore-rule precedence, and preserved bundled
  defaults when an override file is invalid.
- **Downloads & version cleanup**: Verified the retained archive and scoped multi-version cleanup
  strictly to the matching mod variant in a single transaction; validated downloaded archives before
  registering them; verified resumed downloads with checksums and isolated partial download files
  safely.
- **External tools, launch hooks & Proton**: Hardened Proton/Wine registry patching with file
  locking, encoding preservation, busy-prefix checks, and crash-safe backups; kept disabled isolated
  tools intact across disables and profile switches; held deployment locks while launch hooks run
  with clean shutdown escalation; improved Steam library config parsing, Flatpak `protontricks`
  environment forwarding, and disk-full-safe launch and tool log rotation.
- **Self-update & desktop integration**: Added phase-tracked update swap recovery so interrupted
  updates roll back automatically on restart; verified release tags and blocked unintended
  downgrades; hardened update cache and desktop/icon integration writes; deferred app restarts while
  background tasks finish; cleaned up leftover update artifacts during uninstall.
- **Database, configuration & state persistence**: Detected missing or zero-byte database files with
  pending recovery journals before opening SQLite so recovery data stays intact; validated database
  foreign-key integrity before schema upgrades; ignored empty or relative `XDG_*_HOME` paths;
  preserved malformed `state.json` files instead of overwriting them; deferred state updates until
  disk writes succeed with synchronous fallback on queue shutdown; improved preference save-failure
  notices and shutdown error reporting.
- **Security, logging & caches**: Expanded secret redaction across live logs and diagnostic exports
  (API keys, GitHub tokens, OAuth tokens, JWTs, Bearer tokens); hardened local fallback keyring
  locking, atomic OAuth refresh updates, and sign-out error propagation; wrote session logs with
  private permissions and collision-free names and cleaned rotated logs safely; rejected empty tag
  names and non-positive log tail limits; removed unexpected write side effects from activity feed
  reads, scoped downloaded-archive deletions to matching mods, enforced safe cover image limits, and
  hardened disk/memory caches.
- **Dependency Graph**: Fixed tooltip layout and removed redundant raw mod IDs from node tooltips.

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
