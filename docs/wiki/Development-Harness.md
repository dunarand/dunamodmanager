# Development & Simulation Harness (`dunamodmanager.core.dev`)

The development and simulation harness provides centralized mock generators, simulated background
tasks, and typed developer flags to test complex GUI scenarios without requiring real Nexus Mods API
keys, live multi-gigabyte downloads, or active game installations.

---

## Architectural Invariants

1. **Zero Production Footprint**: When no developer flags are set, the harness is completely inert
   with zero performance overhead, background threads, or side-effects.
2. **Single Source of Truth**: All developer flags, hooks, and synthetic fixtures reside in
   `src/dunamodmanager/core/dev/` and are accessed via
   `from dunamodmanager.core.dev import dev_harness`.
3. **Zero Test Shims in Production**: Production classes remain agnostic of test implementations;
   testing harness hooks operate via observable state and dependency injection.

---

## Environment Variables & CLI Options

The following environment variables can be set to `"1"`, `"true"`, `"yes"`, or `"on"`
(case-insensitive) when launching DMM:

| Environment Variable | CLI Option | Description |
| :--- | :--- | :--- |
| `DMM_DEV_FAKE_DOWNLOADS=1` | — | Injects synthetic multi-gigabyte downloads (5 GB active, 25 GB queued) into the download queue with throttled chunk progression, speed metrics, pause/resume, and cancellation support. |
| `DMM_DEV_TEST_NXM=1` | `dmm dev nxm` | Dispatches a synthetic `nxm://unmanaged_game/mods/999/files/1001` link on application launch to test unmanaged game detection and the add game dialog workflow. |
| `DMM_DEV_FAKE_ACTIVITY=1` | — | Injects realistic timestamped activity feed records (deployments, conflicts, updates, demotions, archives) into the activity feed view and sidebar badge. |
| `DMM_DEV_FAKE_UPDATE=1`<br>*(or `DMM_FAKE_UPDATE=1`)* | `dmm update --simulate` | Simulates an available upstream application update in `DmmUpdateService` to test update prompts, dialogs, and changelog presentation. |
| `DMM_DEV_FAKE_API=1` | — | Activates `FakeNexusClient` routing, serving realistic synthetic metadata, file listings, and download links without making network calls. |
| `DMM_DEV_FAKE_ARCHIVES=1` | — | Enables synthetic archive and multi-step FOMOD archive generators for offline extraction and installer testing. |
| `DMM_DEV_STRESS_MODS=N` | `dmm dev stress --mods N` | Injects *N* synthetic mod records into the active library to stress-test GTK 4 list virtualization, search debouncing, and category filtering. |
| `DMM_DEV_FAKE_CONFLICTS=1` | `dmm dev conflicts` | Simulates physical, intra-mod variant, and load-order collisions in the Deployment Health view and library status badges. |
| `DMM_DEV_MOCK_PROTON=1` | `dmm dev mock-proton` | Simulates Steam app manifests, Proton prefix filesystem (`drive_c`, `pfx/version`), and Protontricks runner availability. |
| `DMM_DEV_FAKE_TROUBLESHOOT=1` | `dmm dev troubleshoot` | Injects pre-configured diagnostic issue states (crash logs, dependency breaks, missing files) into Troubleshooter preflights. |
| `DMM_DEV_SLOW_IO_MS=MS` | `dmm dev launch --slow-io-ms MS` | Warns on blocking I/O (SQLite, disk operations) exceeding *MS* milliseconds on the GTK main loop. |

---

## Common Development Scenarios

### 1. Testing Download Queue UI & Progress Bars

Test progress bars, transfer speed formatting, queue list item rendering, and batch progress
indicators with multi-gigabyte files:

```bash
DMM_DEV_FAKE_DOWNLOADS=1 dmm
```

- A 5 GB download will appear in the "Downloading" state with active progress updates and ~28.5 MB/s
  transfer speed.
- A 25 GB download will appear in the "Queued" state.
- Pausing, resuming, and cancelling jobs in the Downloads tab works smoothly and dynamically updates
  UI counters.

### 2. Testing Unmanaged Game NXM Handling

Simulate a user clicking a "Mod Manager Download" link for an unmanaged or newly installed game:

```bash
# Using CLI command:
dmm dev nxm

# Or using environment variable:
DMM_DEV_TEST_NXM=1 dmm
```

### 3. Testing Activity Feed & Notification Badges

Inspect how update notifications, branch splits, and demoted file alerts are displayed:

```bash
DMM_DEV_FAKE_ACTIVITY=1 dmm
```

- Injects 5 realistic activity records covering `UPDATE`, `MAIN`, `NEW_MAIN_BRANCH`, `FILE_DEMOTED`,
  and `FILE_ARCHIVED`.
- Automatically populates the activity counter badge on the left navigation sidebar.

### 4. Offline Nexus API Simulation

Develop and test API-driven views without a live Nexus account or API keys:

```bash
DMM_DEV_FAKE_API=1 dmm
```

