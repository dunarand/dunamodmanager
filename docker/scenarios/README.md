# Docker Testing Scenarios & Benchmarks

This directory contains scripts, declarative catalogs, and benchmark drivers to configure and test
synthetic topologies inside the Duna Mod Manager Docker development environment.

---

## 1. Declarative Testing Scenarios

### `seed_steam.py`

Seeds a clean-slate Steam library environment:

- **Primary Library**: `~/.local/share/Steam/`
  - Manifest and dummy structure for Cyberpunk 2077 (App ID: `1091500`).
- **Secondary Library**: `/mnt/secondary_drive/SteamLibrary/`
  - Manifest and dummy structure for The Elder Scrolls V: Skyrim Special Edition (App ID: `489830`).
- **`libraryfolders.vdf`**: Valid configuration linking both drives.

### `seed_modlist.py` & Declarative Catalogs

Orchestrates catalog-backed synthetic modlists for Cyberpunk 2077 to test update chains, staging
recipes, and dependency resolution without real Nexus API traffic.

```bash
# List available scenario catalogs and active test state
./docker/run.sh scenario list
# or directly:
python docker/scenarios/seed_modlist.py list

# Seed Scenario 1 (Update chains, file topologies, and staging recipes)
./docker/run.sh seed --scenario update_chains

# Seed procedural synthetic modlist with configurable counts (default: 100)
./docker/run.sh seed --scenario stress --count 50
./docker/run.sh seed --scenario stress --count 250 --force

# Switch the remote Nexus world to 'published' (v2 revisions & updates become visible)
./docker/run.sh phase --set published

# Switch the remote world back to 'installed'
./docker/run.sh phase --set installed

# Reset installed scenario mods and clean test cache
./docker/run.sh scenario reset --scenario update_chains
# or:
./docker/run.sh reset
```

### Catalogs (`docker/scenarios/catalogs/`)

- **`update_chains.yaml`**: Tests update chains, file topologies with single-file updates, and
  auto-switch / staging recipe rules.
- **`dependencies.yaml`**: Tests the Dependency Analyzer, graph models, and conflict resolution:
  - `D01`: All dependencies satisfied
  - `D02`: Missing required dependency (blocks deployment)
  - `D03`: Missing optional dependency (non-blocking)
  - `D04a` & `D04b`: Circular dependencies (Alpha <-> Beta)
  - `D05`: Dependency satisfied by alias (Z15 replaced by Z16 fork)
- **`bisection.yaml`**: Tests the troubleshooting bisection engine across simulated cases:
  - **Case 1 (False Negative / Clean Install)**: `B01` & `B02` (Innocent candidates; bisect down and
    find no issues).
  - **Case 2 (Culprit Mod)**: `B03` (Problematic crash script) alongside `B04` & `B05` (Innocent
    peers); converges to isolate B03.
  - **Case 3 (Deep Conflicting Mod)**: `B06` (Subsystem A) & `B07` (Subsystem B); each boots cleanly
    alone with no file collisions, but triggers multi-mod conflict when combined.
  - **Case 4 (Declarative Filter Pruning)**: `B09` (Script peer) & `B10` (Archive peer); verifies
    candidates are pruned upfront using `path_patterns: ["r6/scripts/*"]` and
    `depends_on: ["900301"]`.
- **`deploy_order.yaml`**: Tests asset load priority and symlink prefixing
  (`archive/pc/mod/*.archive`):
  - `O01` & `O02`: World textures collision (low priority `0010_` vs high priority `0020_`).
  - `O03` & `O04`: UI theme collision (base `0010_` vs cyber HUD override `0030_`).
- **`recipes.yaml`**: Tests complex staging recipes:
  - `REC01` - `REC05`: Root subfolder elevation, multi-pack subfolders, flat mapping, addon options,
    and glob exclusion filtering.
  - `REC06` - `REC08`: Option rename drift detection and variant subfolder update drift.

### Procedural Scenarios

- **`stress`**: Procedurally generates synthetic mod topologies with configurable mod counts
  (`--count N`, default 100). Generates deterministic requirement graphs, revisions, and layout
  specifications. Payloads are bounded synthetic ZIP archives; sparse declarations
  (`<sparse_bytes:N>`, `<mock_bytes:N>`) remain tiny markers and are not expanded into multi-GB
  allocations.
- **`security`**: Adversarial security payloads testing Zip Slip path traversals, zip bombs, SQL
  injection strings, and hostile Pango markup entities.

### Automated Bisection Simulation

Drives the bisection engine headlessly across simulated diagnostic cases:

