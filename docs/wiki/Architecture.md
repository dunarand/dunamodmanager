# Architecture Overview

`dunamodmanager` follows a strict Single Responsibility Principle (SRP), cleanly separating the user
interface from backend operations and organizing backend features into cohesive domain modules.

---

## Architectural Principles

- **Strict Frontend/Backend Separation**: The GUI layer (`src/dunamodmanager/gui/`) is strictly
  responsible for presentation and user events; the Core layer (`src/dunamodmanager/core/`)
  encapsulates all business logic, data persistence, network requests, and filesystem operations.
  The core layer **never imports GTK**.
- **Domain Modularization**: Monolithic files are decomposed into focused domain-specific
  subpackages, services, and database repositories.
- **Cohesion over Arbitrary Metrics**: Files are never decomposed purely based on line counts.
  Cohesive units (e.g. unified inspector views, complete schemas, or facade manifests) are preserved
  intact.
- **Documentation Maintenance**: Architecture guides, configuration schemas, and contribution
  instructions in `docs/` must be kept synchronized with code and schema changes.

---

## Canonical Architectural Patterns

1. **GoF Facade Pattern Standard (Unified Manifest)**:
   - Coordinator and manager classes (such as `ModManager`) contain zero business logic and solely
     delegate typed calls to specialized domain services. They are preserved as unified facade
     manifests rather than fragmented into mixins.
2. **Controller Domain Mixin Decomposition**:
   - Complex controllers with multi-domain workflows (such as `ModActionsController`) decompose into
     domain mixin modules (`lifecycle`, `dependencies`, `deletion`, `tags`, `nexus`, `navigation`,
     `versioning`) unified under a single controller class.
3. **Continuous Presentation Inspector Views**:
   - Continuous vertical inspectors (such as `ModDetailsPane`) maintain a single cohesive
     presentation view; decomposition targets genuine architectural seams like low-level I/O
     monitors (`StagingWatcher`) and independent domain rule evaluation (`ModRequirementsSection`).
4. **Coordinator Shell Layering**:
   - Top-level coordinators (such as `MainWindow`) separate presentation widgets
     (`gui/library_pane/`, `gui/views/`, `gui/menus/`), controllers (`gui/controllers/`), and
     window-level UI plumbing/adapters (`gui/window/` layout & views mixins).
5. **Strict Frontend/Backend Separation**:
   - Zero direct SQLite, file extraction, directory walking, or HTTP requests inside GUI widgets.
     All blocking tasks run in background threads via `run_in_background`; UI updates dispatch
     strictly via `GLib.idle_add`.
6. **System Base + User Overlay**:
   - Bundled game configurations and presets reside in `src/dunamodmanager/configs/plugins/<game>/`
     as package data. User customizations live in `~/.config/dunamodmanager/plugins/`. Runtime loads
     configurations via deep recursive merge; saves compute sparse delta diffs.

---

## Directory Structure

`src/dunamodmanager/`

- **`cli/`**: Modular command-line interface and desktop launcher package (`cli/__init__.py`).
  Handles CLI argument parsing, desktop protocol routing, observational commands, log inspection,
  updates, and developer harness.

### 1. The `core/` Layer (Backend)

This module handles all data, network, and file system operations. It MUST NEVER import GTK or
Libadwaita.

- **`manager.py`**: Pure GoF Facade (`ModManager`) providing a single typed entrypoint delegating to
  domain services.
- **`services/`**: Focused domain services, including `staging_recipe_service.py` for Mod Recipes,
  `deploy_order_service.py` for Deploy Order, and `post_download_service.py` for post-download
  processing. Other services include `profile_service.py`, `repair_service.py`, `dependency/`,
  `mod_service.py`, `batch_mod_service.py`, `mod_inspector_service.py`, `nxm_service.py`,
  `game_launcher_service.py`, `nexus_service.py`, and `logging/`.
- **`db/`**: SQLite persistence layer decomposed into connection management, the baseline schema,
  and modular repositories (`mods/`, `requirements/`, `tags_repo.py`, `tools_repo.py`,
  `activity_feed_repo.py`).
- **`api/`**: Hybrid v1/v2/v3 Nexus Mods API client (`client.py`, `auth.py`, `transport.py`,
  `endpoints/`).
