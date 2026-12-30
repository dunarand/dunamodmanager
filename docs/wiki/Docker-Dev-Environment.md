# Docker Development Environment

`dunamodmanager` provides a containerized development and testing environment under `docker/`. This
allows developers to test fresh installs, verify UI layout and font glyphs, and test multi-drive
Steam configurations without affecting local user configurations or real Steam libraries.

---

## QA lanes and CI

`just qa --compact` excludes every test in `tests/docker/`. Run `just qa-docker` for daemon-free
environment/simulation tests and Docker lint/type/shell checks. Run explicit `just qa-docker-build`
setup with unique image tags, then opt in to `just qa-docker-images` for all real-image tests.
Missing setup fails closed; pytest never builds images. See the
[contributor command and provenance contract](https://github.com/dunarand/dunamodmanager/blob/main/CONTRIBUTING.md#docker-environment-qa).

Application-only default-branch pushes run three image smoke checks: baked-support imports, offline
mounted-source CLI provenance, and baked GUI startup/shutdown. Application-only PRs use application
CI. Docker, dependency, and harness changes run the complete environment and real-image suites on
PRs and default-branch pushes. Weekly scheduled runs (Mondays at 03:23 UTC) and manual runs also run
both complete suites. Missing comparison history selects full Docker QA. Releases require both
reusable application and complete Docker QA against the exact tagged revision before publishing.
Stress and benchmarks remain opt-in. The standalone `just dev-integration` lifecycle is already
included once in image pytest; do not run both within one gate.

The image integration gate validates baked CLI, smoke, and GUI/scenario lifecycle behavior using
harnesses bundled under `/opt/dmm-support`, without mounting the application checkout. The Broadway
signal-cleanup tests also start the baked GUI. A separate offline mounted-source test verifies that
read-only checkout edits are executed. Build and checkout provenance is retained with CI artifacts.
Pass pytest selectors after `--` for a narrowed image run; the default image gate requires the
complete test collection.

If a sandbox blocks the Docker socket or a host reports
`runc: unable to signal init: permission denied`, see
[Docker QA environment failures](https://github.com/dunarand/dunamodmanager/blob/main/CONTRIBUTING.md#diagnosing-docker-qa-environment-failures).

## 1. Prerequisites & Clean-Clone Onboarding

- **Docker Engine** (>= 24.0) with the **Docker Compose** plugin (`docker compose`).

### Clean-Clone Setup

From a clean checkout of the repository, build the development container image:

```bash
just dev-build
# or directly via runner:
./docker/run.sh build
```

This builds `dunamodmanager-dev:latest` with an image-owned virtualenv at `/opt/venv`, locked Python
dependencies from `uv.lock`, desktop runtime libraries (GTK 4, Libadwaita 1, WebKitGTK 6.0), and
non-root developer user `dev`. `.dockerignore` excludes local environments, caches, and private
agent files from the build context; historical size measurements appear in Section 10.

---

## 2. Quickstart

Use `just dev` (or the runner script at `docker/run.sh`):

```bash
# Launch DMM with the Broadway Web GUI (Default)
just dev             # or: ./docker/run.sh broadway
# Shortcut alias:
just d
```

Open your web browser and navigate to: **`http://127.0.0.1:8085`**

You will be greeted by the full GTK 4 / Libadwaita interface rendered interactively over HTML5
canvas and WebSockets.

> [!NOTE]
> By default, the Broadway port is published strictly on `127.0.0.1` (loopback) to prevent
> accidental network exposure of the development GUI. To bind to all host interfaces for remote
> access across a private network, set `export BROADWAY_HOST_IP=0.0.0.0` before launching.

---

## 3. Display Modes

### Mode A: Broadway Web Browser (Default, Headless & Remote Dev)

```bash
./docker/run.sh broadway
# or: just dev
```

- Starts `gtk4-broadwayd` inside the container listening on port `8085` and published to
  `127.0.0.1:8085`.
- Requires zero X11/Wayland configuration on the host.
- Uses an owned `gtk4-broadwayd` process with bounded socket readiness polling and a private D-Bus
  session bus (`dbus-run-session`).
- Closing the GUI or stopping the container terminates the owned GUI process group and Broadway
  daemon. SIGTERM exits with status 143; ordinary GUI exits preserve the application's status.

### Mode B: Direct Host Desktop (Wayland / X11)

```bash
./docker/run.sh native
# or: just dev-native
```

- Passes the exact host Wayland socket (`$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY`) into a private
  container runtime directory (`/tmp/runtime-<UID>`, mode 0700) or X11 socket (`/tmp/.X11-unix:ro`)
  with `$XAUTHORITY:ro` (explicit path or `$HOME/.Xauthority` fallback).
- When no cookie exists, applies an exact per-user local X11 grant
  (`xhost +si:localuser:#${DMM_UID}` or `+si:localuser:${USER}`) guarded by an automatic revocation
  trap (`trap cleanup_xhost EXIT INT TERM`), preserving preexisting local/user ACLs and revoking
  only grants owned by the runner.
- Automatically clears empty `GDK_BACKEND` variables, preserving GTK 4's native backend negotiation
  and preventing null display initialization.
- Parameterizes user identity with host UID and GID (`${DMM_UID:-1000}:${DMM_GID:-1000}`),
  supporting non-1000 user environments without permission mismatches.
- Renders directly as a native window on your desktop.

Use the host compositor user's UID/GID for native display forwarding. An arbitrary different
container UID does not gain access to the host Wayland socket or X11 server: it needs separately
configured host permissions or an X11 cookie. The runner does not change Wayland socket permissions.
On Wayland desktops, prefer `./docker/run.sh wayland`; X11 windows may map successfully yet have
compositor integration problems under Xwayland. PID isolation remains enabled.

> [!NOTE]
> **Display Verification Scope**: Automated test suites (Mode D smoke tests and Mode E image
> integration gate) validate GTK 4 initialization, headless application lifecycle, and Broadway
> daemon readiness headlessly. Full visual inspection, keyboard navigation, WebKit dependency graph
> rendering, and window manager integration across physical Wayland compositors, X11 servers, and
> web browsers remain interactive verification steps requiring a host display session. Mod
> descriptions use the native GTK rich text reader.

### Mode C: Interactive Shell

```bash
./docker/run.sh shell
# or: just dev-shell
```

- Drops into an interactive Bash prompt inside the container as user `dev`.

- Container environment pre-configures `/opt/venv/bin` on `PATH`, with locked dependencies ready for
  immediate use.

- DMM CLI and developer tools are available:

  ```bash
  dmm --help
  dmm dev --help
  pytest tests/docker
  ```

### Mode D: Headless Smoke Tests

```bash
./docker/run.sh test
# or: just dev-test
```

- Runs `docker/tests/smoke_test.sh` inside the container.
- Sequentially validates:
  1. CLI entrypoint execution (`dmm --help`)
  2. PyGObject bindings for GTK 4, Libadwaita 1, and WebKitGTK 6.0
  3. Bundled Lucide icon lookup
  4. Multi-drive Steam library discovery (primary and secondary libraries)
  5. Dev plaintext keyring storage with strict `0600` permissions and atomic replacement
  6. Preexisting development credential isolation (ensures sentinel interactive keys are
     byte-for-byte preserved)
  7. Bounded real GUI application startup smoke test under an isolated headless display
     (`scripts.test_display.headless_display`)

### Mode E: Automated Image Integration Gate

```bash
just dev-integration
# or: python scripts/docker_integration.py
```

- Bounded automated integration gate testing the selected built container image (default
  `dunamodmanager-dev:latest`; override with `--image <tag>`). Every gate container uses
  `--network none`, with scratch state mounts and no application source mount:
  - Probe 1: Offline warm CLI startup (`docker run --rm --network none ... dmm --help`, verifying
    the baked application and Steam topology initialization)
  - Probe 2: Fresh scratch state container smoke test with isolated ephemeral `HOME`
  - Probe 3: Sentinel credential preservation (byte-for-byte identical, mode 0600 verified)
  - Probe 4: Comprehensive scenario lifecycle in built environment:
    - Declarative mod seeding (`update_chains`)
    - Headless GUI application activation
    - Decoded cover verification (valid PNG decoding)
    - Archive server loopback port fallback
    - Phase shift (`published`)
    - Live update detection and background download/install
    - Scenario switch to `deploy_order`
    - Separate-invocation reset and state cleanup
    - Clean application teardown
  - Probe 5: Reused scratch state warm CLI inspection verifying stability and continued credential
    preservation
  - Probe 6: Complete ephemeral resource cleanup and log retention under
    `.pytest_cache/qa/docker_integration/`

The scenario agent invokes application services; it does not operate GUI controls or establish
visual acceptance. Separate image tests cover offline editable-source refresh and Broadway cleanup
through both Docker-stop and in-container SIGTERM.

### Development Flags & Opt-Outs Forwarding

Both Compose services (`dmm-broadway` and `dmm-native`) and the runner script forward development
environment flags and opt-outs directly from the host into the container:

- `DMM_DEV_PLAINTEXT_KEYRING=0` (or `false`, `no`, `off`): Explicitly opt out of the container
  plaintext keyring fallback (`.dev_keyring.json`), delegating credential lookups to the container's
  system Secret Service. Defaults to `1` in the container when unset.
- `DMM_DEV_FAKE_API=0` (or `false`, `no`, `off`): Explicitly opt out of synthetic offline Nexus Mods
  API simulation. When falsy, the background scenario monitor and fake archive server are
  deactivated even if a declarative scenario catalog was seeded.
- In-process simulation flags (`DMM_DEV_FAKE_ARCHIVES`, `DMM_DEV_STRESS_MODS`,
  `DMM_DEV_FAKE_CONFLICTS`, `DMM_DEV_MOCK_PROTON`, `DMM_DEV_FAKE_TROUBLESHOOT`,
  `DMM_DEV_SLOW_IO_MS`) are forwarded whenever set in the host environment.
- `DMM_DISABLE_WEBKIT_SANDBOX=1`: Explicit workaround when a WebKit view fails with
  `bwrap: No permissions to create new namespace` under the host's container restrictions. For
  example, `DMM_DISABLE_WEBKIT_SANDBOX=1 ./docker/run.sh broadway`. This disables WebKit's process
  sandbox for that container session; use only with trusted content. It is unset by default and does
  not require privileged containers or shared host PID namespaces. Current mod descriptions use the
  native GTK rich text reader; the dependency graph uses WebKit.

---

## 4. Synthetic Steam Topology & Persistent State

Upon first boot (or after a reset), the container executes `docker/scenarios/seed_steam.py` to seed
a realistic multi-drive Steam topology:

1. **Primary Steam Drive**:
   - Location: `/home/dev/.local/share/Steam/`
   - Configured in `steamapps/libraryfolders.vdf`.
   - Seeded Game: Cyberpunk 2077 (App ID: `1091500`) with synthetic `.exe` and Proton prefix.
2. **Secondary Mount Drive**:
   - Location: `/mnt/secondary_drive/SteamLibrary/`
   - Configured in `libraryfolders.vdf` as a secondary library on a simulated separate drive.
   - Seeded Game: The Elder Scrolls V: Skyrim Special Edition (App ID: `489830`).

### Persistent Docker Volumes

Container state is stored in two named Docker volumes:

- **`dmm_dev_home`**: Persists `/home/dev`, including:
  - Application settings (`~/.config/dunamodmanager/`)
  - Plaintext development keyring (`~/.config/dunamodmanager/.dev_keyring.json`)
  - SQLite database, staging files, downloads, and user plugin overlays
    (`~/.local/share/dunamodmanager/`)
  - Primary Steam library and seeded games (`~/.local/share/Steam/`)
  - User tool caches (`~/.cache/`)
- **`dmm_dev_secondary`**: Persists `/mnt/secondary_drive`, including:
  - Secondary Steam library (`/mnt/secondary_drive/SteamLibrary/`)

### Workspace Mount & Cache Redirection

To protect the host repository and any host `.venv` from container modifications:

- The workspace repository is mounted **read-only** by default (`..:/workspace/dunamodmanager:ro`).
  To enable writable workspace mounts if necessary, export `DMM_MOUNT_MODE=rw`.
- Container Python and tool caches are redirected to the writable home volume:
  - `PYTHONPYCACHEPREFIX=/home/dev/.cache/pycache`
  - `RUFF_CACHE_DIR=/home/dev/.cache/ruff`
  - `PYTEST_ADDOPTS=-o cache_dir=/home/dev/.cache/pytest`
  - `DMM_QA_LOG_DIR=/home/dev/.cache/dmm_qa`

### Resetting to a Clean State

To wipe all container state, cached archives, and fake Steam libraries back to a clean slate:

```bash
just dev-reset
# or: ./docker/run.sh reset
```

This removes both `dmm_dev_home` and `dmm_dev_secondary` named volumes. The next launch will reseed
a clean synthetic environment automatically.

---

## 5. Dependency Rebuilds & Environment Maintenance

### Image-Owned Virtualenv (`/opt/venv`)

The Ubuntu 24.04 image provisions a private Python 3.14 runtime under `/opt/python` and an isolated
virtual environment at `/opt/venv`. PyGObject and Cairo are built for that interpreter against
Ubuntu's native libraries; all runtime and development dependencies come from `uv.lock`. The system
Python remains separate. The AppImage builder copies this relocatable runtime and its matching
bindings.

### Stale Image Detection

During container startup, `docker/entrypoint.sh` computes the SHA-256 hashes of the mounted
workspace dependency and project metadata (`uv.lock` and `pyproject.toml`) and compares them against
the container's build-time hashes at `/etc/dmm-docker/uv.lock.sha256` and
`/etc/dmm-docker/pyproject.toml.sha256`.

If metadata has diverged, the entrypoint emits an actionable warning:

```text
[entrypoint] WARNING: Workspace dependency metadata (uv.lock) differs from container image!
[entrypoint] Container dependencies in /opt/venv were built for a different lockfile.
[entrypoint] Please rebuild your development container image:
[entrypoint]   ./docker/run.sh build
```

or:

```text
[entrypoint] WARNING: Workspace project metadata (pyproject.toml) differs from container image!
[entrypoint] Container dependencies in /opt/venv were built for a different pyproject.toml.
[entrypoint] Please rebuild your development container image:
[entrypoint]   ./docker/run.sh build
```

### Rebuilding the Container Image

Rebuilding the container image (`just dev-build` or `./docker/run.sh build`) is required in the
following circumstances:

1. **Dependency Changes**: When external runtime or development dependencies are added, updated, or
   removed in `uv.lock` or `pyproject.toml`. The offline entrypoint refresh uses pre-bundled wheels
   and `--no-deps`; it cannot download or resolve new external dependencies offline.
2. **Build Infrastructure Changes**: When files copied into the image at build time are modified
   (`docker/Dockerfile`, `docker/entrypoint.sh`). The entrypoint executes from
   `/usr/local/bin/dmm-entrypoint.sh` inside the image root rather than the mounted workspace.
3. **Base OS & System Packages**: When system apt packages, native desktop libraries, or bundled
   fonts are altered.

`.dockerignore` excludes `.git`, `.venv`, `.pytest_cache`, `.ruff_cache`, and `.agents` from the
build context. Build duration depends on cache state, dependency downloads, and hardware; Section 10
records historical measurements for one image.

### Live Code Edits without Image Rebuilds

You do NOT need to rebuild the container image for:

- Routine application code changes under `src/dunamodmanager/`
- Scenario catalogs and scenario scripts under `docker/scenarios/`
- Smoke test definitions under `docker/tests/smoke_test.sh`
- Test suites under `tests/` and `scripts/tests/`

**Offline Source Refresh**:

- On startup, the container entrypoint refreshes package metadata and console entrypoints (`dmm`)
  completely offline using build backends pre-bundled at `/etc/dmm-docker/wheels` (`hatchling`,
  `editables`):

  ```bash
  uv pip install --no-build-isolation --find-links /etc/dmm-docker/wheels \
    --python /opt/venv/bin/python --no-deps -e /workspace/dunamodmanager
  ```

- If refresh fails for a mounted workspace (e.g. broken syntax or missing dependencies), startup
  fails closed with an error (exit code 1) rather than silently executing the baked container copy.

- Standalone container execution (without mounting a workspace) executes the baked application copy
  pre-installed at `/opt/venv`.

- Tested and verified under `--network none`.

---

## 6. Dev Keyring & Credential Security

Inside headless containers, desktop Secret Services (GNOME Keyring, KWallet) are absent.

- **In the Container**: The environment variable `DMM_DEV_PLAINTEXT_KEYRING=1` is automatically set
  by default. Nexus API keys and OAuth tokens are stored in
  `~/.config/dunamodmanager/.dev_keyring.json` with strict POSIX permissions (`0600`).
- **Atomic Persistence**: Credential updates use `atomic_replace_json` (writing to a temporary file,
  `flush`, `fsync`, and atomic `replace`), preserving existing keys and restrictive permissions
  across disk interruptions or failures.
- **Explicit Opt-Out**: Setting `DMM_DEV_PLAINTEXT_KEYRING=0` (or `false`, `off`, `no`) disables the
  plaintext keyring fallback and requires a system Secret Service.
- **Ephemeral Test Isolation**: Smoke tests (`./docker/run.sh test`) and automated integration
  checks (`scripts/docker_integration.py`) execute within isolated temporary `HOME` environments
  (`mktemp -d`), guaranteeing that preexisting interactive API keys in
  `~/.config/dunamodmanager/.dev_keyring.json` remain byte-for-byte untouched.
- **In Production**: `DMM_DEV_PLAINTEXT_KEYRING` is inactive on host systems, and regular
  installations strictly mandate the OS keyring.

---

## 7. Scenario Testing Suite (Modlist Seeder)

To test core subsystems like **Update Chains**, **Auto Version Switches & Mod Recipes**, and the
**Dependency Analyzer**, the container includes declarative scenario modlists for Cyberpunk 2077.

Every mod is self-describing, with its code, name, and description clearly stating its test intent,
setup, action, and expected outcome.

### Available Catalogs (`docker/scenarios/catalogs/`)

1. **`update_chains.yaml`**:
   - `U01 · Update Removes Dependency`
   - `U02 · Update Adds Missing Dependency`
   - `U03 · Metadata Change Only` (no new files)
   - `U04 · Metadata Change With Update` (both version & metadata change)
   - `Multiple Mains One Updated` (2x MAIN files, one updated)
   - `Main + Optionals One Updated` (MAIN + OPT A + OPT B; only OPT B updated)
   - `Optionals Only One Updated` (2x OPTIONAL files, one updated)
   - `Same Structure Auto-Switch` (silent auto-switch)
   - `Same Structure With Added File` (`archive/pc/mod/` + new `r6/tweaks/`)
   - `FOMOD Same Structure` (recipe preserved & re-applied)
   - `FOMOD Structure Changed` (triggers `RECIPE_DRIFT`)
   - `Undeployable Update Still Undeployable` (recipe cannot deploy modified structure)

2. **`dependencies.yaml`**:
   - `D01 · All Dependencies Satisfied` (requires Z11 & Z12, both installed)
   - `D02 · Missing Required Dependency` (requires Z13, uninstalled)
   - `D03 · Missing Optional Dependency` (requires Z14, with `optional_override` hook)
   - `D04a / D04b · Circular Dependency Alpha & Beta` (mutual cycle)
   - `D05 · Dependency Satisfied By Alias` (requires Z15; fulfilled by installed Z16 fork)

3. **`bisection.yaml`**:
   - `B01 / B02 · Innocent Candidates` (Case 1: False negative where no mod issues are found;
     suggests clean install/environment check)
   - `B03 · Problematic Crash Script (Culprit)` (Case 2: Isolated culprit mod causing engine
     crashes)
   - `B04 / B05 · Benign Peers` (Case 2: Innocent peers tested alongside B03)
   - `B06 / B07 · Deep Conflict Subsystems` (Case 3: Incompatible logic beyond file-level
     collisions; detected as multi-mod conflict)
   - `Z01 · RED4ext Core Framework` (Pinned framework during Stage 1)

4. **`deploy_order.yaml`**:
   - `O01 / O02 · World Textures Overlap` (Lexicographical last-wins asset priority: `0010_` vs
     `0020_`)
   - `O03 / O04 · UI Theme Replacers` (Base `0010_ui_theme.archive` overridden by Cyber HUD
     `0030_ui_theme.archive`)

5. **`recipes.yaml`**:
   - `REC01` - `REC05`: Root subfolder elevation, multi-pack subfolders, flat directory mapping,
     addon option overrides, and glob exclusions.
   - `REC06` - `REC08`: FOMOD preservation, option rename drift detection, and variant subfolder
     update drift.

### Procedural & Security Scenarios

- **`stress`**: High-scale realistic modlist simulation with configurable mod count (`--count N`,
  default: 100). Emulates major collections (e.g. 'Welcome to Night City', 'Nolvus') with core
  script frameworks, texture packs, modular FOMODs, collision hotspots, and requirement graphs.
- **`security`**: Adversarial payloads validating Zip Slip path traversal guards, zip bomb limits,
  SQL injection protection, and hostile Pango markup sanitization.

### Running Scenario Tests

Scenarios can be executed through `just` or `./docker/run.sh`:

```bash
# 0. List all available scenarios and active phase state
just scenario-list
# or: ./docker/run.sh scenario list

# 1. Seed baseline installed mods (Phase: installed)
just scenario-seed update_chains
# or: ./docker/run.sh seed --scenario update_chains

# 1b. Seed realistic procedural modlist with configurable counts (default: 100)
just scenario-seed stress --count 50
just scenario-seed stress --count 250 --force
# all seed options: just scenario-seed <name> --help

# 2. Open GUI (http://127.0.0.1:8085 on Broadway or native) to inspect baseline
just dev

# 3. Flip the simulated remote Nexus world to 'published'
#    (run `just scenario-phase` without an argument to show the current phase)
just scenario-phase published
# or: ./docker/run.sh phase --set published

# 4. In GUI, click "Check for Updates" and verify expected update behavior

# 5. Reset scenario when finished
just scenario-reset --scenario update_chains
# or: ./docker/run.sh scenario reset --scenario update_chains
# or reset entire container state:
just dev-reset
```

> [!TIP]
> The scenario runtime dynamically provisions game deployment roots under
> `~/.local/share/dmm-dev/games/<domain>` if real Steam installations are absent, and binds the
> guarded archive server dynamically to an available loopback port, ensuring reliable multi-process
> execution across separate seeder and GUI sessions.

### Automated Bisection Simulations

Run headless bisection simulations directly from the command line with `just scenario-bisect <case>`
(equivalent to `./docker/run.sh bisect --case <case>`). List every case and filter option with
`just scenario-bisect culprit --help`.

```bash
# Simulate Case 1: False negative where no mod issues are found
just scenario-bisect no_issues

# Simulate Case 2: Isolating problematic culprit mod (default case)
just scenario-bisect culprit

# Simulate Case 3: Detecting deep conflict between mods
just scenario-bisect conflict

# Simulate Stage 0: Damaged base game install triage
just scenario-bisect vanilla_damaged

# Simulate Framework Crash: Incompatible core runtime extender crash
just scenario-bisect framework_crash
```

### Offline Game-Configuration Compatibility Verifier

To validate bundled game plugin configurations end-to-end without network access or host Steam
installations, run the offline compatibility verifier (`docker/scenarios/verify_game_configs.py`).
The runner executes inside an ephemeral `--network none` container backed by RAM tmpfs mounts, using
per-game declarative catalogs under `docker/scenarios/catalogs/game_compat/` (`_common.yaml` plus
`<domain>.yaml`).

Each game run verifies portable path and `target_roots` resolution, `archive_transforms` rule
reachability and idempotency, real ZIP/TAR.GZ extraction and security guards, same-FS and cross-FS
deployment and clean undeploy, manual variant folder detection and switching, tool preset discovery,
Proton proxy DLL override probes, and troubleshooting workflow integrity.

```bash
# Verify all cataloged games
just verify-games
# or: ./docker/run.sh verify-games

# Verify every bundled non-generic plugin
just verify-games-all
# or: ./docker/run.sh verify-games --all-plugins

# Verify specific game domains
just verify-games --games cyberpunk2077 thesims4
# or: ./docker/run.sh verify-games --games cyberpunk2077 thesims4

# Emit machine-readable JSON report (to container /tmp or stdout)
./docker/run.sh verify-games --json -o /tmp/game_compat.json
./docker/run.sh verify-games --games thesims4 --json > game_compat.json
```

---

## 8. High-Scale Stress & Responsiveness Benchmarks

To safeguard the developer host from massive synthetic file operations and disk stress, benchmarks
are container-protected and run via `just` or `./docker/run.sh`.

### Engine Performance Benchmarks (`benchmark`)

Evaluates backend batch operations, filesystem symlink updates, SQLite autocommit batches,
dependency DAG topological sorting, composite Mod Recipes, and bisection scaling:

```bash
# Run all engine benchmark suites in default fast mock mode
just bench all
# or: ./docker/run.sh benchmark --suite all

# Run specific modular sub-suite with options
just bench <suite> [--count N] [--extract-mode {mock,real}] [--json]
# or: ./docker/run.sh benchmark --suite <suite> [...]

# List every suite and option
just bench all --help
```

#### Extraction Modes (`--extract-mode mock` vs `--extract-mode real`)

- **`--mock` (Default)**: Creates lightweight synthetic layout markers (~54 bytes per mod),
  accurately recording physical I/O bytes (`actual_bytes`) alongside catalog declared sizes
  (`logical_bytes`). Extraction throughput is reported as `null` to avoid conflating mock staging
  with decompression. Ideal for fast, deterministic algorithmic benchmarks.
- **`--real`**: Builds real physical ZIP archives on the fly and extracts them using production
  archive extraction pipelines (`extract_mod_to_staging`), reporting genuine uncompressed byte
  throughput in MB/s (`extraction_throughput_mb_s`).

Available sub-suites:

- `all`: Runs all engine suites sequentially.
- `core`: Batch archive extraction, filesystem symlinks, batch SQLite autocommit
  (`save_local_files_batch`), and state queries.
- `deploy-order`: Prefix discovery, DAG topological sorting, order renumbering, and staging prefix
  relinking (`archive/pc/mod/0010_*`).
- `recipes`: Mod Recipe extraction, folder mapping transformations, symlink deployment, batch DB
  persistence, and drift check.
- `bisect`: Bisection engine scaling, transitive closure DAG resolution, binary partition traversal,
  and culprit convergence ($O(\log N)$).
- `game-switch`: Multi-game context switching, database profile swap, repository cache reload, and
  roundtrip performance.

### GTK 4 Headless Responsiveness & Hitch Benchmarks (`benchmark-ui`)

Runs headless under Broadway to evaluate GTK 4 main-loop frame timing and scheduling latency using a
60 FPS heartbeat watchdog:

```bash
# Run all UI benchmark suites
just bench-ui all
# or: ./docker/run.sh benchmark-ui --suite all

# Run specific UI sub-suite
just bench-ui <suite> [--count N] [--fps 60] [--extract-mode {mock,real}] [--json]
# or: ./docker/run.sh benchmark-ui --suite <suite> [...]

# List every suite and option
just bench-ui all --help
```

#### Telemetry Semantics & Watchdog Limits

- **Main-Loop Scheduling Latency**: The heartbeat watchdog tracks GLib timeout dispatch delays
  (`delayed_ticks`, `delayed_pct`, `scheduling_delays_33ms`, `hitches_50ms`, `freezes_100ms`).
- **Rendered Display Frames**: Web browser canvas presentation and GPU display frame pacing are
  external to the container and unmeasured by the GTK timeout loop; JSON output explicitly emits
  `"rendered_frames": null`.
- **Bounded Deadlines**: Asynchronous tasks and event loops are guarded by bounded deadlines
  (`timeout_s=30s`), ensuring dropped callbacks fail with actionable diagnostics rather than hanging
  indefinitely.

Available UI sub-suites:

- `all`: Full UI benchmark pass.
- `core`: Base catalog creation, `Gio.ListStore` population, background task dispatch, and in-place
  tag updates.
- `scroll`: Smooth scrolling responsiveness on virtualized `ModColumnView`.
- `sort`: Column header sorting responsiveness across title (string), status (multisorter), and mod
  ID (numeric).
- `deploy-order`: `DeployOrderPane` chunk loading (30 items/chunk), unvirtualized smooth scrolling,
  order reset, dirty apply, and background thread relinking.
- `dep-analyzer` (alias: `dependencies`): `DependencyAnalyzerPane` mounting, overview fetch, card
  metrics, grouped boxed list rendering, unvirtualized scrolling, filter switching, and library
  re-analysis execution.
- `filter`: Live search input debounce (250ms) and category filtering under load.
- `game-switch`: Main-loop responsiveness during game selection, `GameSelected` event bus
  propagation, and full list store model `splice()`.

> [!NOTE]
> For isolated host execution without Docker, export `DMM_DEV_ALLOW_HOST=1`:
> `DMM_DEV_ALLOW_HOST=1 python docker/scenarios/benchmark_stress.py --suite all`

---

## 9. Distribution Isolation

The Docker dev environment is isolated from end-user release distributions:

- **Release Tarballs**: GitHub release workflows (`.github/workflows/release.yml`) strictly exclude
  `docker/` when building production source tarballs.
- **Release Installer (`install.sh`)**: The one-liner installs the verified release tarball. When
  run from a local checkout, the installer uses that checkout directly.
- **Repository `.gitignore`**: Ignores container runtime state and caches (`docker/.state/`,
  `docker/data/`).

---

## 10. Performance & Footprint Measurements

These are historical measurements from the initial Docker audit on Linux x86_64, tied to the exact
image below. Mutable tags may now point to newer builds; these figures do not establish acceptance
of a later image.

### Image Identity & Storage

- **Tags at measurement time**: `dunamodmanager-dev:latest` / `dunamodmanager-dev:test`
- **Image ID**: `sha256:9eb19147b2c2b8d0ff8a1e154ad5d5c55a69737459490389da886931b39d0125`
- **Uncompressed Disk Footprint**: **2,146,734,147 bytes** (~2.15 GB / 2,047.28 MB) across 12
  layers.
- **Build Context Transfer**: **8.34 MB** sent to Docker daemon (constrained by root `.dockerignore`
  excluding `.git`, `.venv`, `.pytest_cache`, `.ruff_cache`, and `.agents`).

### Build Durations (Cached vs. Uncached)

- **Fully Cached Rebuild**: **0.9s** (`docker compose build` / `./docker/run.sh build` with all 27
  build steps resolved from Docker layer cache).
- **Layer-Cached Workspace Rebuild**: **63.2s** (when `src/` changes; base OS, system packages, and
  build tools cached; workspace dependencies exported, virtualenv updated, and offline build wheels
  packaged).
- **Historical Uncached Cold Build**: **~94.7s** (historical measurement from audit report with
  complete network download of the original image dependencies and locked wheels; preserved with
  historical provenance rather than claimed as current acceptance evidence for cached environments).

### Runtime Latency & Telemetry

- **Offline Warm CLI Launch** (`docker run --rm --network none -v ... dmm --help`): **0.560s**
  median (including offline editable install refresh and Steam multi-drive topology verification).
- **Container Smoke Tests** (`./docker/run.sh test` / `docker/tests/smoke_test.sh`): **2.830s** (all
  8 sequential isolation and activation probes passed).
- **Automated Image Integration Gate** (`scripts/docker_integration.py`): **19.061s** (all 6 probes,
  18 sequential lifecycle steps passed).
- **Batch Engine Performance** (`./docker/run.sh benchmark --suite bisect --count 10`): **0.0071s**
  total elapsed (1411.2 ops/s bisection convergence).
- **GTK 4 Headless Responsiveness** (`./docker/run.sh benchmark-ui --suite core --count 2` under
  Broadway): **0.7104s** UI elapsed, 44 heartbeat samples, median P50 scheduling latency
  **16.1 ms**, 0 hitches (>50ms); rendered browser display frames reported as unmeasured (`null`).
