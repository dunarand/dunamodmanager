# Game Plugin Archetypes Guide

When adding out-of-the-box support for a new game to **dunamodmanager**, start from the archetype
template in
[`docs/examples/starter_plugin/`](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/README.md)
that matches the game's engine, mod loader, and filesystem behavior.

Before writing a new `game.yaml`, read the **[Game Configuration Schema](Game-Config-Schema.md)**
for field definitions and always validate locally with:

```bash
python scripts/validate_plugin.py src/dunamodmanager/configs/plugins/<domain_name>/
```

---

## Cross-Cutting Rules Across All Archetypes

### 1. Deployment Fallbacks: `symlink` vs. `copy`

All rules should default to `strategy: "hardlink"` so staging and the game directory stay
deduplicated when on the same filesystem. Pick the cross-filesystem `fallback` intentionally:

- Use **`fallback: "symlink"`** for read-only asset archives (`.pak`, `.utoc`, `.ucas`, `.bsa`,
  `.ba2`, `Data/**`, `natives/**`, shaders).
- Use **`fallback: "copy"`** whenever the engine, Wine/Proton, or a framework mutates the file at
  runtime or cannot follow POSIX symlinks cleanly:
  - Script extender / loader DLLs & INI/JSON/TOML configs (`dwmapi.dll`, `dxgi.dll`, `dinput8.dll`,
    `version.dll`, `dobby.dll`, `doorstop_config.ini`, `BepInEx/config/**`, `*.ini`, `*.toml`).
  - `.ts4script` archives in Sims-style engines or `.NET`/IL2CPP assemblies under `Mods/` when Wine
    rejects symlinked executables/libraries.
  - Native plugin/telemetry DLLs inside `bin/` folders (`bin/linux_x64/plugins/**`,
    `bin/win_x64/plugins/**`).

### 2. Case Sensitivity on Linux Hosts

Steam and Proton expose files on a case-sensitive Linux filesystem (`ext4`, `btrfs`, `xfs`):

- Verify exact executable spelling and capitalization against SteamDB or a live installation
  (`bin_ship/DAOrigins.exe`, `Outward_Defed/Outward Definitive Edition.exe`,
  `Expedition33_Steam.exe`).
- Verify Proton AppData/LocalLow/Documents folder casing (for example
  `Documents/Dying Light 2/out/logs` vs. lowercase variants, or stripped colons in Unity `LocalLow`
  names).
- Note that `deployment_rules` and `archive_transforms` glob matching is **case-insensitive** —
  always add `missing_all` guards when a game supports two loaders sharing a folder name such as
  `plugins/` vs. `Plugins/`.

### 3. Archive Transform Ordering & Root Targets

- Place specific transforms (such as `LogicMods/**`, `Content/Paks/**`, `ue4ss/**`, or native
  `modinfo.json`/`Info.json` routing) **before** broad fallback transforms (such as bare/nested
  `.pak` or bare `.dll` routing), and guard the fallback rules with `missing_all`.
- Use `to: "."` to flatten nested single files (such as wrapped `.pak`, `.scs`, or flat Tray files)
  back to staging root without creating `./`.
- Never place loose mod packs directly inside game engine folders (`GameName_Data/**`,
  `Binaries/**`, `Game/**`) when matching fallback transforms — exclude those folders in
  `missing_all`.

### 4. Dual-Platform Native Linux vs. Proton Paths

When a title ships both a native Linux binary and a Windows binary run via Proton:

- List both executables in `exe_names` (for instance `ExampleGame.x86_64` and `ExampleGame.exe`, or
  `bin/linux_x64/game` and `bin/win_x64/game.exe`).
- Include both `$XDG_DATA_HOME` / `$XDG_CONFIG_HOME` paths and Proton `%APPDATA%` / `%LOCALAPPDATA%`
  / `%USERPROFILE%` paths in `game_log_dirs` and `mod_log_dirs`.
- Keep Proton `proxy_overrides` (such as ReShade `dxgi.dll` under `bin/win_x64/`) alongside native
  rules so Proton users receive `WINEDLLOVERRIDES` guidance.
- Document alternative Proton `target_roots` or `deploy_order.output_file` overrides clearly in
  comments so users switching away from native Linux can override them cleanly via
  `~/.config/dunamodmanager/plugins/<domain>.yaml`.

### 5. `framework_onboarding` Consistency

Whenever `framework_onboarding.enabled: true` references `rule_id`, verify:

