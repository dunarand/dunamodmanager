# Manual AppImage Desktop Integration

If you prefer not to use an AppImage manager (such as Shelly or Gear Lever), you can register the
desktop launcher and `nxm://` / `ror2mm://` URL handlers manually so 1-click downloads from Nexus
Mods and Thunderstore work with the AppImage.

Use one desktop integration at a time. If you are switching from the release installer or a Git
checkout, first [uninstall that integration](Installation-Guide.md#uninstallation) with
`--keep-data`. If you are switching from an AppImage manager, use its removal action first.

---

## Step 1: Place the AppImage in a permanent folder

Move the downloaded AppImage to a stable location (for example, `~/Applications/`) and make it
executable:

```bash
mkdir -p ~/Applications
mv -i -- dunamodmanager-vX.Y.Z-x86_64.AppImage ~/Applications/dunamodmanager.AppImage
chmod +x ~/Applications/dunamodmanager.AppImage
```

> [!NOTE]
> Using a versionless filename like `dunamodmanager.AppImage` lets you replace the file on future
> updates without having to edit your `.desktop` entry.

---

## Step 2: Create the `.desktop` entry

Create the launcher in your user applications folder. If the file already exists, stop and check
which installation owns it. These commands use your configured XDG data location and expand the home
directory to an absolute path.

```bash
apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$apps"
(
set -C
cat > "$apps/com.github.dunarand.dunamodmanager.desktop" <<EOF
[Desktop Entry]
Name=Duna Mod Manager
Comment=Native Linux mod manager built to keep complex modlists working
Exec="$HOME/Applications/dunamodmanager.AppImage" %u
Type=Application
Terminal=false
Categories=Game;
StartupWMClass=com.github.dunarand.dunamodmanager
MimeType=x-scheme-handler/nxm;x-scheme-handler/ror2mm;
Keywords=mod;manager;nexus;nexusmods;thunderstore;ror2mm;duna;
EOF
)
```

---

## Step 3: Register the URL handlers

Before changing the defaults, record the output of the first two commands so you can restore your
previous handlers later. Then refresh the desktop database and set DMM as the default handler.

```bash
xdg-mime query default x-scheme-handler/nxm
xdg-mime query default x-scheme-handler/ror2mm
update-desktop-database "${XDG_DATA_HOME:-$HOME/.local/share}/applications"
xdg-mime default com.github.dunarand.dunamodmanager.desktop x-scheme-handler/nxm
xdg-mime default com.github.dunarand.dunamodmanager.desktop x-scheme-handler/ror2mm
```

---

## Step 4: Verify

Confirm both schemes resolve to the new desktop entry:

```bash
xdg-mime query default x-scheme-handler/nxm
xdg-mime query default x-scheme-handler/ror2mm
```

Both commands should output `com.github.dunarand.dunamodmanager.desktop`.

## Removing the manual launcher

Close DMM and repeat the queries in Step 4. For each scheme still assigned to this launcher, restore
the previous desktop ID using `xdg-mime default` as in Step 3. Leave any later choices alone. If
there was no previous handler, remove just the DMM desktop ID from the corresponding scheme entries
in your user `mimeapps.list`.

Delete only the desktop file you created in Step 2 after checking that its `Exec=` line still points
to your AppImage. Run the `update-desktop-database` command again, then repeat Step 4 to confirm the
change. Do this before switching to a different DMM installation method.
