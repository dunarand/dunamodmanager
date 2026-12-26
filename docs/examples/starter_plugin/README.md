# Starter Game Plugin Templates

This directory contains annotated example configuration templates for adding out-of-the-box support
for a new game to **dunamodmanager**.

Game support in `dunamodmanager` is declarative and plugin-driven via YAML files. Start from the
archetype template closest to your target game's engine and modding ecosystem.

---

## Archetype Templates (`*_game.example.yaml`)

| Template | Best For | Key Features Demonstrated |
| :--- | :--- | :--- |
| [generic_game.example.yaml](generic_game.example.yaml) | Simple root-relative loose mods | Minimal ignore rules + catch-all deployment |
| [unreal_engine_game.example.yaml](unreal_engine_game.example.yaml) | Unreal Engine 4/5 (`~mods/`, `LogicMods/`, UE4SS) | `prefix_rename` IoStore load ordering, ReShade/UE4SS overrides, ordered transforms |
| [unity_bepinex_game.example.yaml](unity_bepinex_game.example.yaml) | Unity + BepInEx / Thunderstore | `BepInEx/config/**` & `doorstop_config.ini` `copy` fallback, `winhttp` onboarding |
| [unity_melonloader_umm_game.example.yaml](unity_melonloader_umm_game.example.yaml) | Unity IL2CPP MelonLoader or Unity Mod Manager | MelonLoader `version.dll` + `dobby.dll` copy fallbacks, case-safe UMM `Info.json` transforms |
| [bethesda_creation_engine_game.example.yaml](bethesda_creation_engine_game.example.yaml) | Bethesda Creation Engine / Gamebryo | `plugins_txt` ordering, Script Extender launch targets, ENB/ReShade copy rules, paired `tools.yaml` |
| [re_engine_game.example.yaml](re_engine_game.example.yaml) | Capcom RE Engine-style (`natives/`, REFramework) | `sequential_index` patch `.pak` numbering, wrapped `.pak` flattening, `dinput8` onboarding |
| [multi_target_native_game.example.yaml](multi_target_native_game.example.yaml) | Dual-platform Linux/Proton or `Documents`/`AppData` games | `target_roots`, native + Proton executables and logs, Proton ReShade & overrides |

Companion optional files:

- [`tools.yaml.example`](tools.yaml.example): External modding tool presets and ignored
  framework/installer binaries.
- [`troubleshoot.yaml.example`](troubleshoot.yaml.example): Interactive diagnostics, health checks,
  and automated fixers.
- [`translations/en-US.json.example`](translations/en-US.json.example): English catalog for
  `i18n:local.*` display prose referenced by `tools.yaml` and `troubleshoot.yaml`.

---

## How to Use a Template

1. Create a directory matching your game's unique Nexus Mods domain name:
   `src/dunamodmanager/configs/plugins/<nexus_domain_name>/`

2. Pick the matching `<archetype>_game.example.yaml`, copy it to `game.yaml` inside your new
   directory, and replace all fictional identifiers, executables, paths, and Steam App IDs (always
   quote `steam_app_id`).

3. Optionally copy `tools.yaml.example` to `tools.yaml`, `troubleshoot.yaml.example` to
   `troubleshoot.yaml`, and `translations/en-US.json.example` to `translations/en-US.json`. Keep
   tool names literal and reference display prose with `i18n:local.*` (or `i18n:shared.*` for
   generic messages). Keep `deployment_root`, `staging_root`, `cover_url`, and `custom_cover_path`
   set to `null` in bundled configurations.

4. Validate your plugin and translation catalogs before committing:

   ```bash
   just validate-plugin <nexus_domain_name>
   just tr
   ```

5. Read the
   **[Plugin Archetypes Guide](https://github.com/dunarand/dunamodmanager/wiki/Plugin-Archetypes-Guide)**,
   [game configuration schema](https://github.com/dunarand/dunamodmanager/wiki/Game-Config-Schema),
   [troubleshooter schema](https://github.com/dunarand/dunamodmanager/wiki/Troubleshooter-Schema),
   and [modding tools guide](https://github.com/dunarand/dunamodmanager/wiki/Modding-Tools-Guide)
   for deeper guidance.