1. `rule_id` exists in `proxy_overrides`.
2. `framework_onboarding.docs_url` matches the referenced `proxy_overrides[*].url` exactly.
3. For titles where frameworks are optional (or vanilla native mods work out of the box), keep
   `proxy_overrides` populated for detection and ReShade/loader prompts while setting
   `framework_onboarding.enabled: false`.

---

## Choosing an Archetype Template

### 1. Generic / Root-Relative (`generic_game.example.yaml`)

- **Template:**
  [generic_game.example.yaml](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/generic_game.example.yaml)
- **When to use:** Games whose mods unpack directly relative to the game root directory with no
  special loader or load-order manifest.
- **Pattern:** Ignore packaging/archive/OS clutter (`fomod/**`, `*.txt`, `*.md`, `*.zip`, `*.7z`,
  `**/.DS_Store`, `__MACOSX/**`), then match `**` with `hardlink` -> `symlink`.

### 2. Unreal Engine 4 / 5 (`unreal_engine_game.example.yaml`)

- **Template:**
  [unreal_engine_game.example.yaml](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/unreal_engine_game.example.yaml)
- **When to use:** Unreal Engine 4 and 5 titles loading `.pak` (and optional UE5 IoStore
  `.utoc`/`.ucas`) packages in `<Proj>/Content/Paks/~mods/`, Blueprint mods in `LogicMods/`, and
  UE4SS under `<Proj>/Binaries/Win64/ue4ss/`.
- **Key settings:**
  - Put `copy` fallbacks on `<Proj>/Binaries/Win64/*.ini`, `ReShade.ini`, `ReShadePreset.ini`,
    `dwmapi.dll`, `dxgi.dll`, and `ue4ss/**` / `UE4SS_Signatures/**`.
  - Keep `deploy_order` (`prefix_rename`) `target_patterns` and `companion_extensions` aligned with
    whether the game actually ships IoStore `.utoc`/`.ucas` companions (omit them on classic
    UE4-only titles).
  - Order `LogicMods/**`, `Content/Paks/**`, and `ue4ss/**` transforms **above** bare/nested `.pak`
    flattening, and guard the `.pak` rule with
    `missing_all: ["**/LogicMods/**", "**/Content/Paks/**", "**/ue4ss/**"]`.

### 3. Unity + BepInEx / Thunderstore (`unity_bepinex_game.example.yaml`)

- **Template:**
  [unity_bepinex_game.example.yaml](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/unity_bepinex_game.example.yaml)
- **When to use:** Unity games modded with BepInEx 5 (Mono) or BepInEx 6 (IL2CPP) via Doorstop
  (`winhttp.dll`).
- **Key settings:**
  - Always place an explicit `BepInEx/config/**` (`fallback: "copy"`) rule **above** `BepInEx/**`
    (`fallback: "symlink"`), and set `doorstop_config.ini` `fallback: "copy"`.
  - Ignore root Thunderstore packaging files (`manifest.json`, `icon.png`, docs, nested archives)
    unless the game also loads native mods via `manifest.json` subfolders — in which case keep root
    `manifest.json` ignored and route `*/manifest.json` folders into the native mods root ahead of
    BepInEx rules.
  - Guard bare-DLL routing against `<GameName>_Data/**` and existing loader files (`winhttp.dll`,
    `doorstop_config.ini`, `.doorstop_version`).
  - Only set `thunderstore_community` if a real `https://thunderstore.io/c/<slug>/` community
    exists.

### 4. Unity Dual-Loader: MelonLoader & Unity Mod Manager (`unity_melonloader_umm_game.example.yaml`)

- **Template:**
  [unity_melonloader_umm_game.example.yaml](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/unity_melonloader_umm_game.example.yaml)
- **When to use:** IL2CPP games powered by MelonLoader / RedLoader (`version.dll` + `dobby.dll` +
  `Mods/`, `Plugins/`, `UserLibs/`, `UserData/`) or Mono games using Unity Mod Manager
  (`Info.json` + `winhttp.dll` + `<Data>/Managed/`).
- **Key settings:**
  - Use `fallback: "copy"` across `Mods/**`, `Plugins/**`, `UserLibs/**`, `UserData/**`,
    `MelonLoader/**`, `version.dll`, `dobby.dll`, `doorstop_config.ini`, and `<Data>/Managed/**`.
  - When mixing MelonLoader and BepInEx on the same game, guard BepInEx transforms against
    `MelonLoader/**`, `Mods/**`, `UserLibs/**`, `UserData/**`, `version.dll`, and `dobby.dll`.
    Remember glob patterns are case-insensitive (`plugins/**` matches `Plugins/**`).
  - Support UMM `*/Info.json` -> `Mods` and flat `Info.json` -> `Mods/{mod_title}` transforms
    cleanly.