```bash
# Case 1: False negative where no mod issues are found
./docker/run.sh bisect --case no_issues

# Case 2: Converge to isolate problematic culprit mod
./docker/run.sh bisect --case culprit

# Case 3: Detect deep conflict across candidate peers
./docker/run.sh bisect --case conflict

# Case 4: Declarative Path Pattern Scoping (prunes non-script mods)
./docker/run.sh bisect --case filtered_path

# Case 5: Declarative Dependency Scoping (prunes non-dependent candidates)
./docker/run.sh bisect --case filtered_dep

# Stage 0: Base game damaged triage (New Game failure)
./docker/run.sh bisect --case vanilla_damaged

# Framework Crash: Incompatible core runtime extender crash
./docker/run.sh bisect --case framework_crash
```

---

## 2. Recipe Decision Introspection (`inspect_recipes.py`)

Introspects declarative mod staging recipes to evaluate algorithmic decisions and stress
transformation throughput:

- **Variant Folder Discovery (`detect_variant_folders`)**: Detects variant option directories across
  nested and flat layouts.
- **Staging Recipe Transformations**: Validates root subfolder elevation, custom folder mappings,
  option selections, and glob exclusion filtering.
- **Deployability Audit**: Verifies `.archive` and `.xl` targets land in destination directories
  (`archive/pc/mod/`) without corrupt orphan files.
- **Unmanaged File Safety**: Validates that user custom settings and local tweaks survive
  re-extractions.
- **Update Drift Evaluation**: Tests both same-structure automatic updates (zero drift) and
  modified/renamed upstream releases (drift flagged).
- **Scale & Stress Profiling (`--stress`)**: Profiles recipe extraction, transformation, and batch
  deployment using bounded synthetic mapping fixtures (`recipe-mapping`, 128 bytes/member) through
  the real engine extraction (`extract_mod_to_staging`), recipe application
  (`apply_recipe_to_staging`), and production manager batch enable (`enable_mods_batch`). Note: this
  evaluates multi-option mapping fixtures, not full FOMOD XML/preset parser execution or
  uncalibrated multi-GB real-world collections.

```bash
# Run recipe decision inspector via container CLI
./docker/run.sh recipe-inspect

# Run recipe inspector with bounded stress profiling
./docker/run.sh recipe-inspect --stress --count 100

# Output machine-readable JSON decision log
./docker/run.sh recipe-inspect --json
```

---

## 3. Headless Performance & Main-Loop Responsiveness Benchmarks

The benchmark suite evaluates backend engine batch operations and GTK 4 main-loop scheduling
responsiveness in isolated test environments.

> [!NOTE]
> **Host Environment Protection Guard**: Benchmark scripts prevent accidental pollution of the host
> machine by requiring execution inside Docker via `./docker/run.sh ...`. To run benchmarks locally
> on a sandboxed host environment, export `DMM_DEV_ALLOW_HOST=1`.

### Workload Modes & Payload Semantics

Both benchmark drivers support two archive input modes via `--extract-mode {mock,real}` (or the
mutually exclusive `--mock` / `--real` flags):

- **`mock` (default, `--mock`)**: Builds valid ZIP archives whose declared layout members contain
  empty bytes (0 bytes per member) alongside scenario markers (`DMM_SCENARIO.txt`).
- **`real` (opt-in, `--real`)**: Builds valid ZIP archives containing bounded synthetic payloads
  (128 bytes per member for recipe fixtures; catalog declared member bytes for core batch fixtures).
  Sparse declarations (`<sparse_bytes:N>`, `<mock_bytes:N>`) remain tiny descriptive markers and are
  never inflated into multi-GB memory or disk allocations.

**Key Semantic Distinction**: Both `mock` and `real` execute the **real engine extraction**
(`core.staging.extract_mod_to_staging` / `extract_archive`) and production `ModManager` batch
staging, enable, disable, and deletion pipelines. Neither mode bypasses engine extraction or symlink
deployment.

#### Dimension and Byte Accounting

Result telemetry explicitly distinguishes declared metadata from physical file sizes on disk:

- **`declared_archive_bytes`** (legacy alias: `logical_bytes`): Sum of upstream archive sizes
  declared in scenario catalog metadata (`ScenarioFile.size_in_bytes`), representing upstream
  download dimensions (e.g. ~41.9 MB for 2 mods). Member uncompressed payload sizes are accounted
  separately under `declared_member_bytes`.
