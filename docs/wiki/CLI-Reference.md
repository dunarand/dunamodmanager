# Command-Line Interface (`dmm`) Reference

`dunamodmanager` provides a native Linux command-line interface (`dmm`) used for desktop launch and
focus, protocol URL forwarding (`nxm://`, `ror2mm://`), read-only game and mod inspection, active
download progress inspection and live streaming, finite log viewing and export, configuration checks
and starter files, application updates, and developer harness testing.

> [!NOTE]
> Mod lifecycle mutations (importing archives, staging, enabling, disabling, unstaging, version
> switching), foreground downloads, headless protocol mode, diagnostic scans (health, mod
> conflicts), streaming log follow, database queries, and CLI initialization have been removed from
> the CLI to ensure a single, robust domain operation implementation within the desktop GUI.

---

## Synopsis

```text
# Desktop launch, focus, and protocol URL forwarding
dmm [OPTIONS] [nxm://... | ror2mm://...]
dmm --focus MOD_NAME_OR_ID

# Application update management
dmm [--json] [-v] update [--check] [--changelog] [--force] [--simulate] [--replace-appimage PATH]

# Developer harnesses and simulations
dmm dev nxm|ror2mm|conflicts|mock-proton|troubleshoot
dmm dev stress --mods COUNT
dmm dev launch [--memory] [--slow-io-ms MS]

# Configuration files
dmm config validate PATH [--json]
dmm config create app [--full] [--out FILE] [--json]
dmm config create game DOMAIN [--name NAME] [--type TYPE] [--contributor] [--out PATH] [--json]

# Read-only game inspection
dmm game list [--available] [--json]
dmm game info DOMAIN [--json]

# Read-only mod inspection
dmm mod list [--game DOMAIN] [--state STATE] [--json]
dmm mod info IDENTIFIER [--game DOMAIN] [--json]

# Finite log viewing and diagnostic export
dmm log app [--level LEVEL] [--tail N] [--json]
dmm log game [--game DOMAIN] [--category engine|mod|all] [--level LEVEL] [--tail N] [--json]
dmm log export [--game DOMAIN] --out PATH [--overwrite] [--level LEVEL] [--tail N] [--json]

# Read-only active download progress inspection and streaming
dmm download status [--game DOMAIN] [--json]
dmm download watch [--game DOMAIN] [--until-idle] [--reconnect] [--json]
```

---

## Positional Arguments & Desktop Integration

| Argument | Description |
| :--- | :--- |
| `nxm://...` / `ror2mm://...` | Nexus Mods or Thunderstore protocol URL (e.g. `nxm://<game>/mods/<mod_id>/files/<file_id>?key=...`). When passed, if an active GUI instance is detected on session D-Bus, the URL is forwarded via Gio IPC and the CLI exits immediately. If no GUI instance is currently running, the desktop GUI launches with the URL. |

---

## Global Options

### `-h`, `--help`

Display command synopsis, argument descriptions, and exit.

```bash
dmm --help
```

### `--version`

Print application version string and exit.

```bash
dmm --version
```

### `-v`, `--verbose`

Enable detailed diagnostic logging on stderr. Desktop launches also keep timestamped session logs
under the configured logs directory. Headless inspection and update commands do not create
application session logs.

```bash
dmm -v
```

### `--json`

Format command output as versioned JSON on stdout. Applicable to headless commands (`update`,
`config`, `game`, `mod`, `log`, `download`). Finite commands emit one JSON envelope;
`dmm download watch --json` emits newline-delimited JSON (NDJSON) frames as progress updates arrive.

### `--focus <MOD_ID | MOD_NAME>`

Instruct an already-running instance of Duna Mod Manager to navigate to, highlight, and expand the
specified mod in the mod library table. If no instance is running, launches the GUI.

```bash
dmm --focus "TweakXL"
```

### `--cli`

Show headless command help without initializing application state.

---

## Developer Harness Commands

The `dev` subcommand configures simulation flags and launches the desktop developer harness:

| Command | Description |
| :--- | :--- |
| `dmm dev nxm` | Launch GUI with a synthetic unmanaged game NXM link. |
| `dmm dev ror2mm` | Launch GUI with a synthetic Thunderstore protocol link. |
| `dmm dev conflicts` | Simulate file collisions across mods in Deployment Health view. |
| `dmm dev mock-proton` | Simulate Steam app manifests and Proton prefix filesystems. |
| `dmm dev troubleshoot` | Inject pre-configured diagnostic issue states in Troubleshooter. |
| `dmm dev stress --mods <COUNT>` | Inject *COUNT* synthetic mod records for library virtualization benchmarking. |
| `dmm dev launch --memory` | Enable Python `tracemalloc` memory delta tracking for this process. |
| `dmm dev launch --slow-io-ms <MS>` | Log diagnostic warnings when I/O takes *MS* milliseconds or more on the GTK main loop. |

