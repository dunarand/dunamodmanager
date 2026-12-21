# Manual AppImage Desktop Integration

If you prefer not to use an AppImage manager (such as Shelly or Gear Lever), you can register the
desktop launcher and `nxm://` / `ror2mm://` URL handlers manually so 1-click downloads from Nexus
Mods and Thunderstore work with the AppImage.

---

## Step 1: Place the AppImage in a permanent folder

Move the downloaded AppImage to a stable location (for example, `~/Applications/`) and make it
executable:

```bash
mkdir -p ~/Applications
mv dunamodmanager-vX.Y.Z-x86_64.AppImage ~/Applications/dunamodmanager.AppImage
chmod +x ~/Applications/dunamodmanager.AppImage
```

> [!NOTE]
> Using a versionless filename like `dunamodmanager.AppImage` lets you replace the file on future
> updates without having to edit your `.desktop` entry.

---

## Step 2: Create the `.desktop` entry

Create `~/.local/share/applications/com.github.dunarand.dunamodmanager.desktop` (desktop entries
require an absolute path in `Exec=`, not `~` or `$HOME`):

```bash
mkdir -p ~/.local/share/applications
cat > ~/.local/share/applications/com.github.dunarand.dunamodmanager.desktop <<EOF
[Desktop Entry]
Name=Duna Mod Manager
Comment=Native Linux mod manager built to keep complex modlists working
Exec=$HOME/Applications/dunamodmanager.AppImage %u
Type=Application
Terminal=false
Categories=Game;
StartupWMClass=com.github.dunarand.dunamodmanager
MimeType=x-scheme-handler/nxm;x-scheme-handler/ror2mm;
Keywords=mod;manager;nexus;nexusmods;thunderstore;ror2mm;duna;
EOF
```

---

## Step 3: Register the URL handlers

Refresh the desktop database and set Duna Mod Manager as the default handler for `nxm://` and
`ror2mm://` links:

```bash
update-desktop-database ~/.local/share/applications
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