- **`declared_member_bytes`**: Sum of uncompressed member specifications parsed from layout tags.
- **`actual_staged_bytes`** (legacy alias: `actual_bytes`): Measured physical file size on disk
  using `sum(p.stat().st_size for p in staged_files)` captured immediately after staging. This
  includes the `DMM_SCENARIO.txt` marker and excludes `.dmm*` bookkeeping files.
  > [!WARNING]
  > Byte counts represent `stat().st_size` of staged payload files. They do **not** measure
  > filesystem block allocation, disk cluster usage, or decompression device throughput.
- **`archive_input_files` vs. `staged_files`**: `archive_input_files` counts member entries inside
  input ZIP archives; `staged_files` counts actual post-transformation payload files in the staging
  directory (excluding `.dmm*` bookkeeping files).

---

### 4. `benchmark_stress.py` — Engine Batch Performance Benchmark

Evaluates backend performance, database transactions, staging filesystem operations, dependency
graph building, bisection decision scaling, and multi-game context queries.

> [!NOTE]
> **Container Path Semantics**: By default, `./docker/run.sh` mounts the repository workspace
> read-only (`ro`) to protect host source files. Relative output paths (such as `-o results.json`)
> resolve against `/workspace/dunamodmanager` and fail with `EROFS` (Read-only file system). Use
> container-writable paths under `/home/dev/.cache/` (backed by the persistent `dmm_dev_home`
> volume) or stream JSON output directly on the host.

```bash
# Run all engine benchmark suites inside container (default: mock mode)
./docker/run.sh benchmark --suite all

# Run specific engine sub-suite with bounded synthetic payloads
./docker/run.sh benchmark --suite core --real --count 50

# Run repeated trials and save baseline to the persistent writable container cache:
./docker/run.sh benchmark --suite core --trials 3 --warmup 1 --json -o /home/dev/.cache/baseline.json

# Compare candidate results against baseline stored in the cache volume:
./docker/run.sh benchmark --suite core --compare /home/dev/.cache/baseline.json

# Retrieve benchmark JSON from the container cache volume to the host:
./docker/run.sh exec cat /home/dev/.cache/baseline.json > baseline.json

# Or stream benchmark JSON output directly to a host file via stdout redirection:
./docker/run.sh benchmark --suite core --trials 3 --warmup 1 --json > results.json
```

#### Available Engine Suites (`--suite`)

- **`all`** *(default)*: Executes all engine benchmark sub-suites sequentially. Sub-suite effective
  modes, dimensions, and scopes are preserved under `suites`.
- **`core`**: Base batch pipeline — real manager batch staging (`stage_mods_batch`), batch symlink
  enable (`enable_mods_batch`), deployment collision audit, dependency graph construction,
  dependency overview reanalysis, batch symlink disable (`disable_mods_batch`), batch user tags
  CRUD, and batch deletion (`delete_mods_batch`).
- **`deploy-order`**: Load priority resolution — asset discovery, symlink prefix relinking
  (`0010_*`), tier reordering, and transactional order normalization via
  `DeployOrderService.renumber_orders()`.
  > [!NOTE]
  > This suite measures order discovery, relinking, tier reordering, and index normalization. It
  > does **not** perform or claim topological DAG auto-sorting.
  >
  > *Precondition*: Requires orderable mod assets. Small counts (such as `--count 2`) with
  > framework-only mods contain no orderable files, which intentionally causes this suite to report
  > failure/inapplicability.
- **`recipes`**: Composite staging recipes — real archive extraction (`extract_mod_to_staging`),
  recipe application (`apply_recipe_to_staging`), and manager batch enable (`enable_mods_batch`).
  Measures recipe persistence, drift detection across applicable and removed mappings, and
  multi-file setup/resolution using multi-option mapping fixtures. (Does not cover full FOMOD
  XML/preset parser execution).
- **`bisect`**: Bisection decision-engine microbenchmark (`auto_deploy=False`,
  `scope: "decision_engine"`). Evaluates candidate pool discovery, transitive dependency closure
  calculation, binary partition traversal, and convergence to a planted culprit mod. Filesystem
  redeployment and troubleshooting deployment are deliberately excluded.
- **`game-switch`**: Context-query microbenchmark (`scope: "context_query"`). Multi-game database
  queries, order discovery, graph building, and collision analysis across two game contexts
  (`bench_a` and `bench_b`). Reports queries across 2 context transitions
  (`total_queried = 2 * count_per_game`). Does not simulate application switching.
- **`dependencies`** *(alias: `dep-analyzer`)*: Dependency graph construction and overview query
  reanalysis via `DependencyService.find_dependencies_overview()`.
- **`analytics`**: Modlist analytics aggregation via production
  `AnalyticsCollector.collect_game_report()`. Staging manifest scanning, category distribution,
  outlier superlatives, adaptive histogram/timeline calculation, and full report generation. Reports
  operation wall time alongside accumulated instrumented FS/DB service time.

