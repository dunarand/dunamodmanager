# AppImage

The x86_64 AppImage builds against the project's Ubuntu 24.04 development image. Ubuntu 24.04 is the
minimum Ubuntu runtime. The bundle includes a relocatable Python 3.14 runtime and matching
PyGObject/Cairo extensions built against the Ubuntu libraries; it does not require Python or Python
bindings on the host. The build verifies the relocated interpreter before publishing the AppImage.
It includes the Lucide symbolic icon theme and the Duna Mod Manager desktop icon. It uses the host's
Fontconfig, installed fonts, and TLS certificate trust store. The Dependency Analyzer and WebKitGTK
6.0 Dependency Graph are both available. The bundle relocates its WebKitGTK helper processes and
injected bundle at runtime and uses the host's `/usr/bin/bwrap` and `/usr/bin/xdg-dbus-proxy` for
WebKit's web-process sandbox. On Ubuntu 24.04 LTS, Ubuntu 26.04 LTS, and derivatives that restrict
unprivileged user namespaces via AppArmor, opening the Dependency Graph requires a one-time
Bubblewrap AppArmor profile; see
[Dependency Graph sandbox restrictions](https://github.com/dunarand/dunamodmanager/wiki/DMM-Troubleshooting-Guide#dependency-graph-blocked-by-apparmor-or-sandbox-restrictions).

## Bundled GTK popup fix

The builder applies GTK's upstream null-surface guard to Ubuntu's GTK source, retaining the
distribution's existing patches and ABI. This prevents a pointer motion request from dereferencing a
popup surface that has already disappeared during window layout, which can occur while unstaging a
mod. The AppImage build requires this patched library and includes the patch and Ubuntu source
version under `usr/share/doc/dunamodmanager/`.

[Upstream GTK fix](https://gitlab.gnome.org/GNOME/gtk/-/commit/08713450e819dde8862715f04d4c09212a3faf46)

The source tarball uses the installed system GTK library; this bundled-library backport applies to
the AppImage only. An intermittent unstage crash remains reported for the Ubuntu 24.04 source
installation, even when subsequent launches succeed. See
[GTK crash troubleshooting](https://github.com/dunarand/dunamodmanager/wiki/DMM-Troubleshooting-Guide#intermittent-crash-when-unstaging-a-mod-on-older-gtk)
for the known issue and limits of the diagnosis.

## Mount-monitor warning

The AppImage can log `Error creating IO channel for /proc/self/mountinfo: Permission denied` when a
file or folder chooser opens. The bundled GLib 2.80.0 reports this when libmount cannot watch the
root-only `/run/mount/utab.lock` file. Reading the mount table itself succeeded during reproduction,
and the game-removal mount safety check passed.

A chooser may miss changes to mounted volumes while it is open. If a newly mounted volume is missing
from the chooser, enter its mount path directly. Upstream GLib 2.80.1 added a fallback for this
monitor failure.
[GLib 2.80.1 release notes](https://fuchsia.googlesource.com/third_party/github.com/GNOME/glib/+/refs/tags/2.80.1%5E%21/)

## Build

Run these commands from the repository root. Use `./docker/run.sh build` if the development image is
missing or its dependency lock is stale. Populate an empty tools cache before building.
[Restore the pinned tools](#restore-the-tools-cache)

```bash
checkout=$(pwd)
tools="$checkout/dist/appimage/tools"
output="$checkout/dist/appimage/builds/$(git rev-parse --short HEAD)"
mkdir -p "$tools" "$output"

docker build --file packaging/appimage/Dockerfile --tag dunamodmanager-appimage-builder \
    packaging/appimage
docker run --rm --network none --user "$(id -u):$(id -g)" --entrypoint /bin/bash \
    --mount "type=bind,source=$checkout,target=/src,readonly" \
    --mount "type=bind,source=$tools,target=/tools,readonly" \
    --mount "type=bind,source=$output,target=/output" \
    dunamodmanager-appimage-builder /src/packaging/appimage/build.sh /src /output /tools

(cd "$output" && sha256sum -c ./*.sha256)
```

Build tools, images, and transfer discs live under the ignored `dist/appimage/` directory so they
survive restarts and branch switches. The builder uses temporary space for the unpacked AppDir and
intermediate files.

## Restore the tools cache

If the tools directory is empty, download the pinned release assets and verify them before use.
[AppImage tool checksums](tools.sha256)

```bash
checkout=$(pwd)
tools="$checkout/dist/appimage/tools"
mkdir -p "$tools"
curl -fL -o "$tools/appimagetool" \
    https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage
curl -fL -o "$tools/runtime" \
    https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64
(cd "$tools" && sha256sum -c "$checkout/packaging/appimage/tools.sha256")
chmod +x "$tools/appimagetool"
```

For an offline VM transfer, put the AppImage and its checksum on the same disc. Unmount and eject
the previous disc before inserting the replacement, then check the checksum inside the guest before
opening the copied AppImage.
