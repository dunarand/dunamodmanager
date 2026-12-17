# DMM Troubleshooting

## Intermittent crash when unstaging a mod on older GTK

**Known issue:** source installations, including release tarballs and local Git
checkouts, use the system GTK library. On GTK builds without the upstream popup
surface fix, unstaging a mod can terminate DMM with a segmentation fault. This
was observed on the initial unstage operation in an Ubuntu 24.04 tarball test;
later launches and repeated operations succeeded. A successful retry does not
establish that the problem is resolved or limited to the first launch.

The original report from an AppImage with an unpatched bundled GTK printed:

```text
/tmp/.mount_dunamohjmoGd/AppRun: line 28:  5929 Segmentation fault         (core dumped) "$bundle/usr/bin/python3.14" -I -m dunamodmanager.cli "$@"
```

The mount path, process ID, and line number vary. A source installation may print
only `Segmentation fault (core dumped)` or close without terminal output. These
messages describe a native crash; they do not identify this GTK bug by themselves.
The similar Ubuntu tarball failure has not been independently confirmed to have
the same native cause.

GTK can request pointer motion during window layout after a popup has lost its
surface. The upstream fix checks for that missing surface before making the
request. It is listed as GTK issue **#6817** in the
[GTK 4.17.6 development release notes](https://download.gnome.org/sources/gtk/4.17/gtk-4.17.6.news)
and is included in the subsequent GTK 4.18 stable series. For stable GTK versions
older than 4.18, check whether the distribution has backported
[the fix](https://gitlab.gnome.org/GNOME/gtk/-/commit/08713450e819dde8862715f04d4c09212a3faf46).
Version numbers alone cannot establish whether a distribution package is affected.
The Ubuntu GTK 4.14.5 source used for the AppImage build lacked this guard.

The current AppImage bundles the backport and passed repeated stage/unstage tests
on Fedora and Ubuntu 24.04. It uses its own GTK even on a host with newer system
libraries. The source installer provisions Python and its bindings, but does not
patch the system GTK; that installation method retains this known limitation.

If you encounter the crash:

1. Use the current patched AppImage, or a distribution GTK package containing the
   upstream fix. Updating Python or PyGObject alone does not replace native GTK.
2. Relaunch DMM and check deployment health and the mod's staging state before
   retrying. The process may have exited after part or all of the operation.
3. Report the DMM version, installation method, GTK package version, Wayland or
   X11 session, exact action, and terminal output. Say whether it happened on the
   first operation and whether retries succeeded. A core dump is not required.

For a managed source installation, print the GTK version loaded by DMM with:

```bash
~/.local/share/dunamodmanager/app/.venv/bin/python -c 'import gi; gi.require_version("Gtk", "4.0"); from gi.repository import Gtk; print(f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}")'
```

For an editable checkout, use `.venv/bin/python` instead. Include the distribution
package revision as well when checking for a backport.

## Missing icons

DMM ships its interface icons as SVGs. If DMM controls show placeholders, check
that the installation includes the `dunamodmanager/gui/icons/` directory.
For placeholders in standard GTK controls, check that the Adwaita icon theme
is installed.

## Black textures or flicker when switching window focus

DMM lets GTK select the renderer appropriate for its version and display backend.
Older DMM versions forced `GSK_RENDERER=gl`; GTK removed the legacy GL renderer in
4.18, so that setting no longer bypasses the newer OpenGL renderer.

If mod rows, banners, or previews briefly turn black, fully quit DMM before each
comparison (including any service instance). Otherwise the launch may activate
the existing process, whose renderer cannot change. Run the same focus-switching
sequence with the same game and selected mod:

```bash
env -u GSK_RENDERER dmm -v
GSK_RENDERER=ngl dmm -v
GSK_RENDERER=vulkan dmm -v
GSK_RENDERER=cairo dmm -v
```

Renderer names and availability depend on the installed GTK version; use
`GSK_RENDERER=help dmm` to list options and the GTK Inspector's **General** page
to confirm the renderer actually selected. On newer GTK versions `ngl` may be
an alias or unavailable; use the listed OpenGL option. Cairo is a software
fallback and may reduce performance. A successful Cairo run narrows the problem
to accelerated rendering or presentation, but does not identify a specific driver
bug.

To investigate renderer texture-cache collection separately, repeat a failing
GPU run with `GSK_CACHE_TIMEOUT=0` (collect before every frame) and then `-1`
(disable collection). These are temporary diagnostics: disabling collection can
increase memory usage. DMM's image cache and GSK's GPU cache are separate; evicting
an image from DMM's cache does not release the paintable owned by a `Gtk.Picture`.

Record the GTK version, graphics driver/GPU, desktop compositor, Wayland or X11
session, actual renderer, and whether the glitch follows an idle period. Capture
the affected transition with GTK Inspector's frame recorder. If Sysprof is
installed, `sysprof-cli -- dmm -v` records GTK frame-clock and renderer timings.
Compare focus transitions as well as scrolling; software/headless rendering
alone cannot validate a compositor- or GPU-specific fix.

See GTK's [renderer, cache, and profiling documentation](https://docs.gtk.org/gtk4/running.html)
for version-specific diagnostics. Keep renderer overrides local to the diagnostic
launch instead of changing the whole desktop session.

## Dependency Graph blocked by AppArmor or sandbox restrictions

DMM's Dependency Graph uses WebKitGTK 6.0, which requires Bubblewrap
(`/usr/bin/bwrap`) and `xdg-dbus-proxy` (`/usr/bin/xdg-dbus-proxy`) to sandbox
its web process. Before opening the graph, DMM loads a local WebKit page in a
disposable process using the same runtime and sandbox paths. If startup fails,
the application shows an informational dialog. The Dependency Analyzer remains
available regardless.

### Affected distributions

- **Ubuntu 24.04 LTS, Ubuntu 26.04 LTS, and Ubuntu-based distributions** that
  enforce `kernel.apparmor_restrict_unprivileged_userns = 1` without a default
  AppArmor profile for `/usr/bin/bwrap` block WebKitGTK's sandbox out of the box
  for AppImages and source/venv installations.
- **Fedora, Arch Linux, and Debian** allow unprivileged user namespaces by
  default and work out of the box as long as `bubblewrap` and `xdg-dbus-proxy`
  are installed.

### Allowing Bubblewrap in AppArmor (Ubuntu 24.04 / 26.04)

DMM never modifies system security settings automatically. If you want to use
the Dependency Graph on an affected Ubuntu system, you can apply a targeted
AppArmor profile for `/usr/bin/bwrap` yourself. First check whether
`/etc/apparmor.d/bwrap` already exists. If it does, preserve that policy and
consult your distribution's instructions instead of replacing it. The following
command refuses to overwrite an existing profile:

```bash
sudo sh -c 'set -C; cat > /etc/apparmor.d/bwrap' <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
EOF
sudo apparmor_parser -r /etc/apparmor.d/bwrap
```

You can verify that Bubblewrap works before reopening the Dependency Graph:

```bash
bwrap --unshare-user --unshare-net --unshare-pid --unshare-uts --unshare-ipc \
  --ro-bind / / -- true && echo "OK"
```

This command checks basic namespace support. Reopen the Dependency Graph to
exercise WebKit's complete startup check, including its D-Bus proxy.

### Security tradeoff

This profile keeps Ubuntu's global unprivileged user-namespace restriction
enabled for other binaries and keeps WebKit's own web-process sandbox active,
which is safer than setting `kernel.apparmor_restrict_unprivileged_userns=0`
globally. Because `/usr/bin/bwrap` is a general-purpose user-space tool,
granting it `userns` allows local processes that invoke `bwrap` to create user
namespaces—similar to the default behavior on Fedora, Arch Linux, and Debian.

To revoke the exception created above, unload it from the kernel **before**
removing the file:

```bash
sudo apparmor_parser -R /etc/apparmor.d/bwrap && sudo rm /etc/apparmor.d/bwrap
```

Deleting the file and reloading AppArmor alone does not unload the active policy.
Close DMM and any existing Bubblewrap processes before checking the restriction
with a new `bwrap --unshare-user --ro-bind / / -- true` invocation. On the
affected Ubuntu configuration, it should fail again. If you previously modified
an existing profile, restore and reload that original policy instead of removing
it.
