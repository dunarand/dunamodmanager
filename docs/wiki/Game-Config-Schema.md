# Game Configuration Guide (`game.yaml`)

`dunamodmanager` uses a modular, declarative **Game Plugin System** powered by YAML (`game.yaml`).
Each supported game defines its directory structure, mod packaging rules, deployment strategies
(such as symlinking vs. file copying), executable detection, and log locations in a clean,
human-readable format.

---

## 1. The System Base + User Overlay Architecture

To keep sane defaults maintained in version control while allowing users to customize paths on their
local machines, `dunamodmanager` uses a **System Base + User Overlay** configuration pattern.

```text
┌─────────────────────────────────────────────────────────────┐
│ Bundled System Base                                         │
│ src/dunamodmanager/configs/plugins/<domain>/game.yaml       │
│ (Maintained by the repository; read-only defaults)          │
└──────────────────────────────┬──────────────────────────────┘
                               │
                               ▼ Deep Recursive Merge
┌──────────────────────────────┴──────────────────────────────┐
│ User Local Overlay                                          │
│ ~/.config/dunamodmanager/plugins/<domain>.yaml              │
│ (Contains only local overrides like custom deployment_root) │
└──────────────────────────────┬──────────────────────────────┘
                               │
                               ▼
┌──────────────────────────────┴──────────────────────────────┐
│ Resolved Active Configuration                               │
│ (Used at runtime by GamePluginRegistry)                     │
└─────────────────────────────────────────────────────────────┘
```

### Overlay Rules

1. **Scalar values** (e.g. `deployment_root: "/mnt/games/Cyberpunk 2077"`): The user override
   replaces the default.
2. **Lists** (e.g. `exe_names`, `deployment_rules`): If overridden by the user, the user's list
   replaces the default list.
3. **Archive Transforms (`archive_transform_overrides`)**: For bundled games, edits to
   `archive_transforms` are saved as an **ID-aware patch** under `archive_transform_overrides`
   (`disabled`, `rules`, `order`, `removed`) rather than replacing the full list. Unmodified bundled
   rules continue to receive upstream updates automatically, and newly shipped bundled rules
   activate without being shadowed. Legacy full-list `archive_transforms` overrides in user files
   remain supported.
4. **Dictionaries**: Recursively merged.
5. **Sparse Saving**: When you edit game settings in the application GUI, only modified fields are
   saved to `~/.config/dunamodmanager/plugins/<domain>.yaml`.
6. **Reset to Default**: Reverting settings simply removes the user overlay file, instantly
   restoring pristine repository defaults.

---

## 2. Complete Schema Reference

Below is the complete specification for `game.yaml`.