#### Engine CLI Options

- `--count COUNT`: Target mod count to simulate (default: 100).
- `--suite SUITE`: Benchmark suite to execute (default: `all`).
- `--extract-mode {mock,real}`: ZIP input mode (default: `mock`).
- `--mock`: Extract valid ZIPs with empty layout members and scenario markers (default).
- `--real`: Extract bounded synthetic ZIP payloads (sparse declarations remain small markers).
- `--trials TRIALS`: Number of measured trials to execute and summarize (default: 1).
- `--warmup WARMUP`: Number of preliminary warmup trials to run and exclude from summary statistics
  (default: 0).
- `--compare COMPARE`: Path to baseline benchmark JSON to compare against candidate results.
- `--json`: Output structured JSON telemetry instead of ASCII table.
- `-o OUTPUT, --output OUTPUT`: Write benchmark JSON telemetry directly to file.

---

### 5. `benchmark_ui_stress.py` — GTK 4 Headless Main-Loop Responsiveness & Scheduling Benchmark

Runs headless under Broadway (`GDK_BACKEND=broadway`) or Wayland/X11 to measure GTK 4 main-loop
scheduling responsiveness, GLib dispatch latency, and UI hitches during background tasks and user
interactions.

> [!IMPORTANT]
> **Observation Boundary Notice**: The heartbeat watchdog measures
> **GLib timeout dispatch intervals**, observing main-loop scheduling delays and latency jitter.
>
> - It does **not** measure rendered display frames, GPU/compositor presentation, vsync timing, or
>   monitor refresh rate. `rendered_frames` is explicitly `null`.
> - The `--fps HZ` option sets the target **GLib heartbeat scheduling cadence in Hz** (default: 60).
>   GLib rounds integer millisecond timeouts upward:
>   - **30 Hz**: 34 ms scheduled interval (68 ms delayed-tick threshold)
>   - **60 Hz**: 17 ms scheduled interval (34 ms delayed-tick threshold)
>   - **120 Hz**: 9 ms scheduled interval (18 ms delayed-tick threshold)
> - Unobserved phases or phases with 0 samples report `observation_status: "insufficient"` with
>   unavailable (`null`) latency statistics, never claiming 0.0 ms latency.

```bash
# Run all UI benchmark suites inside container
./docker/run.sh benchmark-ui --suite all

# Run specific UI sub-suite with target scheduling cadence
./docker/run.sh benchmark-ui --suite filter --count 20 --fps 60

# Run repeated UI trials and write JSON to persistent container cache:
./docker/run.sh benchmark-ui --suite scroll --trials 3 --warmup 1 --json -o /home/dev/.cache/ui_scroll.json

# Retrieve benchmark JSON from the container cache volume to the host:
./docker/run.sh exec cat /home/dev/.cache/ui_scroll.json > ui_scroll.json

# Or stream benchmark JSON output directly to a host file via stdout redirection:
./docker/run.sh benchmark-ui --suite scroll --trials 3 --warmup 1 --json > ui_scroll.json
```

#### Available UI Suites (`--suite`)

- **`all`** *(default)*: Executes all UI benchmark sub-suites.
- **`core`**: Catalog generation, virtualized model population via a single `splice()`, background
  batch deployment threads, and in-place tag updates.
- **`scroll`**: Paced virtualized scrolling on `ModColumnView` measuring adjustment movement.
  (Measures scroll adjustment pacing, not GPU/compositor frame rendering).
- **`sort`**: Column header sorting responsiveness across title (asc/desc) and status (multisorter)
  with mixed fixture statuses.
- **`deploy-order`**: `DeployOrderPane` with real `ModManager`. Item loading, unvirtualized
  scrolling, order reorder/reset, apply via `apply_deploy_orders`, and symlink relinking.
- **`dep-analyzer`** *(alias: `dependencies`)*: `DependencyAnalyzerPane` mounting, overview fetch,
  card metrics, logical row/section validation, virtualized scrolling with visible allocation and
  paint checks, filter/search and offscreen navigation, and library reanalysis.
- **`filter`**: Application search and category facet toggling on real `MainWindow` with
  `Gtk.SearchEntry`. Changes whole search text (not paced typing) and exercises production 150 ms
  debounce and category facet checkbox. Operations:
  - `Application Search (Match)`: Sets matching search query, waits for production 150 ms debounce,
    verifies visible items.
  - `Application Search (No Match)`: Sets non-matching query, verifies empty filter outcome.
  - `Application Search (Clear)`: Clears search query, verifies full item restoration.
  - `Application Category Facet`: Toggles real category checkbox and verifies matching/non-matching
    membership.
