# Application Updates

Open the main window's **Settings** menu and choose **Check for Updates…** to check for a new
version of Duna Mod Manager.

- **Personal AppImage** — Choose **Replace AppImage**, confirm the file path, then restart when
  prompted. If the button is missing, choose **Open Release Page** and update manually.
- **Externally managed AppImage** — Use your AppImage manager to update the file. You can set
  `DMM_EXTERNAL_UPDATES=1` when launching DMM to disable replacement in both the GUI and CLI.
- **Release installer / Git checkout**: Review the release notes and choose **Update Now** to update
  in place, then restart when prompted.

Automatic application update checks are enabled by default for all GUI installation types. Turn off
**Preferences → General → Application Updates → Automatically check for application updates** to
stop automatic checks and notifications. Re-enabling the switch checks again without restarting.
Manual checks remain available with the switch off. This setting is separate from mod update checks
and does not download or install updates automatically.

For a terminal check that leaves the installation as it is, run:

```bash
dmm update --check --changelog
```

The preview channel includes published prereleases. Use the installation guide if you need to select
an exact release or update through the installer. [Installation Guide](Installation-Guide.md)

To check updates for your mods, use the **Check for Updates** control in the mod library.
[Nexus Mods Integration](Nexus-Mods-Integration.md)

## Release tarball backups

After a successful replacement, the installer and built-in updater keep the version you just
replaced. They remove older verified release backups, including those created by the other update
method. Move anything you want to keep out of `app.backup.*` before updating. Git checkouts and
incomplete recovery folders are excluded from automatic removal.

Managed releases use a private package cache under `~/.cache/dunamodmanager/uv` and prune unused
builds after refreshing dependencies. The first update may need to download dependencies again.
Uninstalling clears this cache. Older entries in your shared uv cache are left alone.

## Updating a personal AppImage

DMM downloads the full x86_64 image and checks it against the SHA-256 file on the same GitHub
release. This catches download corruption and relies on GitHub for both files. Allow space for the
download and a temporary extraction. DMM checks the new version before replacing the file. It keeps
the original filename so shortcuts still work, even if the name contains an old version.

Use one updater at a time. Replacement requires an executable that you own in a writable folder that
other users cannot modify. Extracted copies launched directly through AppRun need a manual update.
For older builds without **Replace AppImage**, install a supporting build manually first.

If restart fails, close DMM and open the same file again. The success message gives the location of
a hidden backup. To restore it, close DMM, move the new image aside, then move the backup to the
original filename. Restoring an executable does not undo database or settings migrations. Keep the
backup until the new version works. DMM removes the previous backup on the next successful update
when it can verify ownership. On filesystems without extended attributes, keep the small hidden
`.dmm-*.receipt` file beside the image so the next update can identify the backup. Older backups
without ownership records require manual removal.