```yaml
# =====================================================================
# Schema Specification & Identity
# =====================================================================
schema_version: 1                   # Plugin schema version (currently 1)
game_id: "Cyberpunk 2077"          # Unique internal identifier matching active_game_id
domain_name: "cyberpunk2077"        # Nexus Mods domain slug (matches nexusmods.com/<domain_name>)
display_name: "Cyberpunk 2077"      # Human-readable title displayed in the UI

# =====================================================================
# Game Paths & Executables
# =====================================================================
deployment_root: null               # Absolute game installation path (null for discovery or setup)
staging_root: null                  # Absolute custom staging directory (null for the default)
exe_names:                          # Executable names used for auto-detection and launching
  - "Cyberpunk2077.exe"
  - "bin/x64/Cyberpunk2077.exe"
preferred_exe: null                 # Optional preferred binary if multiple exist (relative to deployment root)
launch_method: "steam"              # "steam", "proton", "direct", or "native"
active_launch_target: null          # Active target ID (null defaults to auto detection)
launch_targets:                     # Optional execution targets (e.g. script extenders, mod engines, vanilla)
  - id: "loader"
    name: "Custom Mod Loader"
    executable: "loader.exe"
    runner: "proton"                # Runner: "proton", "steam", "native", "direct"
    default: true
    requires_steam: true
    command_args: ""
    working_dir: null
  - id: "vanilla"
    name: "Vanilla Game"
    runner: "steam"
steam_app_id: "1091500"             # Steam Application ID (used for Steam launching & Proton prefix discovery)
domains:                            # Storefront domain slugs (set null if not hosted on that storefront)
  nexus: "cyberpunk2077"
  thunderstore: null

# =====================================================================
# Media Artwork
# =====================================================================
cover_url: null                     # Remote URL for cover art (null defaults to Steam library artwork)
custom_cover_path: null             # Optional local image path overriding cover_url
custom_icon_path: null              # Optional local image for the Managed Games list

# =====================================================================
# Mod File Ingestion & Deployment Rules
# =====================================================================
# Optional named roots for files that deploy outside the game directory
target_roots:
  user_settings:
    label: "User Settings"
    path: "%LOCALAPPDATA%/CD Projekt Red/Cyberpunk 2077"

# Explicit deployment strategy per file path pattern
deployment_rules:
  - pattern: "*.settings"
    strategy: "copy"
    target_root: "user_settings"
  # Copy strategy: required for mods that cannot run through symlinks (e.g. CET scripts on Proton)
  - pattern: "bin/x64/plugins/cyber_engine_tweaks/mods/**"
    strategy: "copy"
  # Hardlink strategy with a symlink fallback for deployments across filesystems
  - pattern: "archive/pc/mod/*.archive"
    strategy: "hardlink"
    fallback: "symlink"
  - pattern: "r6/**"
    strategy: "symlink"
  # Ignore strategy: exclude junk or metadata files
  - pattern: "fomod/**"
    strategy: "ignore"
  - pattern: "*.txt"
    strategy: "ignore"
  - pattern: "**/.DS_Store"
    strategy: "ignore"
  - pattern: "**/Thumbs.db"
    strategy: "ignore"
  - pattern: "**"
    strategy: "ignore"

# User-permitted top-level directories that bypass unrecognized folder warnings
allowed_custom_folders: []

# =====================================================================
# Diagnostic Log Directories (Portable Tokens Supported)
# =====================================================================
# Game engine crash reports and base logs
game_log_dirs:
  - "%LOCALAPPDATA%/REDEngine/ReportQueue"
  - "%LOCALAPPDATA%/CD Projekt Red/Cyberpunk 2077"
  - "%LOCALAPPDATA%/Temp"

# Mod and framework logs (relative to deployment root or environment tokens)
mod_log_dirs:
  - "bin/x64/plugins/cyber_engine_tweaks"
  - "red4ext/logs"
  - "red4ext/plugins"
  - "r6/logs"
  - "r6/logs/mods"

# Deploy order definition for engine asset priority
deploy_order:
  enabled: true
  strategy: "plugins_txt"         # Strategies: "prefix_rename", "plugins_txt", "sequential_index", "text_lines", "xml_manifest", "lsx_manifest", "none"
  rule: "last_wins"               # "last_wins" (higher index wins) or "first_wins"
  target_patterns:
    - "Data/*.esm"
    - "Data/*.esp"
    - "Data/*.esl"
  step_size: 10                   # Index spacing between mods
  plugins_txt_path: "%LOCALAPPDATA%/Skyrim Special Edition/plugins.txt"
  loadorder_txt_path: "%LOCALAPPDATA%/Skyrim Special Edition/loadorder.txt"
  ccc_file_path: "Skyrim.ccc"     # Optional Creation Club plugin list
  data_subdir: "Data"             # Plugins directory (default: "Data")
  prefix_active_asterisk: true    # True for SSE/FO4/Starfield (*Plugin.esp), False for FNV/FO3/Oblivion
  sync_file_timestamps: false     # True for legacy engines requiring mtime-based load order
  light_plugins_supported: true   # True if engine supports ESL/ESPFE (4096 limit)
  medium_plugins_supported: false
  bethesda_header_format: "classic" # Use "starfield" for Starfield light, medium, and update flags
  full_plugin_limit: 254
  light_plugin_limit: 4096
  medium_plugin_limit: 256
  hardcoded_masters:
    - "Skyrim.esm"
    - "Update.esm"
    - "Dawnguard.esm"
    - "HearthFires.esm"
    - "Dragonborn.esm"
  optional_masters: []            # Implicitly loaded content to include when installed

# Proxy DLL loaders requiring Proton WINEDLLOVERRIDES
proxy_overrides:
  - id: "cet"
    name: "Cyber Engine Tweaks"
    target_dll: "version"
    override_type: "native,builtin"
    probe_patterns:
      - "bin/x64/version.dll"
    mod_ids:
      - "107"

# Optional Framework Onboarding Card for framework-centric games (e.g. BepInEx)
framework_onboarding:
  enabled: false
  rule_id: ""
  title: ""
  description: ""
  docs_url: ""

# Declarative archive restructuring rules compiled into persistent Mod Recipes
archive_transforms:
  - id: "cp2077_root_archive_routing"
    name: "REDengine Archive Routing"
    description: "Routes bare root .archive and .xl files into archive/pc/mod."
    unwrap_single_folder: true
    when:
      has_any:
        - "*.archive"
        - "*.xl"
      missing_all:
        - "archive/**"
        - "bin/**"
        - "r6/**"
        - "red4ext/**"
        - "mods/**"
        - "engine/**"
    route:
      - match: "*.archive"
        to: "archive/pc/mod"
      - match: "*.xl"
        to: "archive/pc/mod"

# Internal schema revision for automatic migrations
internal_version: 3
```