- **`game-switch`**: Real application game selection via `MainWindow.on_game_selected`. Exercises
  real scanner, controller, profile-aware DB loading, progressive population, and callback
  completion between two distinct seeded game libraries/profiles (`Game Switch UI (A->B)` and
  `Game Switch UI (B->A)`).
  > [!NOTE]
  > Fixture mods are distributed between games (`max(3, count//2)` for context A, context B has one
  > more). Switch timings include full application controller transitions.
- **`analytics`**: Mod Analytics UI — `ModAnalyticsPane` mounting with real `ModManager`,
  asynchronous report ingestion, stack mode switching, and direct Cairo surface export via
  `CardStudioView`.
  > [!NOTE]
  > `Analytics Cairo Charts Redraw` is explicitly unmeasured/inapplicable (`status: "inapplicable"`,
  > `elapsed_s: null`) because on-screen redraw/presentation completion is not observable
  > headlessly. Direct Cairo surface export measures surface creation, not display presentation.
- **`activity-feed`**: Activity feed responsiveness — `ActivityFeedPane` mounting with real manager,
  activity ingestion (at least 50 feed items), category filter pill toggling, pagination (25
  items/page), and real card dismissal with DB persistence verification. Completion requires exact
  current-page identities/order/count, finished card construction, allocation and a fresh paint.
  Dismissal also verifies successor insertion and preservation of a nonzero scroll offset.

#### UI CLI Options

- `--count COUNT`: Number of synthetic mods to benchmark (default: 100).
- `--fps FPS`: GLib heartbeat target cadence in Hz; not rendered FPS (default: 60).
- `--suite SUITE`: UI benchmark suite to execute (default: `all`).
- `--extract-mode {mock,real}` / `--mock` / `--real`: ZIP input mode (default: `mock`).
- `--trials TRIALS`: Number of measured attempts to execute and summarize (default: 1).
- `--warmup WARMUP`: Number of preliminary warmup trials to run and exclude from summary statistics
  (default: 0).
- `--compare COMPARE`: Path to baseline benchmark JSON to compare against candidate results.
- `--json`: Output raw JSON telemetry instead of ASCII table.
- `-o OUTPUT, --output OUTPUT`: Write benchmark JSON telemetry directly to file.

---

## 4. Telemetry Schema, Timing Hierarchy & JSON Output

### Timing Hierarchy & Non-Overlapping Boundaries

Results report structured timing separating discrete operations from lifecycle and observer
overhead:

- **`session_wall_s`**: Overall wall clock duration from scenario initialization to teardown,
  including environment setup and worker/environment cleanup, excluding CLI formatting/printing.
- **`setup_wall_s`**: Wall time for procedural catalog generation, archive creation, and fixture
  registration prior to timed operations.
- **`operations_wall_s`**: Sum of discrete benchmark operation durations (excluding setup, cleanup,
  diagnostic probes and composite rows).
- **`phase_ledger`**: Disjoint observed intervals from worker import through workload return. Nested
  spans use the innermost observation; `unclassified` retains work without a named scope. This
  ledger has its own `wall_s` and excludes supervisor/display startup and result serialization. Raw
  trial ledgers remain in `trials`; they are not added to operation or subsystem totals.
- **`settle_sampling_wall_s`**: Loop observer settle time, priming, and watchdog sampling intervals.
  (May overlap elapsed rows; not additive).
- **`cleanup_wall_s` / `environment_cleanup_wall_s`**: Environment and worker teardown time.
- **Engine subsystem attribution**: `fs_accumulated_s` and `db_accumulated_s` measure elapsed time
  inside instrumented real filesystem-service and SQLite API calls. `fs_s` / `db_s` are
  compatibility aliases for those accumulated values; they are **not** a partition of operation wall
  time. The text columns are labeled **FS Accum / DB Accum**.
  - FS scopes cover extraction, staging/unstaging, deployment strategies, relink planning/execution,
    recipe application, manifest access, atomic persistence, directory size/scanning and cleanup.
    Service scopes include their validation/control work and waits; this is not pure disk-device
    time. Calls outside these boundaries remain unattributed.
  - DB scopes cover managed SQLite connection opening, execution, lazy fetch/iteration, commits,
    rollback and close. Python work between SQL calls is not assigned to DB. SQLite's own file I/O
    stays in DB; it is not also counted as FS.
  - Nested service scopes are **exclusive within each thread**, including nested scopes of the same
    subsystem. Only timing ownership is propagated to owned batch workers; unrelated background work
    and transaction/lock contexts are not propagated.
  - Worker durations accumulate across threads and may exceed operation wall time when work
    overlaps. Do not subtract their sum from wall time to infer CPU time, or interpret them as
    device utilization. `subsystem_spans` records observed scope counts; unobserved scopes stay
    `null` rather than zero.
  - Repeated trials retain raw accumulated samples and report their median/spread. Warmups and
    invalid domain outcomes are excluded. Footer totals sum displayed noncomposite operation rows,
    excluding setup/cleanup; for repeated runs those are sums of row medians, not a median total or
    additional elapsed work.
  - GUI scheduling workloads remain uninstrumented for subsystem attribution. Existing GUI-specific
    observations are unchanged.
  - Timing hooks are opt-in through a measurement context. Normal production execution does not read
    the profiling clock or take collector locks; SQLite retains its native execution/fetch path
    while disabled. The new schema and recorded instrumentation contract prevent comparing older
    uninstrumented baselines with these measurements. Use fresh matching-instrumentation baselines.