- **`archive.py`**: Safe archive extraction (.zip, .7z, .rar) with Zip Slip traversal protection.
- **`config.py`**: Atomic configuration persistence and settings schemas.
- **`events.py`**: Lightweight decoupled event bus (`event_bus`) for cross-subsystem pub/sub.
- **`logger.py`**: Diagnostic logging, formatters, and UI exception hooking (`sys.excepthook`).
- **`staging.py`**: Mod staging and symlink/copy deployment strategy implementations.
- **`parser.py`**: Mod metadata parsing and schema validation.
- **`plugins/`**: Dynamic game plugin schema definitions, registry, overlay loading, and deployment
  presets.
- **`troubleshooting/`**: Troubleshooting state machine engine, bisection algorithm, and session
  snapshot manager.
- **`utils/`**: Consolidated formatting, archive, and path validation utilities.

#### Mod identity

`DatabaseManager.identities` owns permanent library identities in `mod_identities`, separately from
fetched metadata. `mod_uid` is a UUID allocated once per library mod. An upstream reference consists
of `game_domain`, `source`, and `provider_mod_id`; atomic get-or-create reuses its existing UUID on
repeated or concurrent imports. The database enforces uniqueness of that complete reference.

Nexus references use the positive decimal mod ID. GitHub references use the full `owner/repository`
pair, and Thunderstore references use `namespace/package`, without a release or version. Provider
pair spelling is preserved, with case-insensitive lookup. Game domains are normalized without
loading game plugins. Local mods have source `offsite` and no provider ID; callers retain their
UUID. Explicitly associating or reassociating a mod with a provider keeps that UUID and rejects an
association already owned by another mod. Services must coordinate dependent game-scoped records
when correcting a game association.

Mod UUIDs identify parent mods; downloadable files and installed variants still need their own
identities. These operations perform blocking database work and must run outside the GTK main loop.
Database initialization validates the baseline and adds optional columns on writable opens. Each
local mod has one UUID and stores its archive labels in `local_files.local_version`. Older entries
inherit `mod_metadata.version` until labeled. Clearing download history preserves these labels.
Selection stays keyed by game, UUID, and title in `mod_user_options`.

Persisted mod relationships use `mod_uid`. `mod_metadata` is optional data with one row per UUID;
files, local archives, tags, profiles, tools, order rules, and recipes reference the identity rather
than requiring fetched metadata. Composite foreign keys also verify that each UUID belongs to the
supplied game domain. Dependency targets use UUID identity records even when their metadata has not
been fetched or they are not installed. Provider adapters must resolve raw upstream references
before saving dependencies; URL-only prerequisites can use offsite identity records. A target's
existence alone does not satisfy a dependency.

Removing a mod from the library purges its owned state while retaining its identity and incoming
dependency references. A later import reuses that UUID, and remaining dependents can report the
missing prerequisite. Deferred cleanup records retain the UUID independently so cleanup can finish
after deletion. Activity notifications have their own `activity_uid` and are deduplicated by parent
UUID and provider file ID. Mod Recipe variants use a separate `variant_key`, generated by
`StagingRecipe.make_variant_key`, without modifying the parent UUID.

Provider services resolve upstream identities through `ProviderIdentityService` before writing
library data. GitHub and Thunderstore summaries expose a complete `provider_mod_id` derived from
their owner/repository or namespace/package fields; they have no library UUID until associated with
a game. API calls use those raw references. Refreshes, imports, requirements, and download jobs use
`mod_uid` for all database relationships. A `DownloadJob.reference` retains the explicit provider
address separately from its parent UUID.

Unresolved provider dependencies receive identity records without becoming installed mods.
`mod_reference_bindings` gives local imports and URL-only or owner-scoped named prerequisites stable
UUIDs across retries and refreshes. Cross-game Nexus dependency URLs remain external references, so
they cannot resolve to the current game's identically numbered mod. Requirement replacement and
optional override resets commit together with the new dependency graph.

Parsed links carry `source` and `provider_mod_id`; a Thunderstore `community` and requested
`version` are separate from the selected library game and a raw Nexus `file_id`. Browser addresses
can be built from the stored identity with `ProviderIdentityService.browser_url`. Local import
copying uses operation-owned temporary files, rejects another mod's filename, and retains an older
archive when newly imported bytes differ.

