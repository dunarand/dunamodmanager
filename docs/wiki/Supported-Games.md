# Supported Games & Compatibility

**Duna Mod Manager** uses a declarative, plugin-based architecture. Games are configured via
lightweight `game.yaml` manifests rather than hardcoded logic.

The **99 dedicated game configurations** below are grouped by engine and modding framework. DMM also
includes the **generic game configuration**. Some plugins ship pre-configured `tools.yaml`
toolchains and ignored framework binaries. See **Plugin Tool Presets** in the
[Modding Tools Guide](Modding-Tools-Guide.md).

The [Troubleshooting Assistant](Troubleshooter-Schema.md) has dedicated guides for Cyberpunk 2077,
Skyrim Special Edition, Stardew Valley, Baldur's Gate 3, The Witcher 3, Palworld, and Mount & Blade
II: Bannerlord. Shared guides cover Creation Engine plugins in Fallout 4 and Starfield, Unreal
packages and UE4SS in Stray and Black Myth: Wukong, and BepInEx Mono on Proton in Lethal Company,
Content Warning, and Risk of Rain 2. Monster Hunter Rise, Monster Hunter Wilds, and Resident Evil 4
Remake share REFramework and numbered pak guidance.

> Looking for live verification status? See the
> **[Game Compatibility Matrix](https://github.com/dunarand/dunamodmanager/issues?q=is%3Aissue+is%3Aopen+author%3Aapp%2Fgithub-actions+%22Game+Compatibility+Matrix%22)**
> or submit a report in
> **[Compatibility Testing Discussions](https://github.com/dunarand/dunamodmanager/discussions/categories/compatibility-testing)**.
>
> Looking to add support for a new game? Start with the
> **[Plugin Archetypes Guide](Plugin-Archetypes-Guide.md)** and starter templates under
> [`docs/examples/starter_plugin/`](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/starter_plugin/README.md).

---

## Dedicated Game Configurations (Out of the Box)

### Reference, Action & Story RPGs

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Cyberpunk 2077** | `cyberpunk2077` | REDmod, Cyber Engine Tweaks, ArchiveXL, TweakXL, RED4ext, ReShade | Auto-detects `r6/`, `bin/x64/`, `archive/pc/mod/`; prefix load order; `tools.yaml` presets |
| **The Witcher 3: Wild Hunt** | `witcher3` | `mods/`, `dlc/`, `bin/`, Documents `dx12user.settings`/`mods.settings` & `input.settings` targets | Auto-routes `mod*`/`dlc*`; ReShade `dxgi`/`d3d12`/`d3d11=n,b`; `tools.yaml` presets |
| **Baldur's Gate 3** | `baldursgate3` | `.pak` deployment and `modsettings.lsx` sync for the selected Steam Deck native or Proton build | Wrapped `.pak` flattening, Vulkan/DX11 Proton launch, and bundled BG3SE, Native Mods, and ReShade presets |
| **Divinity: Original Sin 2 - Definitive Edition** | `divinityoriginalsin2definitiveedition` | Documents `.pak` deployment, Norbyte's Script Extender (`DefEd/bin/DXGI.dll`), ReShade (`d3d11.dll`) | `dxgi=n,b` & `d3d11=n,b` overrides; direct `EoCApp.exe` Proton target; wrapped `.pak` flattening |
| **Dragon Age: Origins** | `dragonage` | Documents `packages/core/override` & `AddIns` targets, DX9 ReShade (`bin_ship/d3d9.dll`) | Loose override extensions & `packages/core/override` routing; `d3d9=n,b`; `tools.yaml` |
| **Kingdom Come: Deliverance** | `kingdomcomedeliverance` | `Mods/`, `Mods/mod_order.txt` manifest sync, `user.cfg`, `mod.manifest` auto-routing | Steam launch; ReShade `dxgi=n,b` awareness |
| **Kingdom Come: Deliverance II** | `kingdomcomedeliverance2` | `Mods/`, `Mods/mod_order.txt` manifest sync, `user.cfg`, `mod.manifest` auto-routing | Steam launch; ReShade `dxgi=n,b` awareness |
| **Mount & Blade II: Bannerlord** | `mountandblade2bannerlord` | `Modules/`, `SubModule.xml` auto-routing, Documents `Configs/` target, ReShade | Steam launch + BLSE (`Bannerlord.BLSE.LauncherEx.exe`) Proton target; `tools.yaml` loader filters |
| **Monster Hunter: World** | `monsterhunterworld` | `nativePC/`, Stracker's Loader (`dinput8.dll` / `hid.dll`), asset auto-routing | `dinput8=n,b` / `hid=n,b` & ReShade `dxgi=n,b` onboarding |
| **Dying Light 2 Stay Human** | `dyinglight2` | `ph/source/*.pak`, contiguous sequential `data{index}.pak` load order, `dinput8.dll` ASI loader | Auto-routes root & nested `.pak` files into `ph/source/` |
| **Red Dead Redemption 2** | `reddeadredemption2` | Lenny's Mod Loader (`lml/`), `*.asi`, root loader DLLs, `install.xml`/`replace/**` routing | `dinput8=n,b` / `version=n,b` / ReShade `dxgi=n,b`; `tools.yaml` presets |
| **NieR: Automata** | `nierautomata` | Special K / FAR (`FAR_Res/`, `SK_Res/`), `data/`, `pl/` & `inject/` auto-routing | `dinput8=n,b` / `dxgi=n,b` / `d3d11=n,b` override awareness |
| **Darkest Dungeon** | `darkestdungeon` | `mods/`, `project.xml` auto-routing | Native Linux + Proton |
| **Hades** | `hades` | Nexus Mod Importer packs with `modfile.txt` deploy under `Content/Mods/`; direct overrides deploy under `Content/Scripts/`, `Content/Game/`, `Content/Audio/`, `Content/Packages/`, `Content/Movies/`, `Content/Subtitles/`, and `Content/Maps/`. | Steam/Proton. Install the [Linux Mod Importer binary](https://github.com/SGG-Modding/ModImporter/releases) as executable `Content/modimporter` and run the **Mod Importer (Linux)** tool after changing the active mod set or updating the game. |
| **Hades II** | `hades2` | [Hell2Modding and its Thunderstore packages](https://thunderstore.io/c/hades-ii/) deploy under `Ship/`; direct overrides deploy under `Content/Scripts/`, `Content/Game/`, `Content/Audio/`, `Content/Packages/`, `Content/Movies/`, `Content/Subtitles/`, and `Content/Maps/`. | Steam/Proton with the `d3d12=n,b` override. Disable the Hell2Modding package for vanilla play. |

Hades' Mod Importer rewrites game scripts and uses its own backups to restore them. With the game
closed, rerun the importer after enabling, disabling, updating, or switching profiles. To return to
vanilla, disable the mods and run `./modimporter --game Hades --clean --no-input` from the game's
`Content` directory. Check `Content/modimporter.log.txt` for importer errors.
[Mod Importer setup and usage](https://www.nexusmods.com/hades/mods/26)

For Hades II, remove old Mod Importer edits and any external manager's `rom_modding_root_folder`
launch argument before switching to DMM-managed Hell2Modding. For flat packages imported manually,
keep the original Thunderstore filename (`Author-ModName-version.zip`) so DMM can recover the plugin
name used by dependencies. Archives already arranged under `Ship/ReturnOfModding/` keep their
layout.
[Hades II Mod Wiki](https://sgg-modding.github.io/Hades2ModWiki/docs/installing-mods/getting-started)

### Bethesda Creation Engine & Gamebryo (`plugins.txt` Load Order)

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Skyrim Special Edition** | `skyrimspecialedition` | `Data/`, `plugins.txt` (`*` + ESL), `Skyrim.ccc`, SKSE64, SSE Engine Fixes, ENB/ReShade | Default SKSE64 Proton target with Vanilla fallback; comprehensive `tools.yaml` |
| **The Elder Scrolls IV: Oblivion Remastered** | `oblivionremastered` | Hybrid: `ObvData/Data/` `Plugins.txt` + UE5 `~mods/` (IoStore), OBSE64 (`OBSE/**`), UE4SS | Default OBSE64 Proton target with Vanilla fallback; `dwmapi=n,b`; `tools.yaml` |
| **Fallout 4** | `fallout4` | `Data/`, `plugins.txt` (`*` + ESL), `Fallout4.ccc`, F4SE, PluginPreloader (`winhttp`), ENB/ReShade | Default F4SE Proton target with Vanilla fallback; `tools.yaml` |
| **Starfield** | `starfield` | `Data/`, `plugins.txt` (`*` + ESL + Medium, 253 limit), `Starfield.ccc`, SFSE, ASI loaders | Default SFSE Proton target with Vanilla fallback; `tools.yaml` |
| **Enderal: Forgotten Stories (Special Edition)** | `enderalspecialedition` | `Data/`, `plugins.txt` (`*` + ESL), SKSE64, SSE Engine Fixes, ENB/ReShade | Default SKSE64 Proton target with Vanilla fallback; `tools.yaml` |
| **Fallout: New Vegas** | `newvegas` | `Data/`, `plugins.txt` + `loadorder.txt` + mtime sync, xNVSE, NVHR (`d3dx9_38`), ENB/ReShade | Default xNVSE Proton target with Vanilla fallback; `tools.yaml` |
| **Fallout 3** | `fallout3` | `Data/`, `plugins.txt` + `loadorder.txt` + mtime sync, FOSE, Anniversary Patcher, ENB/ReShade | Default Steam (Anniversary) + optional FOSE Proton target; `tools.yaml` |
| **Skyrim (Legendary Edition)** | `skyrim` | `Data/`, `plugins.txt` + `loadorder.txt` + mtime sync, SKSE, ENB | Default SKSE Proton target with automatic Vanilla fallback; `tools.yaml` |
| **The Elder Scrolls IV: Oblivion (2006)** | `oblivion` | `Data/`, `plugins.txt` + `loadorder.txt` + mtime sync, xOBSE, ENB/ReShade | Default Steam launch (autoloads xOBSE) + optional `obse_loader.exe` target; `tools.yaml` |

### Unreal Engine 4 & 5 (`~mods/` Paks, IoStore Triplets & UE4SS)

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Clair Obscur: Expedition 33** | `clairobscurexpedition33` | `Sandfall/Content/Paks/~mods/` (IoStore), UE4SS (`Expedition33_Steam.exe`) | Auto-routes bare/partial/nested paks & UE4SS; `dwmapi=n,b` |
| **Palworld** | `palworld` | `Pal/Content/Paks/~mods/` & `LogicMods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` / `xinput1_3=n,b` |
| **Pacific Drive** | `pacificdrive` | `PenDriverPro/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` / `xinput1_3=n,b` |
| **Hogwarts Legacy** | `hogwartslegacy` | `Phoenix/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Black Myth: Wukong** | `blackmythwukong` | `b1/Content/Paks/~mods/`, UE4SS, CSharpLoader (`version.dll`) | Auto-routes bare/partial paks, UE4SS & CSharpLoader; `dwmapi=n,b` / `version=n,b` |
| **S.T.A.L.K.E.R. 2: Heart of Chornobyl** | `stalker2heartofchornobyl` | `Stalker2/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Silent Hill 2 (2024)** | `silenthill22024` | `SHProto/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Lies of P** | `liesofp` | `LiesofP/Content/Paks/~mods/`, UE4SS (`.pak` mods) | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Manor Lords** | `manorlords` | `ManorLords/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Final Fantasy VII Remake Intergrade** | `finalfantasy7remake` | `End/Content/Paks/~mods/`, FFVIIHook, UE4SS | Auto-routes bare/partial paks & hooks; `xinput1_3=n,b` / `dwmapi=n,b` |
| **Final Fantasy VII Rebirth** | `finalfantasy7rebirth` | `End/Content/Paks/~mods/` (IoStore), UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Ready or Not** | `readyornot` | `ReadyOrNot/Content/Paks/~mods/` (IoStore), UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Star Wars Jedi: Fallen Order** | `starwarsjedifallenorder` | `SwGame/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Star Wars Jedi: Survivor** | `starwarsjedisurvivor` | `SwGame/Content/Paks/~mods/` (IoStore), UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Borderlands 3** | `borderlands3` | `OakGame/Content/Paks/~mods/`, `Binaries/Win64/Plugins/` (B3HM), UE4SS | `d3d11=n,b` / `dwmapi=n,b` override awareness |
| **Dragon Ball: Sparking! ZERO** | `dragonballsparkingzero` | `SparkingZERO/Content/Paks/~mods/` (IoStore), UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Stellar Blade** | `stellarblade` | `SB/Content/Paks/~mods/` (IoStore), UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Sifu** | `sifu` | `Sifu/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Stray** | `stray` | `Hk_project/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Code Vein** | `codevein` | `CodeVein/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **Ace Combat 7: Skies Unknown** | `acecombat7skiesunknown` | `Game/Content/Paks/~mods/`, UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **MechWarrior 5: Mercenaries** | `mechwarrior5mercs` | `MW5Mercs/Mods/` (`mod.json`) & `MW5Mercs/Content/Paks/~mods/` | Supports native `Mods/` and `~mods/` pak routing |
| **Abiotic Factor** | `abioticfactor` | `AbioticFactor/Content/Paks/~mods/` (IoStore), UE4SS | Auto-routes bare/partial paks & UE4SS; `dwmapi=n,b` |
| **State of Decay 2: Juggernaut Edition** | `stateofdecay2` | `%LOCALAPPDATA%/StateOfDecay2/Saved` (`Paks/`, `Cooked/`) + `~mods/` | Multi-target AppData deployment + prefix ordering |
| **Satisfactory** | `satisfactory` | `FactoryGame/Mods/` (SML) & `FactoryGame/Content/Paks/~mods/` (IoStore) | SML `xinput1_3=n,b` & UE4SS `dwmapi=n,b` awareness |
| **Deep Rock Galactic** | `deeprockgalactic` | `FSD/Content/Paks/~mods/` & `FSD/Content/Paks/*.pak` | Auto-routes bare/partial paks; `dwmapi=n,b` awareness |

### FromSoftware (ModEngine 2, ModEngine 3 & Sekiro Mod Engine)

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Dark Souls III** | `darksouls3` | `mod/`, ModEngine2, Seamless Co-op, `Game/mods/` DLL loaders | Default ModEngine2 (`-t ds3`) + Vanilla Steam; `tools.yaml` presets |
| **Elden Ring** | `eldenring` | `mod/`, ModEngine2, Elden Mod Loader, Seamless Co-op (`Game/` routing) | Default ModEngine2 (`-t er`) + Vanilla Steam; `tools.yaml` presets |
| **Elden Ring Nightreign** | `eldenringnightreign` | `mod/`, `natives/`, ModEngine 3 (`me3`), Nightreign Seamless Co-op | Default ModEngine 3 (`me3-launcher.exe`) + Vanilla Steam |
| **Sekiro: Shadows Die Twice** | `sekiro` | `mods/`, Sekiro Mod Engine (`dinput8.dll`) | `dinput8=n,b` override onboarding; `tools.yaml` presets |

### Capcom RE Engine (REFramework, `natives/` & Sequential Patch Paks)

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Resident Evil 7: Biohazard** | `residentevil7` | `natives/`, `reframework/`, sequential patch paks | REFramework `dinput8=n,b` onboarding |
| **Resident Evil 2 (2019)** | `residentevil22019` | `natives/`, `reframework/`, sequential patch paks | REFramework `dinput8=n,b` onboarding |
| **Resident Evil 3 (2020)** | `residentevil32020` | `natives/`, `reframework/`, sequential patch paks | REFramework `dinput8=n,b` onboarding |
| **Resident Evil Village** | `residentevilvillage` | `natives/`, `reframework/`, sequential patch paks | REFramework `dinput8=n,b` onboarding |
| **Devil May Cry 5** | `devilmaycry5` | `natives/`, `reframework/`, sequential patch paks | REFramework `dinput8=n,b` onboarding |
| **Resident Evil 4 (2023)** | `residentevil42023` | `natives/`, `reframework/`, sequential patch paks | REFramework `dinput8=n,b` onboarding |
| **Monster Hunter Rise** | `monsterhunterrise` | `natives/`, `reframework/`, sequential patch paks | REFramework `dinput8=n,b` onboarding |
| **Monster Hunter Wilds** | `monsterhunterwilds` | `natives/`, `reframework/`, `sub_000` patch paks | REFramework `dinput8=n,b` onboarding |
| **Dragon's Dogma 2** | `dragonsdogma2` | `natives/`, `reframework/`, sequential patch paks | REFramework `dinput8=n,b` onboarding |

### Unity / BepInEx, MelonLoader & Thunderstore Titles

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Hollow Knight: Silksong** | `hollowknightsilksong` | BepInEx, MelonLoader, Doorstop, Thunderstore (`hollow-knight-silksong`) | Native Linux + Proton (`winhttp=n,b` / `version=n,b`) |
| **Hollow Knight** | `hollowknight` | Modding API (`hollow_knight_Data/Managed/Mods/`), BepInEx | Native Linux + Proton (`winhttp=n,b`) |
| **Valheim** | `valheim` | BepInExPack Valheim (`valheim`) | Native Linux + Proton (`winhttp=n,b`) |
| **Lethal Company** | `lethalcompany` | BepInExPack (`lethal-company`) | Proton (`winhttp=n,b`) |
| **Subnautica** | `subnautica` | BepInExPack (`subnautica`) | Proton (`winhttp=n,b`) |
| **Subnautica: Below Zero** | `subnauticabelowzero` | BepInExPack (`subnautica-below-zero`) | Proton (`winhttp=n,b`) |
| **V Rising** | `vrising` | BepInExPack IL2CPP (`v-rising`) | Proton (`winhttp=n,b`) |
| **Risk of Rain 2** | `riskofrain2` | BepInExPack (`riskofrain2`) | Proton (`winhttp=n,b`) |
| **Dyson Sphere Program** | `dysonsphereprogram` | BepInExPack (`dyson-sphere-program`) | Proton (`winhttp=n,b`) |
| **R.E.P.O.** | `repo` | BepInExPack (`repo`) | Proton (`winhttp=n,b`) |
| **Content Warning** | `contentwarning` | BepInExPack (`content-warning`) | Proton (`winhttp=n,b`) |
| **ULTRAKILL** | `ultrakill` | BepInExPack (`ultrakill`) | Proton (`winhttp=n,b`) |
| **Inscryption** | `inscryption` | BepInExPack (`inscryption`) | Native Linux + Proton (`winhttp=n,b`) |
| **Cult of the Lamb** | `cultofthelamb` | BepInExPack (`cult-of-the-lamb`) | Proton (`winhttp=n,b`) |
| **Timberborn** | `timberborn` | BepInExPack (`timberborn`) | Proton (`winhttp=n,b`) |
| **Outward: Definitive Edition** | `outward` | BepInExPack (`outward`, requires `default-mono` Steam branch) | Proton (`winhttp=n,b`) |
| **Slime Rancher** | `slimerancher` | SRML & BepInEx | Native Linux + Proton (`winhttp=n,b`) |
| **Slime Rancher 2** | `slimerancher2` | MelonLoader (IL2CPP primary) & BepInEx 6 | Proton (`version=n,b` / `winhttp=n,b`) |
| **Rain World** | `rainworld` | Native Remix `StreamingAssets/mods/` & BepInEx | Proton (`winhttp=n,b`) |
| **Cities: Skylines II** | `citiesskylines2` | BepInExPack (`cities-skylines-ii`) | Proton (`winhttp=n,b`) |
| **7 Days to Die** | `7daystodie` | User-data `Mods/` (`ModInfo.xml` modlets) and install-relative BepInEx | Native Linux XDG data or Proton Roaming AppData. BepInEx uses `winhttp=n,b` under Proton. |
| **Schedule I** | `schedule1` | MelonLoader (IL2CPP primary) & BepInEx (`schedule-i`) | Proton (`version=n,b` / `winhttp=n,b`) |

### Other Unity Loaders (UMM, RedLoader & Native)

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Pathfinder: Wrath of the Righteous** | `pathfinderwrathoftherighteous` | Unity Mod Manager (`Mods/`, `Info.json` auto-routing) | Proton UMM Doorstop (`winhttp=n,b`) |
| **Pathfinder: Kingmaker** | `pathfinderkingmaker` | Unity Mod Manager (`Mods/`, `Info.json` auto-routing) | Native Linux + Proton (`winhttp=n,b`) |
| **Warhammer 40,000: Rogue Trader** | `warhammer40kroguetrader` | LocalLow `UnityModManager/` & Owlcat `Modifications/` targets | Proton UMM Doorstop (`winhttp=n,b`) |
| **Blade & Sorcery** | `bladeandsorcery` | `BladeAndSorcery_Data/StreamingAssets/Mods/` (`manifest.json` routing) | Proton Steam launch |
| **Sons of the Forest** | `sonsoftheforest` | RedLoader (`Mods/`, `Libs/`, `UserData/`, `sons-of-the-forest`) | Proton (`version=n,b` onboarding) |
| **Cities: Skylines** | `citiesskylines` | Local `Addons/Mods` and `Addons/Assets` follow the selected runtime | Native Linux XDG data or Proton Local AppData |

### Godot

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Slay the Spire 2** | `slaythespire2` | Built-in Godot mod loader. Import a ZIP or folder containing the JSON manifest and any accompanying DLL and PCK files. DMM deploys them together under `mods/`. | Native Linux and Proton via Steam. Enable deployed mods in the game's mod menu. |
| **WEBFISHING** | `webfishing` | GDWeave, `GDWeave/mods/`, and Thunderstore. Keep each mod folder named as shipped with its manifest. | Proton with .NET 8 in the game prefix and a `winmm=n,b` DLL override. [GDWeave installation guide](https://github.com/NotNite/GDWeave#installation) |

### Simulation, Strategy & Native Linux Titles

| Game Title | Domain Identifier | Deployment Rules & Frameworks | Proton / Launch Notes |
| :--- | :--- | :--- | :--- |
| **Slay the Spire** | `slaythespire` | Java mods for ModTheSpire. Import a standalone JAR or a ZIP containing mod JARs to deploy them to `mods/`. | Native Linux and Proton. Subscribe to [ModTheSpire](https://steamcommunity.com/sharedfiles/filedetails/?id=1605060445) and choose **With Mods** in Steam. |
| **Stardew Valley** | `stardewvalley` | SMAPI `Mods/` (`copy` fallback for `config.json`/`.dll`), `Content/`, `manifest.json` routing | Native Linux + Proton; `tools.yaml` installer filtering |
| **RimWorld** | `rimworld` | `Mods/`, `About.xml` auto-routing, and `ModsConfig.xml` sync for the selected build | Native Linux XDG config or Proton LocalLow, with a RimSort tool preset |
| **Euro Truck Simulator 2** | `eurotrucksimulator2` | `.scs` deployment for the selected build, wrapped archive flattening, SDK plugins & ReShade | Native Linux XDG data or Proton Documents. ReShade uses `dxgi=n,b` under Proton. |
| **American Truck Simulator** | `americantrucksimulator` | `.scs` deployment for the selected build, wrapped archive flattening, SDK plugins & ReShade | Native Linux XDG data or Proton Documents. ReShade uses `dxgi=n,b` under Proton. |
| **The Sims 4** | `thesims4` | Documents `Mods/` (`.package`, `.ts4script` depth limit) & flat `Tray/`, DX9/DX11 ReShade | Proton Documents targets; `tools.yaml` presets |

---

## Verification Status & Known Limitations

The
**[Game Compatibility Matrix](https://github.com/dunarand/dunamodmanager/issues?q=is%3Aissue+is%3Aopen+author%3Aapp%2Fgithub-actions+%22Game+Compatibility+Matrix%22)**
tracks compatibility for every bundled profile across five signals: bundled support, automated
offline Docker checks, open `game-plugin` issues, reviewed community test reports, and
maintainer-verified test reports.

- **What automated Docker tests verify**: Each bundled profile is tested offline against synthetic
  Steam/Proton and native Linux layouts for path resolution, archive transform rules, hardlink and
  cross-filesystem fallback deployment, clean mod removal, load order generation, tool preset
  discovery, proxy DLL override detection, and troubleshooting workflow integrity.
- **What requires real-game testing**: Automated container checks do not launch real games, run
  third-party external modding tools, or exercise live Steam/Proton runtime behavior. Profiles
  without a reviewed report in
  [Compatibility Testing](https://github.com/dunarand/dunamodmanager/discussions/categories/compatibility-testing)
  should be treated as **synthetically verified only** until tested on a live installation.
- **Native Linux vs. Proton**: For titles that ship both native Linux and Proton builds, results are
  tracked separately by runtime so a passing Proton report does not mask an untested or broken
  native configuration.
- **Reporting issues or results**: Share reproducible playtest results (passes and failures alike)
  in
  [Compatibility Testing](https://github.com/dunarand/dunamodmanager/discussions/new?category=compatibility-testing),
  and open a
  [Game Plugin Bug](https://github.com/dunarand/dunamodmanager/issues/new?template=game_plugin_bug.yml)
  issue when a deployment rule or path needs fixing.

---

## Generic Game Configuration

For a game without a dedicated configuration, use the generic setup from **Managed Games** →
**Add Game** and select the game's installation folder. When you add a mod, check that the archive's
folder layout matches the destinations the game expects. Stage the mod before enabling it so you can
inspect the files in the library. [Managed Games](Managed-Games.md) ·
[Mod Library](Managing-Mods.md)

---

## Adding Your Own Game Configuration (Zero Coding)

You can customize any game—or add support for a new one—without writing code:

- **In the app**: Open **Preferences** (`Ctrl+,`) → **Games** and click **Edit Advanced Settings**
  on any game to configure deployment folders, archive transforms, and skip patterns visually.
- **In YAML**: Create a directory `~/.config/dunamodmanager/plugins/<my_game_domain>/` with a
  `game.yaml` file defining the executable, deployment paths, and archive layout rules, then restart
  DMM.

For full syntax specifications, pattern matching, and starter templates, see the
**[Game Configuration Schema Guide](Game-Config-Schema.md)** and the
**[Plugin Archetypes Guide](Plugin-Archetypes-Guide.md)**.
