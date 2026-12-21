# Application Updates

Open the main window's **Settings** menu and choose **Check for Updates…** to check for a new
version of Duna Mod Manager.

- **AppImage**: DMM notifies you when a newer release is available and points you to the release
  page to download the updated AppImage (or update through your AppImage manager).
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