### Machine-Readable JSON Output & Runner Preambles

When executing benchmarks with `--json` via `./docker/run.sh`, or retrieving a saved file with
`./docker/run.sh exec cat ...`, container runtimes (such as Docker Compose, container entrypoint
scripts, and Broadway startup logs) may emit preamble text to stdout before the JSON object. Host
redirects in the examples capture that preamble too; parse the captured output using the extractor
below. The file written by `-o /home/dev/.cache/...` inside the container contains only JSON.

Tooling and automated consumers should either:

1. **Extract the outermost JSON object boundary `{ ... }`**: As implemented by
   `extract_benchmark_json()` in `benchmark_results.py`.
2. **Use `-o / --output <path>`**: Instructs the benchmark runner to write clean, unpolluted JSON
   telemetry directly to disk.

### Telemetry JSON Envelope Format (`schema_version: "2026-11-09.3"`)

The example shows the envelope with abbreviated metadata and summary objects.

```json
{
  "version": 1,
  "schema_version": "2026-11-09.3",
  "driver": "benchmark_stress",
  "suite": "core",
  "status": "completed",
  "parameters": {
    "requested_count": 2,
    "requested_mode": "mock",
    "effective_mode": "mock"
  },
  "provenance": {
    "driver": "benchmark_stress",
    "backend": "engine",
    "toolkit": "core",
    "renderer": "not-applicable",
    "toolkit_version": "not-applicable",
    "git_commit": "39f5fc0a...",
    "git_dirty": true,
    "python_version": "3.14.11",
    "platform": "linux",
    "image_id": null,
    "dependency_lock_hash": "8daf85ab...",
    "container": {
      "image_id": null,
      "dependency_lock_hash": "8daf85ab..."
    },
    "dev_flags": {
      "DMM_DEV_CONTAINER": "1",
      "DMM_DEV_PLAINTEXT_KEYRING": "1",
      "DMM_DEV_SLOW_IO_MS": 0,
      "extract_mode": "mock"
    },
    "seed": { "core": 42 },
    "topology_fingerprint": "9e727109..."
  },
  "dimensions": {
    "mods": 2,
    "files": 4,
    "edges": 0,
    "staged_files": 6,
    "staged_file_policy": "includes DMM_SCENARIO.txt; excludes .dmm* bookkeeping",
    "declared_layout_files": 4,
    "staged_marker_files": 2,
    "bookkeeping_files": 4,
    "declared_archive_bytes": 41943040,
    "declared_member_bytes": 6912,
    "actual_staged_bytes": 201,
    "archive_input_files": 6,
    "archive_input_member_bytes": 201,
    "archive_file_bytes": 1058,
    "archive_marker_files": 2
  },
  "timing": {
    "session_wall_s": 0.1194,
    "setup_wall_s": 0.0032,
    "operations_wall_s": 0.0515,
    "settle_sampling_wall_s": null,
    "cleanup_wall_s": 0.0038,
    "environment_setup_wall_s": 0.0103,
    "environment_cleanup_wall_s": 0.0038
  },
  "operations": {
    "Catalog Generation": {
      "count": 2,
      "unit": "mods",
      "mode": "mock",
      "phase": "setup",
      "status": "completed",
      "fs_s": null,
      "db_s": null,
      "elapsed_s": 0.0032,
      "throughput": 627.99
    },
    "Batch Staging": {
      "count": 2,
      "unit": "mods (6 files, mock)",
      "mode": "mock",
      "status": "completed",
      "actual_bytes": 201,
      "logical_bytes": 41943040,
      "extraction_throughput_mb_s": null,
      "fs_s": null,
      "db_s": null,
      "elapsed_s": 0.0163,
      "throughput": 122.7,
      "phase": "operation"
    }
  },
  "suites": {},
  "_meta": {},
  "_summary": {}
}
```