### 5. Bethesda Creation Engine & Gamebryo (`bethesda_creation_engine_game.example.yaml`)

- **Template:**
  [bethesda_creation_engine_game.example.yaml](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/bethesda_creation_engine_game.example.yaml)
- **When to use:** Creation Engine / Gamebryo titles managing `.esm`/`.esp`/`.esl` plugins in
  `Data/` with `plugins_txt` load ordering, Script Extenders, ENB/ReShade, and external toolchains.
- **Key settings:**
  - Use `launch_targets` with both the Script Extender Proton target and a Vanilla Steam target
    (`requires_steam: true`). Prefer Steam as default only when the Script Extender uses a Steam
    proxy/binary hook instead of a standalone loader.
  - Set `full_plugin_limit` (`254` standard, `253` where the engine reserves index `FE`/`FF` or
    medium masters) and accurate `ccc_file_path` (`*.ccc`) or `hardcoded_masters`.
  - Set `fallback: "copy"` on script extender plugins, `Data/*.ini`, `Data/*.toml`, ENB binaries/INI
    files, and ReShade (`dxgi.dll`, `ReShade.ini`).
  - Pair with a **`tools.yaml`** preset covering xEdit (`FO4Edit`, `SSEEdit`, etc.),
    BodySlide/Outfit Studio, LOOT, Wrye Bash, and LOD tools while adding the script extender loader
    executable and internal helpers (e.g. `BSArch`, `LODGen`, `enbhost.exe`) to `ignored.exe_names`.

### 6. RE Engine-Style Framework & Patch PAK (`re_engine_game.example.yaml`)

- **Template:**
  [re_engine_game.example.yaml](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/re_engine_game.example.yaml)
- **When to use:** Games combining loose override folders (`natives/`), hook frameworks
  (`reframework/` + `dinput8.dll`), ReShade (`dxgi.dll`, `ReShade.ini`, `ReShadePreset.ini`), and
  numbered patch packs (`sequential_index`).
- **Key settings:**
  - Use `fallback: "copy"` on `reframework/plugins/**`, `dinput8.dll`, `dxgi.dll`, `ReShade.ini`,
    and `ReShadePreset.ini`.
  - Verify exact patch filename conventions (`re_chunk_000.pak.patch_{index:03d}.pak` vs.
    `re_chunk_000.pak.sub_000.pak.patch_{index:03d}.pak`).
  - Include `CrashDumps` / `CrashReport`, `reframework/logs`, framework logs, and `ReShade.log`
    across `game_log_dirs` and `mod_log_dirs`.
  - Place a wrapped-PAK transform (`**/*.pak` -> `.`) guarded by
    `missing_all: ["*.pak", "natives/**", "reframework/**"]` after loose-asset transforms
    (`natives/`), so archives wrapping `.pak` files in a subfolder flatten cleanly into `game_root`
    for `sequential_index` ordering.

### 7. Multi-Target & Dual-Platform Native / Proton (`multi_target_native_game.example.yaml`)

- **Template:**
  [multi_target_native_game.example.yaml](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/multi_target_native_game.example.yaml)
- **When to use:** Games deploying mods or configs into `Documents/`, `%LOCALAPPDATA%`, or
  `$XDG_DATA_HOME` / `$XDG_CONFIG_HOME` via `target_roots`, especially titles shipping both native
  Linux and Windows/Proton builds.
- **Key settings:**
  - Declare distinct `target_roots` entries cleanly and assign `target_root:` on each
    non-`game_root` rule.
  - Keep `deploy_order.output_file` aligned with the active platform target root and document the
    alternate platform override path in YAML comments.
  - List both native Linux and Proton Windows log directories (`Player.log`, `game.log.txt`, user
    mod/config folders).

---

## When to Add `tools.yaml`

Add a companion `tools.yaml` next to `game.yaml` when either applies (see the
**[Modding Tools Guide](Modding-Tools-Guide.md)**):

1. **Complex external toolchain:** Players depend on external utilities such as conflict/save/plugin
   editors (xEdit, WolvenKit, Smithbox, LSLib), mesh/animation builders (BodySlide,
   Pandora/Nemesis/FNIS), LOD generators, or load-order/script mergers (LOOT, Script Merger,
   RimSort).
2. **Loader/installer binary noise:** Popular mods or frameworks include standalone executables
   inside downloaded archives (e.g. `skse64_loader.exe`, `SMAPI.Installer`,
   `Bannerlord.BLSE.LauncherEx.exe`) that must be listed under `ignored.exe_names` /
   `ignored.mod_ids` so tool discovery never registers them as launchable external apps.
