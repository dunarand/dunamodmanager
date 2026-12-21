# Game Troubleshooting & Diagnostics

**Duna Mod Manager** includes an interactive diagnostic engine and troubleshooting wizard designed
to detect common modding, Proton, and filesystem issues automatically.

---

## The Built-In Diagnostic Wizard

DMM features game-specific diagnostic trees powered by declarative `troubleshoot.yaml`
configurations.

### Running the Diagnostic Wizard

1. Open the game profile in DMM.
2. In the sidebar, open **Game Tools** → **Troubleshooting**.
3. When the guide offers **Preflight Checks**, run them and review the results. The exact checks
   depend on the game profile and may cover missing frameworks, deployment integrity, game logs, or
   Proton settings.
4. Follow the prompts that match your symptom. Review the proposed changes before applying a fix. If
   the guide asks you to test a smaller loadout, launch the game and record whether the problem
   still occurs when prompted.

![Troubleshooting Assistant Step 0 showing Preflight Diagnostic Checks with passing and failing checks](images/dmm-troubleshooting-preflight.png)

![Troubleshooting Assistant Step 1 showing Symptom triage options](images/dmm-troubleshooting-symptom.png)

![Troubleshooting Assistant Step 2 showing Automated Mod Bisection setup and scope controls](images/dmm-troubleshooting-bisection-setup.png)

![Troubleshooting Assistant Step 2 showing an active Bisection Step with Launch Game for Testing and Issue Occurred or Resolved controls](images/dmm-troubleshooting-bisection-step.png)

![Troubleshooting Assistant Step 3 showing Culprit Mod Isolated and Verified with Disable and Clean Reinstall actions](images/dmm-troubleshooting-resolution.png)

For two mods that deploy the same file, start with [Deployment Health](Deployment-Health.md). For a
known error message from the game or a loader, start with [Game Log Parser](Game-Log-Parser.md).

---

## Common Issues & Solutions

### 1. Game Fails to Launch / Crashes at Startup

* **Missing Frameworks**. Install and enable any required script extenders or mod loaders.
* **Wine DLL Overrides**. If a mod uses a DLL such as `version.dll`, `dinput8.dll`, or `dxgi.dll`,
  configure Proton to load it.
  1. In Steam, right-click the game → **Properties**.

  2. In **Launch Options**, add the following line, replacing `version` with the DLL name used by
     your framework.

     ```text
     WINEDLLOVERRIDES="version=n,b" %command%
     ```

### 2. `.rar` Mod Archives Fail to Extract

Due to proprietary licensing restrictions, pure-Python libraries cannot decompress RAR archives
natively.

* Install an external RAR utility using your distribution package manager.
  * Arch: `sudo pacman -S unrar`
  * Fedora: `sudo dnf install unrar`
  * Ubuntu / Debian: `sudo apt install unrar`
* Restart DMM so it can detect the utility.

### 3. Permission Denied Errors on Game Folders

If your game was copied from an external drive or formatted under NTFS:

* Ensure your current Linux user owns the game directory.

  ```bash
  sudo chown -R $USER:$USER /path/to/game
  ```

* Running mods from NTFS under Linux can cause symlink and case-sensitivity issues with Wine. Moving
  games to an `ext4` or `btrfs` partition can avoid those issues.

---

## Application identity in resource monitors

The GUI exposes `com.github.dunarand.dunamodmanager` as its process command line and
`dunamodmanager` as its Linux process name. This lets monitors such as Resources associate terminal
and app-menu launches with the installed desktop entry and its icon. On systemd sessions the GUI
also creates its own application scope, so a terminal launch is not counted as part of the terminal
application. Protocol arguments remain available to the application but are omitted from the process
title.

The desktop entry and icon must be installed; rerun `./install.sh` if they are missing. After
updating, restart DMM and the monitor so both refresh their process and desktop-entry information.
Source-only launches without installed desktop integration cannot supply a desktop entry or icon to
a monitor.

---

## Collecting Logs for Bug Reports

If you encounter an application bug or unexpected crash in DMM:

### Log Files

DMM stores its session logs in `~/.local/share/dunamodmanager/logs/` by default. It reads game and
framework logs from the locations defined by the game profile.

You can inspect or export logs directly using the CLI. Replace `skyrimspecialedition` with your
game's domain from `dmm game list`.

```bash
# View recent application log entries
dmm log app

# View logs for a specific game
dmm log game --game skyrimspecialedition

# Export diagnostic logs into a JSON file (optionally including game logs)
dmm log export --game skyrimspecialedition --out ./dmm_logs.json
```

### Running in Verbose Debug Mode

To capture real-time terminal output, launch DMM with verbose logging enabled:

```bash
dmm -v
```

Include your Linux distribution, desktop environment, and a reviewed log excerpt or diagnostic
export when filing a bug report.
[GitHub issue tracker](https://github.com/dunarand/dunamodmanager/issues)