---

## 5. Repeated Trials, Warmup Exclusion & Comparison Guard

### Repeated Trials & Warmup Exclusion

When `--trials N` ($N > 1$) or `--warmup N` ($N > 0$) is specified:

1. **Fresh Isolation per Trial**:
   - Both drivers run each trial in an isolated child process via `run_isolated(...)`, with a fresh
     configuration, disposable databases/directories, a process group and an external deadline.
     Indirect database opens are confined to the fixture and closed on teardown.
   - `--timeout-s SECONDS` sets the hard per-trial deadline (default: 600), including display
     startup. Cleanup/reaping has a separate bounded allowance. Broadway runs on private Unix
     sockets owned by the supervisor, which reaps the server even after worker timeout. Native
     display requests retain their supplied backend.
   - Progress is flushed to stderr. With `-o OUTPUT`, `OUTPUT.checkpoint.json` is atomically updated
     after each attempt, retaining completed attempts and an interruption record if a later attempt
     is cancelled. Stdout remains available for the final JSON. Redirecting stdout alone does not
     enable checkpoints.
   - Fault counters are explicitly supervisor-only. Cache state is unmeasured: fresh application
     processes and cleared application caches do not imply eviction of kernel caches. The runner
     does not force global writeback with `sync()`.
2. **Warmup Exclusion**:
   - Warmup trials (`is_warmup: true`) are unconditionally excluded from summary statistics
     (`included_in_summary: false`).
   - Summary telemetry reports `trials_total`, `warmup_trials_excluded`, and
     `valid_trials_analyzed`.
3. **Statistical Aggregation**:
   - `median_s` / `elapsed_s`: Median duration across valid trials.
   - `spread_s` / `range`: Absolute range ($\max - \min$).
   - `spread`: Dictionary exposing `min`, `max`, `range`, and `iqr` (interquartile range,
     $Q_3 - Q_1$).
   - `raw_elapsed_s`: List of raw timing values from valid trials.
4. **Invalid Trial & Inapplicability Handling**:
   - Trials with failed operations or insufficient required observations are excluded from summary
     statistics.
   - Inapplicable phases (e.g. `Analytics Cairo Charts Redraw`) retain `status: "inapplicable"` and
     `elapsed_s: null`, rather than becoming completed rows with zero timing.
   - If operations have varying work counts across trials (such as bisection traversal steps),
     `counts_per_trial` records the actual count per trial and `count_semantics` notes the
     variation.
   - All executed trials (warmup, valid, and failed) are preserved in the `trials` array.

### Comparison Guard (`--compare BASELINE.json`)

`compare_benchmark_results()` and `check_benchmark_compatibility()` protect against comparing
non-comparable workloads or claiming unearned speedups across changed measurement boundaries.

#### Rejection Conditions (`IncompatibleBenchmarkError`)

A comparison is rejected with an informative error if any of the following occur:

- **Schema Version Mismatch**: Baseline lacks `schema_version` or schema version differs (e.g.,
  pre-remediation baselines cannot compare against post-remediation results).
- **Driver / Suite Mismatch**: Comparing different drivers (e.g., `benchmark_stress` vs
  `benchmark_ui_stress`) or different suites (e.g., `core` vs `recipes`).
- **Workload / Count Mismatch**: Differing mod counts or differing dimensions (`mods`, `files`,
  `edges`, `actual_staged_bytes`).
- **Mode Mismatch**: Comparing `mock` against `real`, or differing effective modes
  (`empty-payload-zip` vs `bounded-synthetic-zip`).
- **Measurement Instrumentation Mismatch**: Differing effective measurement-affecting settings or
  simulation behavior flags (such as `DMM_DEV_SLOW_IO_MS`, `DMM_DEV_FAKE_API`, or
  `DMM_DEV_STRESS_MODS`).
- **Backend / Toolkit Mismatch**: Comparing engine backend against Broadway GUI, or core toolkit
  against GTK 4.
- **Observer Cadence Mismatch**: In UI benchmarks, comparing results with differing scheduled
  cadences (e.g., 30 Hz vs 120 Hz).
- **Incomplete / Failed Runs**: Baseline or candidate has status `"failed"`, `"skipped"`, or
  `"insufficient-observation"`.
- **Unavailable Critical Provenance / Dimensions**: Missing topology fingerprint, seed, renderer, or
  suite workload dimensions.
- **Varying / Non-Constant Work**: Operations with varying work counts across trials (such as
  `count_semantics: "per-trial; elapsed samples cover varying work"`) or unavailable operation work
  counts.