- Returns high-fidelity synthetic mod details, file categories, and CDN links.
- Supports rate-limiting and network drop simulation in automated tests.

### 5. Synthetic Archive & FOMOD Testing

Generate lightweight schema-compliant FOMOD installers and mod archives on the fly:

```python
from dunamodmanager.core.dev.fixtures import (
    create_synthetic_fomod_archive,
    create_synthetic_mod_archive,
)

# Generates a valid multi-step FOMOD zip installer:
fomod_zip = create_synthetic_fomod_archive(Path("/tmp/synthetic_fomod.zip"))

# Generates a standard mod zip with DLL and INI files:
mod_zip = create_synthetic_mod_archive(Path("/tmp/synthetic_mod.zip"))
```

### 6. Mod Library Stress Testing

Benchmark GTK 4 `Gtk.ColumnView` virtualization, search debouncing, and category grouping under
massive load:

```bash
# Using CLI command:
dmm dev stress --mods 1000

# Or using environment variable:
DMM_DEV_STRESS_MODS=1000 dmm
```

- Injects 1,000 synthetic mod records with realistic titles, diversified categories, tags,
  enabled/disabled/downloaded states, and update badges.
- Allows testing smooth scrolling, instant search filtering, and memory stability without having
  1,000 actual archives installed.

### 7. Conflict Resolution & Overwrite Matrix Testing

Test the Deployment Health & Conflicts view, winner resolution, and sidebar conflict badges:

```bash
# Using CLI command:
dmm dev conflicts

# Or using environment variable:
DMM_DEV_FAKE_CONFLICTS=1 dmm
```

- Injects intentional file collisions:
  - **Physical collision**: Two competing mods overriding the same engine config file
    (`graphics_override.ini`).
  - **Intra-mod variant collision**: Mutually exclusive resolution packs (4K vs 2K) of the same mod
    enabled at once.
  - **Load-order collision**: Coexisting orderable archives.
- Allows verifying conflict badge counters, warning icons in library rows, right-click "Resolve File
  Conflict..." context actions, and interactive overwrite rule dominance selection in the Deployment
  Health view.

### 8. Proton & Steam Modding Tools Simulation

Test running Windows executables (`.exe`) via Proton without requiring an active Steam installation
or installed games:

```bash
# Using CLI command:
dmm dev mock-proton

# Or using environment variable:
DMM_DEV_MOCK_PROTON=1 dmm
```

- Emulates `protontricks` availability on PATH and provides a synthetic Proton prefix
  (`pfx/drive_c/windows/system32`, `pfx/drive_c/users/steamuser/AppData/Local`, `pfx/version`).
- Enables testing modding tools registration and launch configuration UI directly on Linux.

### 9. Troubleshooting Assistant & Diagnostic Scenarios

Test the guided Troubleshooting Assistant, preflight diagnostic checks, and bisection states without
corrupting real game files:

```bash
# Using CLI command:
dmm dev troubleshoot

# Or using environment variable:
DMM_DEV_FAKE_TROUBLESHOOT=1 dmm
```

- Injects pre-configured diagnostic issue states:
  - **Game crash logs**: Simulated `EXCEPTION_ACCESS_VIOLATION (0xC0000005)` stack trace in mod
    script hook.
  - **Deployment verification**: Missing and altered file warnings.
  - **Prerequisite dependencies**: Missing required core framework mod.
  - **Loadout conflicts**: Active competing file overwrite warning.

### 10. Main-Thread I/O Linter

Detect blocking SQLite queries or disk I/O on the GTK 4 main event loop:

```bash
# Warn on any main-thread operation taking >= 30ms:
dmm dev launch --slow-io-ms 30

# Or using environment variable:
DMM_DEV_SLOW_IO_MS=30 dmm
```

- Logs clear warning diagnostics whenever database transactions or file system scans block the GTK
  main loop beyond the specified threshold, enforcing strict UI responsiveness (Rule 2A).

### 11. Combining Scenarios

All developer flags can be combined freely:

```bash
DMM_DEV_FAKE_DOWNLOADS=1 DMM_DEV_STRESS_MODS=500 DMM_DEV_FAKE_CONFLICTS=1 DMM_DEV_MOCK_PROTON=1 dmm
```

---

## Programmatic Usage in Tests

When authoring unit or GUI tests, use `dev_harness.set_override()` to toggle simulation behavior
without modifying `os.environ`:

```python
from dunamodmanager.core.dev import dev_harness


def test_custom_activity_ui():
    dev_harness.set_override("fake_activity", True)
    try:
        # Run test with simulated activity
        ...
    finally:
        dev_harness.reset()
```

### Deterministic Download Simulation Ticks

Unit tests can step through download simulation ticks deterministically without arbitrary
`time.sleep()`:

```python
from dunamodmanager.core.dev import dev_harness


def test_download_progress(mock_downloader):
    dev_harness.inject_fake_downloads(mock_downloader)
    dev_harness.stop_simulation()  # Stop background thread

    # Execute a synchronous 0.5s simulation tick
    dev_harness.tick_simulation(mock_downloader, tick_interval=0.5)
```
