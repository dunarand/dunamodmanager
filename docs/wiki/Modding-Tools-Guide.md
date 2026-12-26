# Modding Tools Guide

**Duna Mod Manager** lets you configure and launch external modding tools—such as save editors, mesh
fitters, behavior generators, and patchers—directly from the app.

To get started, select a game and open **Game Tools** → **Modding Tools**. Use **Add Tool** for a
standalone executable. For a tool shipped in a mod, stage the mod first, then scan the library and
register the executable. Windows tools use the selected game's Proton environment and require
Protontricks.

---

## 1. Overview: What are Modding Tools?

Many popular PC games rely on standalone utilities to generate animations, edit save files, inspect
databases, or optimize load orders:

- **Save Editors** (e.g., CyberCAT for Cyberpunk 2077)
- **Animation & Behavior Generators** (e.g., FNIS, Nemesis, Pandora for Skyrim)
- **Mesh & Clothing Fitters** (e.g., BodySlide & Outfit Studio)
- **Plugin Patchers & Organizers** (e.g., xEdit, LOOT)
- **Script Compilers & Injectors** (e.g., REDscript compiler, SKSE loaders)

Because most of these tools are distributed as Windows `.exe` binaries, running them on Linux
requires executing them inside the game's existing **Steam Proton Prefix** so they can find the
game's registry keys, DirectX/Vulkan runtimes, and save folders.

---

## 2. Runtime Requirements

### Protontricks (Required for Windows `.exe` tools)

To launch Windows executables within a game's Proton environment, `dunamodmanager` utilizes
[`protontricks`](https://github.com/Matoking/protontricks) (specifically `protontricks-launch`).

#### Installation

Install `protontricks` via your distribution's package manager:

- **Arch Linux / Manjaro / EndeavourOS**:

  ```bash
  pacman -S protontricks
  ```

- **Fedora / RHEL**:

  ```bash
  dnf install protontricks
  ```

- **Debian / Ubuntu**:

  ```bash
  apt install protontricks
  ```

- **openSUSE**:

  ```bash
  zypper install protontricks
  ```

> [!IMPORTANT]
> `protontricks` must be available in your system `$PATH` (`/usr/bin/protontricks` or
> `/usr/bin/protontricks-launch`). The Modding Tools view displays a readiness banner if
> `protontricks` is not detected.

---

### Native Steam vs. Flatpak Steam

`dunamodmanager` strongly recommends using **Native Steam** (`/usr/bin/steam`) rather than Flatpak
Steam.

#### Why Native Steam is Recommended

1. **Container Isolation & Sandboxing**: Flatpak applications execute inside a Bubblewrap container.
   Flatpak Steam isolates the Steam runtime, Proton prefixes, and filesystem permissions from the
   host desktop.
2. **Protontricks Compatibility**: When Steam is installed via Flatpak, running `protontricks` from
   the host requires Flatpak permissions overrides (`flatpak override --user --filesystem=...`) and
   special D-Bus communication to bridge into the Steam container.
3. **File Verification & Path Access**: Native Steam allows `dunamodmanager` to directly read and
   manage mod symlinks, library folders, and Proton prefixes with zero IPC overhead.

> [!NOTE]
> If `dunamodmanager` detects that your game is managed by Flatpak Steam, an advisory banner is
> displayed in the Modding Tools pane. The manager will still attempt execution, but native Steam
> avoids sandbox permission conflicts. Secondary drive libraries (`libraryfolders.vdf`) are
> automatically detected for both Native and Flatpak Steam.

---

## 3. Tool Sources: Mod-Backed vs. Standalone

`dunamodmanager` supports two types of tool sources:

| Source Type | Description | File Location |
| :--- | :--- | :--- |
| **Mod-Backed Tool** | Packaged inside an installed mod downloaded from Nexus Mods or registered offsite. | `~/.local/share/dunamodmanager/staging/<game_id>/<mod_id>/` |
| **External Standalone** | Downloaded separately (e.g. from GitHub or modding sites) and placed anywhere on disk. | Arbitrary host path (e.g. `~/tools/CyberCAT/CyberCAT.exe`) |

### Automatic Tool Discovery

After staging the archive, use the scan control in **Modding Tools**. The empty view labels it
**Scan Library for Tools**. Under **Discovered Tools in Installed Mods**, find the executable you
want and click **Register Tool**.

---

## 4. Deployment Strategies: Isolated vs. Game Directory

When configuring a mod-backed tool, you can select its **Deployment Strategy**:

### 1. `isolated` (Default & Recommended for Utilities / Editors)

- **How it works**: The mod files remain exclusively inside the `dunamodmanager` staging directory.
  **Zero files or symlinks are created in the game directory.**
- **Why this matters**:
  - **Protects Steam File Verification**: Running "Verify integrity of game files" in Steam will
    never detect or delete isolated tool files.
  - **Zero Game Directory Clutter**: Standalone utilities don't clutter your game root or cause
    accidental conflicts with game updates.
  - **Clean Uninstallation**: Deleting the mod cleans up everything without leaving dangling
    symlinks or abandoned subdirectories in your game folder.
- **Recommended for**: CyberCAT, BodySlide, Outfit Studio, LOOT, xEdit, save editors, and standalone
  patchers.

### 2. `game_directory` (For Engine Hooks & Loaders)

- **How it works**: Deployed and symlinked into the game installation directory alongside ordinary
  game mods during deployment.
- **Recommended for**: Tools that must reside adjacent to the game's executable (e.g., RED4ext,
  script extenders, engine injectors).