---

## Structured Output Contract (`--json`)

Finite headless commands support machine-readable JSON output via `--json`. When enabled, the
command emits exactly one JSON document on stdout, and all progress or diagnostic messages are
directed to stderr:

```json
{
  "schema_version": 1,
  "command": "game list",
  "success": true,
  "data": {
    "games": [],
    "collected_at": "2026-01-01T12:00:00+00:00",
    "consistency": "best_effort"
  },
  "warnings": [],
  "error": null
}
```

On failure, `success` is set to `false`, and `error` contains stable fields:

```json
{
  "schema_version": 1,
  "command": "game info",
  "success": false,
  "data": {},
  "warnings": [],
  "error": {
    "code": "unknown_game",
    "message": "The requested canonical game domain is unknown.",
    "details": { "game_domain": "invalid_game" }
  }
}
```

### Exit Codes

| Code | Meaning | Description |
| :--- | :--- | :--- |
| `0` | `OK` | Command completed successfully. |
| `1` | `FAILURE` | Operational failure or internal error. |
| `2` | `USAGE` | Invalid command syntax, unrecognized argument, or removed command. |
| `3` | `REFUSED` | Precondition refused (e.g. unknown game, migration required, missing parameters). |
| `130` | `SIGINT` | Process interrupted via Ctrl+C. |
| `143` | `SIGTERM` | Process terminated via SIGTERM signal. |

---

## Command Reference

### `dmm update`

Manage Duna Mod Manager application updates:

```bash
# Check for updates without applying
dmm update --check

# Check and display release notes
dmm update --check --changelog

# Force update check bypassing transient cache
dmm update --check --force

# Test updater logic using simulated release
dmm update --simulate
```

To replace a personal AppImage, approve the exact absolute path for this update. If an AppImage
manager handles the file, use that manager instead. See
[Application Updates](Application-Updates.md) for backup and recovery instructions.

```bash
image="$HOME/Applications/DMM.AppImage"
"$image" update --replace-appimage "$image"
```

### `dmm config validate`

Check a settings file, a game plugin or a directory without changing it. A directory should contain
`game.yaml`. DMM also checks its tool presets and troubleshooting workflow when present. For a
sparse override, keep the bundled game's domain as the filename so DMM can check the merged
configuration. Validation reports unknown settings even when the app preserves them.

```bash
dmm config validate ~/.config/dunamodmanager/settings.json
dmm config validate ~/.config/dunamodmanager/plugins/example.yaml
dmm config validate ./example --json
```

### `dmm config create`

Create an empty settings override or add `--full` to include all bundled defaults. The full file can
pin current defaults until the app saves a sparse override again. Use `--out` to create a reference
copy alongside an existing configuration.

```bash
dmm config create app --full --out ./defaults.json
dmm config create game example --name "Example Game" --type unity-bepinex
dmm config create game example --type unity-bepinex --contributor --out ./example
```

The default destinations are `settings.json` and `plugins/<domain>.yaml` under
`$XDG_CONFIG_HOME/dunamodmanager` (normally `~/.config/dunamodmanager`). Choose a new domain for a
user plugin. Use lowercase letters, digits, hyphens and underscores, starting with a letter or
digit. With `--contributor`, DMM creates a directory named after the domain in the current
directory, containing `game.yaml` and an empty `tools.yaml`. In this mode `--out` names the new
directory. Existing destinations are always preserved.

Templates include `generic` (the default), `unity-bepinex`, `unity-melonloader-umm`,
`unreal-engine`, `bethesda-creation-engine`, `re-engine` and `multi-target-native`. Review
executable names, path casing, deployment rules and loader assumptions before use. Set
`deployment_root` to the absolute game directory in a user plugin before running `dmm game info`.
Leave it unset in a contributor template. Fill in the Steam and mod-site identifiers where
applicable. Load ordering starts disabled.