#### Sampling Counts vs. Constant Domain Work Contract

Comparisons support differing sampling counts (such as a single candidate trial compared against a
3-trial baseline, or runs with 3 vs. 5 trials, or differing warmup counts) provided the domain work
per trial is constant. Baseline and candidate must perform identical constant per-operation work
(`count`), with matching schema, dimensions, topology, instrumentation, and mode. When domain work
is constant, summary statistics (median elapsed times) are compared directly. If per-trial work
varies or work counts mismatch, the comparison fail-closed guard strictly rejects the comparison.

Sampling counts describe how many measurements were taken; operation counts describe how much domain
work each measurement performed. For example, three measurements of 100 staged mods may be compared
with one measurement of the same 100 mods. Three bisection measurements that visit 8, 9, and 10
candidates have varying domain work and cannot be compared, even with another run having the same
sampling count. Retained per-trial counts and observations must agree with the declared constant
work.

Compatibility establishes semantic comparability only. Differing trial or warmup counts can change
uncertainty and cache conditioning; a single sample cannot characterize run-to-run variability. The
reported timing ratios do not establish statistically controlled speedups. Use fresh repeated
measurements with a controlled sampling and warmup protocol for performance conclusions.

> [!CAUTION]
> **Baseline Validity**: Historical single-run performance numbers are **not** comparable to results
> produced under the updated measurement boundaries. A new performance baseline requires fresh,
> verified multi-trial runs under the corrected schema.

### Decision and UI workload endpoints

Schema `2026-11-09.3` requires new matching baselines. Bisection uses deterministic fixture
identities and records a catalog-based trajectory fingerprint. `Culprit Isolation` covers scope
initialization plus natural outcome traversal, including in-memory history, with deployment
mutations guarded and session JSON persistence excluded. Extra closure probes run after convergence
as `phase: diagnostic` and do not contribute to that headline or primary operation totals. This is a
synthetic decision workflow; it does not launch the game or apply each proposed partition. Applied
rounds and session persistence require separate workloads.

GUI deployment's primary `elapsed_s`/throughput endpoint is dispatch through worker census and UI
status callback. `backend_action_s`, `validation_s` and `ui_completion_s` preserve the narrower
costs; this endpoint does not claim final paint. Deploy-order readiness retains full
model/context/allocation/paint checks while looking up each bound row once per pass.

Dependency-pane runs seed required, optional, downloaded, ignored and aliased requirements plus a
cycle when two parents are available. They disclose actual overview rows, validate visible
filter/search sections, and remove added requirements afterward. The Python pane-suite API also
accepts `fixture_kind="empty"` for explicit empty-state checks; empty scrolling remains
inapplicable.

---

## 6. Offline Game-Configuration Compatibility Verifier (`verify_game_configs.py`)

Runs headless, offline (`--network none`, RAM tmpfs) end-to-end compatibility verification for
bundled game plugins without touching host Steam libraries or user state. Each run seeds an isolated
synthetic Steam library, Proton prefix, and optional cross-filesystem secondary mount, then
verifies:

- Portable path, named `target_roots`, log directory, and `deploy_order` path resolution
- `archive_transforms` rule reachability, idempotency, and guard clauses
- Real ZIP / TAR.GZ archive extraction, traversal/symlink rejection, same-FS and cross-FS
  deployment/undeploy, and manual variant selection (`detect_variant_folders` + option switching)
- Tool preset discovery and ignored-binary filtering
- Proton proxy DLL override probe detection
- Troubleshooting workflow graph integrity

Declarative test cases live in per-game catalogs under `docker/scenarios/catalogs/game_compat/`
(`_common.yaml` for shared guard clauses plus `<domain>.yaml` per game).

```bash
# Verify all games defined in docker/scenarios/catalogs/game_compat/
just verify-games
# or directly:
./docker/run.sh verify-games

# Verify every bundled non-generic game plugin (catalog cases + common checks)
just verify-games-all
# or:
./docker/run.sh verify-games --all-plugins

# Verify specific game domains only
just verify-games --games cyberpunk2077 thesims4
# or:
./docker/run.sh verify-games --games cyberpunk2077 thesims4

# Emit structured JSON report to a writable container path (or stream via stdout)
./docker/run.sh verify-games --json -o /tmp/game_compat.json
./docker/run.sh verify-games --games thesims4 --json > game_compat.json
```

> [!NOTE]
> `verify_game_configs.py` enforces the same Host Environment Protection Guard as the benchmark
> drivers. For sandboxed host execution without Docker, export `DMM_DEV_ALLOW_HOST=1`.
