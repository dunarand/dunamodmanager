# Steam Deck & Handheld Setup

**Duna Mod Manager** runs natively on the Steam Deck. Because SteamOS has a read-only system
partition, **use the AppImage** rather than the `curl | bash` one-liner or tarball release (the
source/tarball installer requires system library modifications documented in the [FAQ](FAQ.md)).

---

## Step 1: Switch to Desktop Mode

1. Press the physical **STEAM** button on your Deck.
2. Navigate to **Power** → select **Switch to Desktop**.
3. Once in Desktop Mode, download the `x86_64` AppImage from
   [GitHub Releases](https://github.com/dunarand/dunamodmanager/releases) (or use **Konsole** from
   Application Launcher → System → Konsole).

---

## Step 2: Install & Integrate the AppImage

We recommend integrating the AppImage with an AppImage manager (such as **Gear Lever** from the
Discover store) so that desktop integration and `nxm://` / `ror2mm://` URL handlers work
automatically with Nexus Mods and Thunderstore mod manager installs.

Alternatively, you can verify and run the AppImage directly from **Konsole**:

```bash
sha256sum -c dunamodmanager-vX.Y.Z-x86_64.AppImage.sha256
chmod +x dunamodmanager-vX.Y.Z-x86_64.AppImage
./dunamodmanager-vX.Y.Z-x86_64.AppImage
```

---

## Step 3: Add DMM to Steam (Gaming Mode Shortcut)

You can launch DMM directly in Gaming Mode as a non-Steam application:

1. In Desktop Mode, open the **Steam** desktop client.
2. In the bottom-left corner of Steam, click **Add a Game** → **Add a Non-Steam Game…**.
3. In the list, scroll down and check **Duna Mod Manager** (or click *Browse* and select your
   `dunamodmanager-vX.Y.Z-x86_64.AppImage` file).
4. Click **Add Selected Programs**.
5. *(Optional)* Return to Gaming Mode by clicking the **Return to Gaming Mode** shortcut on your
   desktop.

> [!TIP]
> In Gaming Mode, set your controller template to **Web Browser** or **Mouse Only** to navigate
> DMM's Libadwaita interface easily with the trackpads and trigger clicks.

---

## Touch-Friendly Controls

DMM is designed to be usable directly with the Steam Deck touchscreen as well as trackpads:

- **Resizing & scrolling**: Pane dividers and inner scrollable views respond cleanly to touch drags,
  and scrollbars stay visible inside nested panels.
- **Context menus**: Long-press a game in the sidebar to open its menu with touch without triggering
  it accidentally while tapping buttons or dialogs.
- **Readable dialogs**: Tall dialogs fit within the screen height, and long values like launch
  options wrap cleanly and remain selectable.

---

## Micro-SD Card Storage & Staging Setup

Hardlinks require the staged files and the game directory to be on the same filesystem. For a game
installed on a microSD card:

1. Open **Preferences** (`Ctrl+,`) → **Games** and expand the game's row.
2. In **Deployment Directory**, click **Select** and choose the game's install folder on the card.
3. When DMM offers to set up staging on that drive, accept the suggested folder or click
   **Choose another folder…** and pick a folder for that game on the card.

![Multi-drive staging dialog offering to create a default staging folder on the game's drive for zero-space hardlinking](images/dmm-multi-drive-staging.png)

See the [multi-drive staging guide](Multi-Drive-Staging.md) for when the prompt appears.

---

## 1-Click Nexus Downloads on Steam Deck

When browsing [Nexus Mods](https://www.nexusmods.com) in Desktop Mode with Firefox or Google Chrome:

1. Set up your [Nexus account](Nexus-Mods-Integration.md) in Preferences under **General** →
   **Nexus Mods API**.
2. On any mod page, click **Mod Manager Download**.
3. When your browser asks to open DMM, check **Always allow** and click **Open Link**.
4. Follow progress in **Downloads**. When the download finishes, stage and enable the mod from the
   library. [Quickstart tutorial](Quickstart-Tutorial.md)

For the full first-mod workflow, follow the [First Mod Quickstart](Quickstart-Tutorial.md).