For a start-to-finish walkthrough (creating a local config, adjusting fields, testing it, and
optionally contributing it upstream), see
[How to Add a New Game Configuration](Game-Config-Schema.md#6-how-to-add-a-new-game-configuration).

### `dmm game list` and `dmm game info`

Read-only inspection of configured and available game plugins:

```bash
# List user-configured games
dmm game list

# List all games including bundled unconfigured templates
dmm game list --available

# Replace skyrimspecialedition with the domain shown by dmm game list
dmm game info skyrimspecialedition
```

Both `dmm game list` and `dmm game info` include human-readable game metadata alongside local
artwork paths so external scripts and widgets do not have to map domains or resolve cache paths
manually:

- `display_name`: Human-readable game name from the plugin configuration.
- `cover_image_path`: Path to an existing cached game cover thumbnail/original, custom cover file,
  or local Steam library artwork (`null` if none is present locally).
- `icon_path`: Path to an existing configured custom game icon or local square Steam app icon
  (`null` if none is present locally).

Both commands stay strictly read-only and never download remote artwork or modify the cache.

### `dmm mod list` and `dmm mod info`

Read-only inspection of registered mods and archives:

```bash
# List mods for the active game
dmm mod list

# Filter the mod list by state
dmm mod list --state enabled

# Replace the example title and domain with the values for your mod
dmm mod info "Example Mod" --game skyrimspecialedition
```

### `dmm log app` and `dmm log game`

Inspect finite slices of application and game log files:

```bash
# View recent application log entries (default tail: 100)
dmm log app

# Filter by minimum log severity
dmm log app --level ERROR

# View custom tail count
dmm log app --tail 500

# View mod logs for a specific game
dmm log game --game skyrimspecialedition --category mod
```

### `dmm log export`

Export a diagnostic bundle of application and game logs to a single JSON file:

```bash
# Export application logs
dmm log export --out /tmp/dmm_logs.json

# Export application and specific game logs with overwrite
dmm log export --game skyrimspecialedition --out /tmp/dmm_logs.json --overwrite
```

### `dmm download status` and `dmm download watch`

Observe active download progress from a running Duna Mod Manager instance without launching the
desktop GUI. Both commands are game-agnostic by default (reporting all active downloads across all
games) and accept `--game DOMAIN` to filter to a single game.

```bash
# One-shot snapshot of all active downloads
dmm download status
dmm download status --json

# Stream live progress updates as NDJSON for external scripts or widgets
dmm download watch --json

# Keep watching across DMM restarts (recommended for Waybar / status-bar widgets)
dmm download watch --json --reconnect

# Filter to one game and exit automatically once its active downloads finish
dmm download watch --game skyrimspecialedition --until-idle
```

When no Duna Mod Manager instance is running, `dmm download status --json` returns a valid JSON
envelope with `"running": false`, an empty `jobs` list, and a zeroed `summary`.

#### Live Stream Envelope (`dmm download watch --json`)

Each line is a self-contained JSON object (`schema_version: 1`):

- `event`: `"snapshot"` (sent immediately on connect), `"job_updated"` (progress ticks and status
  transitions, including one-time `"Completed"`, `"Cancelled"`, and `"Error"` notifications),
  `"job_removed"`, `"shutdown"`, or `"disconnected"`.
- `running`: `true` while connected to a live instance, `false` on `"shutdown"` or `"disconnected"`.
- `summary`: Aggregate queue metrics included on every frame (`active_count`, `downloading_count`,
  `queued_count`, `paused_count`, `total_speed_bytes_per_sec`, `total_downloaded_bytes`,
  `total_bytes`, `has_unknown_total`, `progress`, `eta_seconds`). When any active download has an
  unknown total size, `has_unknown_total` is `true` and `progress`/`eta_seconds` are `null`.
- `jobs` (on `"snapshot"` / `"shutdown"` / `"disconnected"`) or `job` (on `"job_updated"`): Safe,
  sanitized transfer fields (`request_id`, `game_domain`, `mod_uid`, `file_id`, `source`, `title`,
  `filename`, `status`, `downloaded_bytes`, `total_bytes`, `progress`, `speed_bytes_per_sec`,
  `elapsed_seconds`, `eta_seconds`, `error`). Private download URLs and temporary partial paths are
  never exposed.

External applications can also connect directly to the per-user Unix domain socket at
`$XDG_RUNTIME_DIR/dunamodmanager/downloads.sock` (mode `0600`) to read the same NDJSON stream:

```bash
socat - UNIX-CONNECT:"$XDG_RUNTIME_DIR/dunamodmanager/downloads.sock" | jq --unbuffered .
```

For a complete example that combines `dmm game list --available --json` (game display names, icons,
and covers) with `dmm download watch --json --reconnect` to produce widget-ready packets, see
[`download_progress_widget.py`](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/download_progress_widget.py).

---

## Environment Variables

| Variable | Description |
| :--- | :--- |
| `NO_COLOR` | Disables ANSI color formatting in terminal output when set. |
| `XDG_DATA_HOME` | Base path for user data directory (defaults to `~/.local/share/dunamodmanager/`). |
| `XDG_CONFIG_HOME` | Base path for configuration directory (defaults to `~/.config/dunamodmanager/`). |
| `XDG_STATE_HOME` | Base path for application state (defaults to `~/.local/state/dunamodmanager/`). |
| `XDG_CACHE_HOME` | Base path for transient cache files (defaults to `~/.cache/dunamodmanager/`). |
| `XDG_RUNTIME_DIR` | Base path for the per-user download progress socket (`$XDG_RUNTIME_DIR/dunamodmanager/downloads.sock`). |
| `DMM_DOWNLOAD_SOCKET` | Optional absolute path override for the download progress Unix domain socket. |
