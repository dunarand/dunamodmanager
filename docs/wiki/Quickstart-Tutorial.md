# Quickstart Tutorial

Install and enable your first mod in **Duna Mod Manager**. Start with a game you have already
installed and launched. If you still need DMM, follow the
[installation guide](Installation-Guide.md).

---

## Step 1: Launch DMM and Select Your Game

1. Launch **Duna Mod Manager** from your desktop application launcher or run `dmm` in a terminal.
2. If you see the welcome screen, you can use **Scan Steam Libraries**. Open **Managed Games** in
   the sidebar and select your game if it is already managed.
3. To add a game, click **Add Game** in **Managed Games**. Choose a detected installation or browse
   to the game's installation folder.

![Add Game to Manage dialog showing discovered Steam installations with Manage buttons and Manually Select Folder control](images/dmm-add-game.png)

If DMM cannot find your game automatically, see [Managed Games](Managed-Games.md).

---

## Step 2: Download a Mod

You can add mods into DMM using either of two methods:

### From Nexus Mods

1. Press `Ctrl+,` and check **General** → **Nexus Mods API** in Preferences. Follow the
   [Nexus account setup instructions](Nexus-Mods-Integration.md) if your account is disconnected.
2. Go to any mod page on [Nexus Mods](https://www.nexusmods.com) for your game.
3. Click **Mod Manager Download** on your chosen file.
4. Follow progress in **Downloads**. The mod appears in the library as **Downloaded** when the
   archive is ready.

### From a local archive

Use **Add Mod** in the header to select an archive you downloaded manually. Pick a mod that matches
your game version and follow its requirements if it needs a framework or loader.

---

## Step 3: Stage and Enable the Mod

1. Locate the mod in the library. If its status is **Downloaded**, right-click it and choose
   **Stage**. Follow any installer prompts. The staged mod is now **Disabled**.
2. Right-click the staged mod and choose **Enable** to deploy its files using the game's rules. DMM
   can also stage a downloaded mod when you choose **Enable** directly.
3. Check that the row shows **Enabled**. If a file collision appears, click its status indicator.
   [Deployment Health](Deployment-Health.md)

---

## Step 4: Launch and Play

Click **Launch Game** in the header or press `Ctrl+G`. Follow the mod's instructions if it requires
a specific launch target.

To restore your previous setup for this test, close the game and **Disable** the mod. When you are
ready to organize more mods, see [Mod Library](Managing-Mods.md) and
[Mod Profiles](Mod-Profiles.md). If the game fails to start, see
[Game Troubleshooting](Game-Troubleshooting-Guide.md).
