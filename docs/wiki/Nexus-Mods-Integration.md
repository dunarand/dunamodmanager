# Nexus Mods Integration

**Duna Mod Manager** features deep native integration with the
[Nexus Mods Web API](https://www.nexusmods.com). You can authenticate your account, download mods
with 1-click `nxm://` links, check for updates, and endorse mods directly from the application.

---

## Authentication Setup

To link your Nexus Mods account with DMM:

1. Open **Duna Mod Manager**.
2. Press `Ctrl+,` or choose **Preferences** from the gear menu. Under **General**, open
   **Nexus Mods API**.
3. Click **Get API Key** to open your Nexus Mods API settings in a browser. Sign in if prompted and
   generate a personal API key.
4. Paste the key into the **API Key** field in DMM. DMM saves it to your desktop keyring. Check that
   the **Nexus Account** row shows your connected account.

Saving the key requires a working keyring backend, such as GNOME Keyring or KWallet.

![Preferences General tab showing connected Nexus Mods API account, masked API key, usage limits, and GitHub API token settings](images/dmm-preferences-nexus-api.png)

**Login with Nexus** requires an OAuth client ID. On a default installation, use a personal API key.

---

## Free vs. Premium Accounts

DMM supports both Free and Premium Nexus Mods memberships:

* **Free Members**: Mods download through Nexus Mods' free CDN tiers at standard bandwidth limits
  (~1.5 MB/s to 3.0 MB/s).
* **Premium Members**: Automatically routed through high-speed CDN mirrors with uncapped
  multi-connection download speeds.

---

## 1-Click `nxm://` Protocol Downloads

The release installer (`install.sh`) registers the desktop handler for `nxm://` and `ror2mm://`
links automatically. If you use the **AppImage**, integrate it through an AppImage manager (such as
Shelly or Gear Lever) or follow the
[Manual AppImage Desktop Integration](AppImage-Desktop-Integration.md) guide first—otherwise 1-click
mod manager download links from your browser will not reach DMM.

### How It Works

1. On any supported game mod page on nexusmods.com, navigate to the **Files** tab.
2. Click **Mod Manager Download** on the desired archive.
3. Your web browser will hand off the `nxm://` link to DMM:
   * **Firefox**: Check *"Always allow nexusmods.com to open nxm links"* and confirm.
   * **Chrome / Chromium / Brave**: Check *"Always open these types of links in the associated app"*
     and click *Open*.
4. If DMM is already running, it receives the link through Gio on the session D-Bus. Otherwise, the
   link launches DMM.
5. Follow progress in **Downloads**. Once a new mod finishes downloading, use **Stage** and
   **Enable** in the mod library to install it. [Quickstart tutorial](Quickstart-Tutorial.md)

### Troubleshooting `nxm://` Associations

If clicking "Mod Manager Download" in your browser does nothing or prompts for an application,
verify your desktop MIME configuration:

```bash
xdg-mime query default x-scheme-handler/nxm
```

If it does not return `com.github.dunarand.dunamodmanager.desktop`, re-register it with:

```bash
xdg-mime default com.github.dunarand.dunamodmanager.desktop x-scheme-handler/nxm
xdg-mime default com.github.dunarand.dunamodmanager.desktop x-scheme-handler/ror2mm
update-desktop-database ~/.local/share/applications
```

---

## Queued Download Metadata & Requirements (API Optimization)

When downloading many Nexus mods in a single session, fetching each mod's metadata and requirements
individually consumes extra Nexus API requests. You can enable batched download fetching under
**Preferences → Behavior → Nexus download optimization**:

* **Queue Nexus metadata and requirements**: Defers metadata and requirements lookups for incoming
  Nexus downloads and sends them in combined batches (up to four mods per GraphQL request). When
  unpaused, complete groups of four mods for the same game dispatch automatically while smaller
  remainders wait for the collection timer. Archives still download immediately, while full mod
  titles, categories, adult-content tags, and requirements arrive when the batch completes.
* **Collection window (minutes)**: Sets how long DMM waits after the last queued download before
  sending a partial batch of fewer than four mods (default `2` minutes, range `1`–`60` minutes).
* **Start new sessions with the timer paused**: Holds new download sessions until you manually
  resume the timer or trigger an immediate fetch from the **Downloads** view.

While items are queued, the **Nexus Metadata Queue** banner in **Downloads** displays the countdown
timer and icon controls to pause or resume the timer, fetch immediately, or retry incomplete items.
Queued work is persisted across restarts so pending metadata and requirements are not lost.

---

## Automatic Update Checking & Endorsements

### Checking for Mod Updates

1. Select your game profile.
2. In the mod table header, click **Check for Updates** (or press `Ctrl+U`).
3. DMM checks Nexus Mods file histories and metadata for newer versions.
4. Any mod with a newer version available will display an **Update Available** badge and direct link
   to the new file.

### Endorsing Mods

Support mod authors without leaving the manager:

* Right-click a Nexus mod and choose **Nexus Mods** → **Endorse on Nexus Mods**.
* Endorsements are synchronized directly to your Nexus Mods profile.