Installation records and deployment manifests carry the parent `mod_uid` separately from archive
filenames, provider file IDs, recipe variants, and game package IDs. Staging directory names end in
the UUID; component selection does not change it. `ModComponent` represents a parent UUID and an
optional staging-folder selector. Overwrite rules persist those in separate UUID and component
columns; parent-wide rules apply to all components, while scoped rules can choose between components
of the same parent. Load-order changes relink every enabled component of a parent. Game package
UUIDs in external manifests come from package metadata, never from the library UUID. Profiles and
draft exports use UUID references, including stable identity stubs for missing imported
prerequisites, without marking them installed.

#### Cover lifecycle and validation

Game artwork uses two cache variants: source bytes at their original resolution for analytics card
rendering/export, and a contain-padded 640×360 PNG for library UI. Artwork is stored under
`games/originals/<domain>/<generation>/`; an atomically written `current.json` selects a complete
original/thumbnail pair. Custom artwork is copied into the cache, so it remains available if the
selected file disappears. Local Steam hero artwork and high-resolution CDN artwork are preferred to
small headers. Existing PNG/JPG caches remain offline fallbacks until an original can be recovered;
they are never treated as recovered originals. Replacement and reset invalidate both variants and
notify texture and analytics consumers. Artwork resolution and decoding run in background tasks.
Readers copy image bytes under the game cache lock before decoding, so replacing or resetting
artwork cannot unlink a decoder's source midway through loading. Custom cover publication rolls back
if saving plugin settings fails; reset saves settings before cache removal.

Mod covers live in the configured image cache as `{mod_uid}.{extension}` and are shared by all files
and components of a parent. Local cover URIs in metadata point to the same storage, including icons
read from Thunderstore archives. Cover lookup, image decoding, network access and writes run outside
GTK callbacks. Writers replace files atomically, and invalidation supersedes pending fetches.
Texture cache keys include file revision information to avoid stale art after a replacement.
Deferred cleanup and orphan sweeps use UUID ownership; durable identity stubs do not by themselves
keep unused cover files alive.

Nexus transport methods accept positive raw provider IDs and reject library UUIDs before issuing
requests. They do not infer providers from old synthetic prefixes. Game display names are resolved
by services before entering domain-only database repositories. Tests create identities explicitly
and run against scratch storage; Python dev-scenario tests live under `tests/docker/` and inherit
that isolation. Synthetic preview records use process-local UUID allocations; provider catalogs
retain their raw IDs and resolve through the registry when seeding library data.

### 2. The `gui/` Layer (Frontend)

This module contains the PyGObject (GTK 4 / libadwaita) interface. It MUST NEVER implement backend
logic directly.

- **`app.py`**: GTK Application setup, action registration, and CSS styling.
- **`main_window.py`**: Coordinator shell inheriting layout, views, and action mixins from
  `gui/window/`.
- **`window/`**: Window mechanics package (`paned_layout.py`, `views_adapter.py`,
  `action_handlers.py`, `setup.py`).
- **`controllers/`**: Non-presentation controllers (`mod_actions/`, `game_launcher.py`,
  `keybinds.py`, `mod_sync.py`, `navigation.py`, `update_checker.py`).
- **`library_pane/`**: Left sidebar package (games section, tools section, management section, batch
  progress revealer, filter panel).
- **`views/`**: Mod table presentation package (`ModColumnView`, native sorting, text and status
  cell renderers, `TroubleshootingPane`, `GameLogParserPane`, `ModdingToolsPane`).
- **`menus/`**: Context menu builders (`mod_context_menu.py`, `game_context_menu.py`).
- **`preferences/`**: Modular settings window package (5 domain pages, 6 standalone dialogs).
- **`mod_details/`**: Inspector view package (`pane.py`, `staging_watcher.py`,
  `requirements_section.py`, `properties_window.py`, `file_structure.py`).
- **`dependency_graph/`**: WebGL Cytoscape interactive graph window package.
- **`downloads/`**: Downloads manager pane package (`pane.py`, `row.py`).
- **`logs_pane.py`**: Collapsible application logs viewer pane.
- **`components/`**: Reusable UI widgets (`ActiveFilterChip`, `MetricCard`, `StatusPill`, `TagChip`,
  `SearchPicker`).
- **`models.py`**: UI state models and GObject item wrappers (`ModItem`).
- **`utils/`**: Async dispatchers (`run_in_background`), markup helpers, and desktop URL utilities.