---

## 5. Using the Modding Tools GUI

### Navigating to Modding Tools

Open **Game Tools** → **Modding Tools** in the sidebar.

![Modding Tools view showing configured Proton tools with Launch, log, edit, and delete controls alongside Recommended Modding Tools](images/dmm-modding-tools.png)

### System Readiness & Health

At the top of the pane:

- If `protontricks` is missing, an installation banner indicates the commands to install it.
- If Flatpak Steam is detected, an advisory banner suggests Native Steam.
- A button in the header bar opens the tool execution logs folder:
  `~/.local/share/dunamodmanager/logs/tools/`

### Adding or Editing a Tool

Click **"Add Tool"** in the header (or click the edit button on an existing tool card) to transition
to the in-page configuration view:

1. **Name**: Enter a human-readable title (e.g., "CyberCAT Save Editor").
2. **Source Type**: Select **"From Installed Mod"** (use the searchable picker to find installed
   mods) or **"External Standalone Binary"** (browse for any binary on disk).
3. **Executable Path**: Relative path within the mod folder (for mod-backed) or absolute filesystem
   path (for standalone).
4. **Deployment Strategy**: Choose `Isolated` or `Game Directory`.
5. **Runner**: Choose `Proton (Windows .exe)` or `Native Linux`.
6. **Command Arguments**: Optional CLI arguments (e.g., `-skipintro`).
7. **Working Directory**: Optional custom working directory (defaults to tool's directory).
8. **Pre-Launch Hook**: Toggle whether this tool should automatically execute before launching the
   game.
9. **Test Launch**: Click "Test Launch" to verify execution before saving!

![Add Modding Tool form showing Tool Identity and Source, Execution and Deployment strategy, Runtime and Hooks, and Test Launch button](images/dmm-add-modding-tool.png)

### Launching Tools

On any registered tool card:

- Click **"Launch"**: Launches the tool asynchronously. The button displays a progress spinner while
  the process starts.
- Click **Edit (pencil)**: Modify tool settings or arguments.
- Click **Delete (trash)**: Remove tool registration (does not delete the mod itself).

### Execution Logs

Every tool execution captures standard output and error streams into:

```text
~/.local/share/dunamodmanager/logs/tools/<sha256>.log
```

The filename is the SHA-256 hex digest of
`json.dumps([game_id, tool_id], separators=(",", ":")).encode("utf-8")`. Inspect these logs if a
tool fails to start or encounters a Windows runtime exception.

---

## 6. Troubleshooting Integration (`launch_tool`)

Modding tools integrate with `dunamodmanager`'s diagnostic engine (`troubleshoot.yaml`). When a
diagnostic check detects a game error that can be resolved by running a modding tool (such as
regenerating behaviors or recompiling scripts), the troubleshooter can offer a **"Launch Tool"**
action.

### Schema Example in `troubleshoot.yaml`

```yaml
entry_point: redscript_corrupted
steps:
  redscript_corrupted:
    type: resolution
    title: "Recompile REDscript Cache"
    description: "Your compiled REDscript cache is out of date. Recompile using the REDscript compiler tool."
    actions:
      - type: launch_tool
        label: "Run REDscript Compiler"
        target: "redscript_compiler"
        url: "https://www.nexusmods.com/cyberpunk2077/mods/1511"
```

Clicking the button launches the saved registration found by exact tool ID or by a preset ID with
one matching registration. If there is no matching registration, the button opens `url` when
supplied. With multiple matches, choose the intended registration in Modding Tools.

## 7. Plugin Tool Presets (`tools.yaml`)

Place `tools.yaml` beside `game.yaml`. Use `schema_version: 1`. The optional `ignored` mapping lists
`mod_ids` and `exe_names` to exclude from tool detection. The `tools` list contains presets with
these fields.

| Field | Meaning |
| :--- | :--- |
| `id`, `name` | Required strings. The ID is unique within the file and is used by `launch_targets[*].pre_launch_tools`. |
| `description`, `icon_name` | Optional tool description and icon name. |
| `match` | Optional mapping with `mod_ids`, `exe_names`, and `archive_patterns` lists for matching downloads to the preset. |
| `config.executable_path`, `config.working_dir` | Optional executable path and working directory. |
| `config.runner_type` | `proton` (default), `native`, or `custom`. |
| `config.deployment_strategy` | `isolated` (default) or `game_directory`. |
| `config.command_args` | Optional command arguments as a string. |
| `config.is_pre_launch`, `config.is_post_launch` | Optional booleans for running a registered tool before or after game launch. Each defaults to `false`. |
| `auto_register` | Optional boolean for automatic registration of a detected package whose Nexus source matches a `mod_ids` entry for the game. Defaults to `false`. |
| `url` | Optional tool download or project URL. `config.url` is also accepted when the top-level field is omitted. |

Filename and archive-name matches can suggest an executable for manual registration. Preset names,
arguments, and launch hooks for a downloaded package require a matching Nexus source or settings you
explicitly configure for that tool. Discovering a tool again preserves its saved settings.

Bundled tool `name` fields stay literal so original tool identities are preserved across languages.
Translate bundled `description` fields with `i18n:local.<key>` (owned by the sibling
`translations/en-US.json` catalog beside `tools.yaml`) or `i18n:shared.<key>` (owned by
`src/dunamodmanager/configs/plugins/generic/translations/en-US.json`).

See the
[starter tool preset](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/tools.yaml.example)
for a complete example.

### Archive utilities

- **Divinity: Original Sin 2 Definitive Edition** has presets for LSLib ConverterApp and Divine CLI.
  Choose the game format in the converter or specify it in Divine's arguments. Install Windows x64
  .NET 8 in the game's Proton prefix. ConverterApp also needs the Windows Desktop runtime. If the
  tool log reports an ICU symbol error such as `u_charsToUChars`, start DMM with
  `DOTNET_SYSTEM_GLOBALIZATION_USENLS=1` to use Windows NLS.
  [LSLib releases](https://github.com/Norbyte/lslib/releases) ·
  [.NET globalization settings](https://learn.microsoft.com/en-us/dotnet/core/runtime-config/globalization#nls)
- **American Truck Simulator and Euro Truck Simulator 2** have an SCS Game Archive Extractor preset.
  Choose the extractor release for your game version. In **Command Arguments**, pass two quoted
  paths, such as `"Z:/path to/game/base.scs" "Z:/path to/mod workspace/extracted"`. Create the
  output directory outside the game installation.
  [SCS extractor guide](https://modding.scssoft.com/wiki/Documentation/Tools/Game_Archive_Extractor)
- **Devil May Cry 5 and the Resident Evil 2 and 3 remakes** have an REtool preset. Set
  **Working Directory** to a separate workspace and pass arguments such as
  `-h "Z:/path to/file list.list" -x -skipUnknowns "Z:/path to/game/archive.pak"`. Choose the file
  list for your storefront and build, including the matching ray-tracing or legacy entry where
  applicable. [REtool guide](https://www.patreon.com/FluffyQuack/posts/retool-modding-36746173) ·
  [PAK file lists](https://github.com/Ekey/REE.PAK.Tool#platform-steam)
