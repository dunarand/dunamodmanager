# Multi-Drive & Hardlink Storage

DMM can deploy staged files as hardlinks, symlinks, or copies, depending on the game and deployment
rule. A hardlink shares the staged file's contents with its destination, saving space compared with
a second copy.

**Hardlinks cannot cross partition or mount-point boundaries** (`EXDEV: Invalid cross-device link`).

This guide explains how DMM handles multi-drive storage setups and how to select a staging folder
for each game.

---

## How Hardlinks Work in DMM

When you stage a mod, DMM unpacks its archive into the staging directory. When you enable it, each
hardlinked destination refers to the same file contents in staging. The original downloaded archive
still uses its own space. Disabling the mod removes its deployed hardlinks and keeps the staged
files for later use. [Mod Library](Managing-Mods.md)

---

## The Cross-Device Boundary (`EXDEV`)

If your game is installed on a **different drive, mount point, or Micro-SD card** than your user
home directory:

* Default staging path: `~/.local/share/dunamodmanager/staging/` (Drive A)
* Game installation: `/mnt/games/steamapps/common/Cyberpunk 2077/` (Drive B)

Because Drive A and Drive B are separate filesystems, the Linux kernel will reject hardlink creation
between them.

### What DMM Does Automatically

If DMM detects that the game and the staging folder reside on different mounts:

* It will safely fall back to **file copying** or **symlinks** (depending on configuration).
* While functional, file copying takes extra disk space and slows down deployment of large mods.

---

## Set Up Staging on the Game Drive

For a game with hardlink deployment rules, DMM checks whether the game is on the same filesystem as
the default or configured staging folder. If neither folder is on the game filesystem, DMM can offer
to set up per-game staging there.

1. Open **Preferences** (`Ctrl+,`) → **Games** and expand the game's row.
2. In **Deployment Directory**, click **Select** and choose the game's installation folder. Select
   the folder again if you previously dismissed the staging prompt.
3. In the staging prompt, accept the suggested folder or click **Choose another folder…** and pick a
   dedicated folder for that game on the same filesystem. DMM saves the choice for that game. An
   existing empty suggested folder is attached automatically.

![Multi-drive staging dialog offering to create a default staging folder on the game's drive for zero-space hardlinking](images/dmm-multi-drive-staging.png)

Repeat these steps for each game that needs its own staging folder. To change the default location
for games without their own staging folder, use **Preferences** → **General** → **Directories** →
**Staging**.