---

## 3. Field Descriptions

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `schema_version` | `integer` | Yes | Plugin schema version. Use `1`. |
| `game_id` | `string` | Yes | Unique internal identifier used across the database and settings. |
| `domain_name` | `string` | Yes | The game's slug on Nexus Mods. Used for API queries and mod lookups. |
| `display_name` | `string` | Yes | Clean human-readable title shown in menus, sidebars, and banners. |
| `deployment_root` | `string \| null` | No | Absolute path to the game installation directory. Bundled configs should set this to `null`. |
| `staging_root` | `string \| null` | No | Absolute path to a custom staging directory. Use `null` for the default staging location. |
| `target_roots` | `object \| list[object]` | No | Named deployment roots, keyed by ID in a mapping or supplied as a list of entries with an `id`. Each entry has a `label` and an optional portable `path`. A missing or null path uses the game installation directory. |
| `exe_names` | `list[string]` | No | Executable filenames (or relative paths) checked to verify game presence. |
| `preferred_exe` | `string \| null` | No | Explicit executable to launch when multiple candidates exist in `exe_names`. |
| `launch_method` | `string` | No | `"steam"` (default) uses `steam://rungameid/<id>`. `"proton"` requires a Steam App ID and launches through ProtonExecutionService. `"direct"` and `"native"` run a native Linux executable. With no preferred executable, the launcher checks the configured names for an installed native executable. |
| `active_launch_target` | `string \| null` | No | Target ID of the active launch target, or `null` for automatic loader/vanilla resolution. |
| `launch_targets` | `list[object]` | No | Declarative launch targets (`id`, `name`, `runner`, `executable`, `command_args`, `working_dir`, `steam_app_id`, `default`, `requires_steam`, `env_vars`, `pre_launch_tools`). `pre_launch_tools` is an ordered list of unique, nonempty `tools.yaml` preset IDs required before this target; see [launch hooks](https://github.com/dunarand/dunamodmanager/blob/main/docs/game_launch_hooks.md#target-requirements). |
| `steam_app_id` | `string \| null` | No | Steam App ID for Steam launching and Proton prefix detection. Quote the ID in YAML. |
| `steam_native_depot` | `string \| null` | No | Steam depot ID that identifies the native build for runtime-dependent paths. Quote the ID in YAML. |
| `cover_url` | `string \| null` | No | Optional remote CDN URL for banner artwork. By default `null`, which uses the Steam library artwork. |
| `custom_cover_path` | `string \| null` | No | Local image path that overrides the cover artwork. |
| `custom_icon_path` | `string \| null` | No | Local PNG, JPEG, or WebP icon for the Managed Games list. Missing or unreadable icons fall back to the local Steam App Icon when available, then to a generic game icon. Relative paths resolve from the game directory. |
| `domains` | `object` | No | Mapping of storefront keys (`nexus`, `thunderstore`) to their domain/community slug or `null` when the game is not hosted on that storefront. |
| `thunderstore_community` | `string \| null` | No | *(Deprecated)* Legacy Thunderstore community slug; use `domains.thunderstore` instead (kept only for legacy user overlay migration). |
| `deployment_rules` | `list[object]` | No | Ordered rules with a glob `pattern`, a `strategy`, and optional `fallback` and `target_root` fields. |
| `allowed_custom_folders` | `list[string]` | No | Top-level folder names exempted from unrecognized folder checks. |
| `game_log_dirs` | `list[string]` | No | Paths to engine crash dumps and error logs. Supports portable tokens. |
| `mod_log_dirs` | `list[string]` | No | Paths to mod framework logs (e.g. script extenders). Supports portable tokens. |
| `deploy_order` | `object` | No | Asset load priority configuration (`enabled`, `strategy`, `rule`, `target_patterns`, `prefix_format`, `step_size`). |
| `proxy_overrides` | `list[object]` | No | Declarative proxy DLL rules (`id`, `name`, `target_dll`, `override_type`, `probe_patterns`, `url`, `mod_ids`) for Proton DLL overrides. |
| `framework_onboarding` | `object` | No | Onboarding card configuration (`enabled`, `rule_id`, `title`, `description`, `docs_url`) referencing a `proxy_overrides` rule. |
| `archive_transforms` | `list[object]` | No | Declarative archive restructuring rules (`id`, `name`, `description`, `unwrap_single_folder`, `enabled`, `when`, `route`) compiled into Mod Recipes. Rules are evaluated in order and stop at the first match; set `enabled: false` to disable a rule without removing it. |
| `archive_transform_overrides` | `object` | No | User-overlay patch over bundled `archive_transforms` (`disabled`: bundled rule IDs to disable, `rules`: custom rules or per-ID overrides of bundled rules, `order`: optional evaluation order by rule ID, `removed`: bundled rule IDs to omit). Custom rules without an explicit `order` run before bundled rules. |
| `internal_version` | `integer` | No | Schema version number used for internal migrations. |

Archive transform destinations can use `{thunderstore_package}` for the case-preserving
`Namespace-Name` used by some loaders. DMM resolves it from the saved Thunderstore identity or a
versioned Thunderstore ZIP filename and skips routes using the token when neither supplies a package
name.

---

## 4. Deployment Strategies Explained

`dunamodmanager` supports four deployment strategies:

- **`hardlink`**: Creates a hard link to the staged file when the staging and target directories
  support it. Set `fallback` to `symlink` (the default) or `copy` for deployments where hard links
  cannot be used, such as across filesystems.
- **`symlink`** *(Recommended)*: Creates standard symbolic links from the game directory to the
  staged mod files in `~/.local/share/dunamodmanager/staging/<game_id>/<mod_id>/`.
  - **Advantages**: Instantaneous deployment, consumes 0 extra disk space, instant undeployment.
- **`copy`**: Copies the file physically into the game directory.
  - **Use Case**: Necessary for certain mod frameworks (e.g. Cyber Engine Tweaks Lua scripts on
    Wine/Proton) where the runtime cannot traverse symlinks across filesystems or Wine drive
    mappings.
- **`ignore`**: Omits matching files from deployment entirely (e.g. readmes, images, metadata
  files).

The first matching rule sets the strategy and destination. Omit `target_root` or use `game_root` to
deploy into the installation directory. To deploy into another directory, set `target_root` to an ID
declared in `target_roots`. Use `ignore` rules before any catch-all pattern to exclude files from
deployment.

For a game with Proton and native data layouts, keep the existing deployment target ID tied to its
original runtime. Use `proton_path` with `native_target` when that ID was Proton, or `native_path`
with `proton_target` when it was native. The alternate ID names a separate root with its own `path`.
An explicit `path` on the rule's target root pins the deployment location for both runtimes.
Manifest strategies can use `proton_output_file` and `native_output_file` to match those layouts. An
explicit `output_file` takes precedence.

An explicitly selected DMM Proton or native launch target determines the layout. For Steam launches,
DMM checks the game's Steam Play selection, then the installed depot if configured, then the
installed native executable. DMM uses the physical target IDs in its deployment records to move
active managed files when synchronizing the manifest or preparing a launch for a game without a
managed manifest.

---

## 5. Portable Path Tokens

Games running under Wine or Proton often store logs and user data inside the Proton prefix
(`pfx/drive_c/users/steamuser/...`). Because absolute paths vary between machines and Steam library
locations, always use **portable tokens**:

| Token | Windows Environment Target | Proton / Linux Target |
| :--- | :--- | :--- |
| `%LOCALAPPDATA%` | `C:\Users\<user>\AppData\Local` | `<prefix>/drive_c/users/steamuser/AppData/Local` |
| `%APPDATA%` | `C:\Users\<user>\AppData\Roaming` | `<prefix>/drive_c/users/steamuser/AppData/Roaming` |
| `%PROGRAMDATA%` | `C:\ProgramData` | `<prefix>/drive_c/ProgramData` |
| `%USERPROFILE%` | `C:\Users\<user>` | `<prefix>/drive_c/users/steamuser` |
| `%TEMP%` | `C:\Users\<user>\AppData\Local\Temp` | `<prefix>/drive_c/users/steamuser/AppData/Local/Temp` |

Native Linux paths can use the following tokens in either `$VAR` or `${VAR}` form. These tokens work
for log directories and named target root paths.

| Token | Fallback when unset |
| :--- | :--- |
| `$HOME` | User's home directory |
| `$XDG_DATA_HOME` | `$HOME/.local/share` |
| `$XDG_CONFIG_HOME` | `$HOME/.config` |
| `$XDG_STATE_HOME` | `$HOME/.local/state` |
| `$XDG_CACHE_HOME` | `$HOME/.cache` |

Relative paths (e.g. `r6/logs`, `red4ext/logs`) are automatically resolved relative to the game's
`deployment_root`.

---

## 6. How to Add a New Game Configuration

Adding support for a new game requires no Python programming for standard mod setups. You can create
a working local configuration with the `dmm` CLI, test it against your installation, and optionally
contribute it so everyone gets built-in support.

Before starting, pick the starter template that best matches your game's engine and mod loader:
`generic` (default), `unity-bepinex`, `unity-melonloader-umm`, `unreal-engine`,
`bethesda-creation-engine`, `re-engine`, or `multi-target-native`. See the
**[Plugin Archetypes Guide](Plugin-Archetypes-Guide.md)** for engine-specific conventions.

### Step 1: Create a Local Config via CLI

Generate a starter configuration in your user plugins folder
(`~/.config/dunamodmanager/plugins/<domain>.yaml`, or under `$XDG_CONFIG_HOME` if set):

```bash
dmm config create game example --name "Example Game" --type unity-bepinex
```

Replace:

- `example` with a unique lowercase domain slug (letters, digits, hyphens, and underscores, starting
  with a letter or digit). If the game is on Nexus Mods, use its URL slug.
- `"Example Game"` with the game's display name.
- `unity-bepinex` with the closest starter template (`generic` is used if you omit `--type`).

> [!NOTE]
> DMM never overwrites an existing config file. Choose a new domain if the filename already exists
> or if the game is already bundled.

### Step 2: Adjust the Necessary Fields

Open `~/.config/dunamodmanager/plugins/example.yaml` in your editor and update the fields for your
installation:

- **`deployment_root`**: Set this to the absolute path of your game installation directory (for
  example, `"/home/you/.local/share/Steam/steamapps/common/Example Game"`).
- **`exe_names`**: Replace the placeholder executable name(s) with the actual game binary path(s)
  relative to `deployment_root`. Match exact capitalization for Linux filesystems.
- **`launch_method`**: Set to `"steam"`, `"proton"`, `"direct"`, or `"native"`.
- **`steam_app_id`**: Set to the game's Steam App ID as a quoted string (for example, `"123456"`),
  or leave `null` for non-Steam games.
- **`domains`**: Set `nexus` and/or `thunderstore` to the game's storefront slug, or `null` if it is
  not hosted there.
- **`deployment_rules`, `archive_transforms`, and log directories**: Review the template's folder
  paths, file patterns, and loader assumptions against a real mod archive and your game directory.
  Use `fallback: "copy"` for configs or DLLs that Proton/Wine or the game modifies at runtime.
- **Optional local paths**: Leave `staging_root`, `preferred_exe`, `custom_icon_path`, and
  `custom_cover_path` as `null` unless you specifically need them.

See [Section 2: Complete Schema Reference](#2-complete-schema-reference) above for all available
keys.

### Step 3: Test Your Configuration

1. Validate the YAML file offline:

   ```bash
   dmm config validate ~/.config/dunamodmanager/plugins/example.yaml
   ```

   Fix any reported errors and re-run until validation succeeds.

2. Confirm DMM can read and resolve the game from the CLI:

   ```bash
   dmm game list
   dmm game info example
   ```

3. Open DMM (`dmm`), check **Managed Games**, and verify the game shows up with the expected name
   and installation directory.

4. Test the real workflow: launch the game, then install, enable, disable, and uninstall a sample
   mod. Check deployment paths, **Deployment Health**, and **Game Logs** if files do not land where
   expected, then adjust your YAML and re-validate.

### Step 4: Contribute Your Config (Optional)

Once your local config works cleanly, you can contribute it as a built-in plugin under
`src/dunamodmanager/configs/plugins/<domain>/`.

1. **Create the plugin directory** inside your fork of the repository. You can either scaffold it
   with the CLI:

   ```bash
   dmm config create game example --name "Example Game" --type unity-bepinex \
     --contributor --out src/dunamodmanager/configs/plugins/example
   ```

   (This creates `game.yaml` and an empty `tools.yaml`.) Then copy your adjusted rules and metadata
   into `game.yaml` — or copy your tested `~/.config/dunamodmanager/plugins/example.yaml` directly
   to `src/dunamodmanager/configs/plugins/example/game.yaml`.

2. **Remove machine-specific fields** so the config works on any user's computer:

   - Set `deployment_root: null` (required — do not commit your personal install directory).
   - Set `staging_root: null`.
   - Set `custom_icon_path: null` and `custom_cover_path: null`.
   - Reset `preferred_exe: null` unless every installation genuinely needs a specific relative path.
   - Replace any hardcoded `/home/<user>/...` paths in `target_roots`, `game_log_dirs`, or
     `mod_log_dirs` with portable tokens (`%LOCALAPPDATA%`, `$XDG_DATA_HOME`, etc.) or paths
     relative to `deployment_root`.
   - Verify `game_id`, `domain_name`, and the directory name are consistent, and confirm
     `steam_app_id` and `domains` are accurate.
   - Optionally add `tools.yaml` for third-party tools or `troubleshoot.yaml` for diagnostic checks.
     See the **[Troubleshooter Configuration Guide](Troubleshooter-Schema.md)** for details.

3. **Validate the contributor plugin directory**:

   ```bash
   # Validate with the dmm CLI:
   dmm config validate src/dunamodmanager/configs/plugins/example

   # Or, inside a repository dev environment:
   python scripts/validate_plugin.py src/dunamodmanager/configs/plugins/example/
   python scripts/validate_plugin.py --all
   ```

4. **Open a pull request** on GitHub against `main`. Include a brief note on the game, which starter
   template you used, and what you tested (launching the game, plus installing, enabling, disabling,
   and uninstalling a sample mod). Once merged, the game will be supported out-of-the-box for all
   `dunamodmanager` users.

---

## 7. How Users Customize Configurations Locally

Users do not need to edit repository files. Local customizations are managed in
`~/.config/dunamodmanager/plugins/`:

1. **Via the Application UI**:
   - Open **Preferences** (`Ctrl+,`) → **Games**.
   - Expand your game, configure **Deployment Directory**, and click **Edit Advanced Settings** to
     edit pattern rules, archive transforms, and skip-deployment patterns.

   ![Game configuration Deployment tab showing deployment rules, archive transform rules, and skip-deployment patterns](images/dmm-game-config-deployment.png)

2. **Via Manual YAML Override**:
   - Create `~/.config/dunamodmanager/plugins/<domain>.yaml`.

   - Add only the fields you wish to change:

     ```yaml
     deployment_root: "/home/user/Games/CustomInstall/Cyberpunk 2077"
     preferred_exe: "bin/x64/Cyberpunk2077.exe"
     ```

   - `dunamodmanager` will automatically merge your sparse override on top of the default preset.
