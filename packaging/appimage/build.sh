#!/usr/bin/env bash
set -euo pipefail

recipe_dir=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=/dev/null
source /etc/os-release
[[ "$ID:$VERSION_ID:$(uname -m)" == ubuntu:24.04:x86_64 ]]
command -v file >/dev/null
command -v patchelf >/dev/null
source_dir=$(realpath "${1:?DMM checkout required}")
out=$(realpath -m "${2:?output directory required}")
tools=$(realpath "${3:?AppImage tool directory required}")
(cd "$tools" && sha256sum -c "$recipe_dir/tools.sha256")
cd "$source_dir"
read -r lock_digest _ < /etc/dmm-docker/uv.lock.sha256
if ! printf '%s  uv.lock\n' "$lock_digest" | sha256sum -c -; then
    printf 'Rebuild the Ubuntu development and AppImage builder images for this checkout.\n' >&2
    exit 1
fi

app_id=com.github.dunarand.dunamodmanager
architecture=x86_64-linux-gnu
system_lib=/usr/lib/$architecture
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
app="$work/AppDir"
lib="$app/usr/lib"
site="$lib/python3.14/site-packages"
share="$app/usr/share"
mkdir -p "$app/usr/bin" "$lib" "$share" "$site" "$out"

# Bundle the private runtime and its matching GI/Cairo extensions, never the
# Ubuntu system Python bindings. Keep the standalone prefix layout relocatable.
python=/opt/venv/bin/python
"$python" -c 'import sys; assert sys.version_info[:2] == (3, 14)'
prefix=$("$python" -c 'import sys; print(sys.base_prefix)')
cp -a "$prefix/lib/." "$lib/"
# Drop any base-interpreter site-packages (such as bundled pip) before copying the runtime venv.
rm -rf "$site"
mkdir -p "$site"
if [[ -d "$prefix/share" ]]; then
    cp -a "$prefix/share/." "$share/"
fi
"$python" -m hatchling build -t wheel -d "$work"
runtime_site=/opt/runtime-venv/lib/python3.14/site-packages
if [[ ! -d "$runtime_site" ]]; then
    printf 'Missing runtime-only site-packages at %s; rebuild the Ubuntu development and AppImage builder images.\n' "$runtime_site" >&2
    exit 1
fi
cp -a "$runtime_site/." "$site/"
rm -rf "$site"/dunamodmanager "$site"/dunamodmanager-*.dist-info "$site"/a1_coverage.pth
wheel=("$work"/dunamodmanager-*.whl)
"$python" -m zipfile -e "${wheel[0]}" "$site"
# GTK registers the symbolic icon theme from inside the Python package.
diff -qr src/dunamodmanager/gui/icons "$site/dunamodmanager/gui/icons"
for data in "$site"/dunamodmanager-*.data; do
    if [[ -d "$data/data/share" ]]; then
        cp -a "$data/data/share/." "$share/"
        rm -r "$data"
    fi
done
cp -L "$prefix/bin/python3.14" "$app/usr/bin/python3.14"
ln -s python3.14 "$app/usr/bin/python3"
cp -a "$system_lib"/{webkitgtk-6.0,girepository-1.0,gio,gdk-pixbuf-2.0} "$lib/"
test -f "$lib/gio/modules/libdconfsettings.so"
cp -a /usr/share/{glib-2.0,gtk-4.0,mime} "$share/"
# Compile GTK 4's own schemas separately so AppRun can keep them highest-priority
# while letting host desktop schemas (e.g. window button-layout overrides) take
# precedence over the bundled desktop schema fallback.
mkdir -p "$share/glib-2.0/gtk-schemas"
cp /usr/share/glib-2.0/schemas/org.gtk.gtk4.*.gschema.xml "$share/glib-2.0/gtk-schemas/"
glib-compile-schemas "$share/glib-2.0/gtk-schemas"
cp -a /usr/share/icons/Adwaita "$share/icons/"
install -Dm644 /usr/share/icons/hicolor/index.theme "$share/icons/hicolor/index.theme"
install -Dm644 "share/icons/hicolor/scalable/apps/$app_id.svg" \
    "$share/icons/hicolor/scalable/apps/$app_id.svg"
cp /usr/bin/bsdtar "$app/usr/bin/"
# Ubuntu's /usr/bin/7z is a dispatcher with a fixed system path. Keep the
# executable and its codec together so 7z works from the mounted AppImage.
install -Dm755 /usr/lib/7zip/7z "$lib/7zip/7z"
install -Dm644 /usr/lib/7zip/7z.so "$lib/7zip/7z.so"
cat > "$app/usr/bin/7z" <<'EOF'
#!/bin/sh
exec "$(dirname -- "$0")/../lib/7zip/7z" "$@"
EOF
chmod +x "$app/usr/bin/7z"

# GI modules are loaded by name, so explicitly seed the libraries referenced by
# the typelibs and include the ELF closures of Python and the bundled helpers.
find "$app/usr" -type l -name '*.so*' -xtype l -delete
mapfile -d '' native_files < <(find "$app/usr" -type f \( -name '*.so*' -o -executable \) -print0)
for soname in libgtk-4.so.1 libadwaita-1.so.0 libwebkitgtk-6.0.so.4 libjavascriptcoregtk-6.0.so.1 librsvg-2.so.2; do
    binary="$system_lib/$soname"
    cp -L "$binary" "$lib/$soname"
    native_files+=("$binary")
done
for binary in "${native_files[@]}"; do
    if [[ ! -e "$binary" ]]; then
        printf 'Missing native build input %s\n' "$binary" >&2
        exit 1
    fi
    case "$(file -bL "$binary")" in ELF*) ;; *) continue ;; esac
    dependencies=$(ldd "$binary")
    if [[ "$dependencies" == *'not found'* ]]; then
        printf '%s\n%s\n' "$binary" "$dependencies" >&2
        exit 1
    fi
    while read -r soname source; do
        case "$soname" in
            # Use the host's Fontconfig library with its system font rules.
            libfontconfig.so.*) continue ;;
            ld-linux*|libc.so.*|libm.so.*|libmvec.so.*|libdl.so.*|libpthread.so.*|librt.so.*|libresolv.so.*|libutil.so.*|libanl.so.*|libGL.so.*|libGLX.so.*|libGLdispatch.so.*|libEGL.so.*|libGLESv2.so.*|libvulkan.so.*|libgbm.so.*|libdrm.so.*|libwayland-*.so.*) continue ;;
        esac
        if [[ ! -e "$lib/$soname" ]]; then
            cp -L "$source" "$lib/$soname"
        fi
    done < <(awk '$2 == "=>" && $3 ~ /^\// {print $1, $3}' <<< "$dependencies")
done
find "$app/usr" -type f \( -name '*.so*' -o -executable \) -print0 |
while IFS= read -r -d '' binary; do
    case "$(file -b "$binary")" in ELF*) ;; *) continue ;; esac
    relative=$(realpath --relative-to="$(dirname "$binary")" "$lib")
    old_rpath=$(patchelf --print-rpath "$binary")
    rpath="\$ORIGIN/$relative"
    if [[ -n "$old_rpath" ]]; then
        rpath="$rpath:$old_rpath"
    fi
    patchelf --force-rpath --set-rpath "$rpath" "$binary"
done

# AppRun expands the loader paths for the current AppImage mount.
loaders="$lib/gdk-pixbuf-2.0/2.10.0"
sed "s|$system_lib/gdk-pixbuf-2.0/2.10.0/|@DMM_PIXBUF_DIR@/|g" \
    "$loaders/loaders.cache" > "$loaders/loaders.cache.in"
rm "$loaders/loaders.cache"
install -m755 "$recipe_dir/AppRun" "$app/AppRun"
ln -s ../../AppRun "$app/usr/bin/dunamodmanager"
install -m644 "$recipe_dir/$app_id.desktop" "$app/$app_id.desktop"
install -Dm644 "share/$app_id.metainfo.xml" "$share/metainfo/$app_id.metainfo.xml"
cp "$share/icons/hicolor/scalable/apps/$app_id.svg" "$app/"
mkdir -p "$share/doc/dunamodmanager"
cp LICENSE THIRD_PARTY_LICENSES.md "$share/doc/dunamodmanager/"
gcc -shared -fPIC -O2 -Wall -Wextra \
    -o "$lib/libdmm_webkit_reloc.so" \
    "$recipe_dir/webkit_reloc_shim.c" -ldl
# Precompile Python bytecode for the read-only AppImage filesystem so cold
# launches do not re-parse and compile every Python module from source.
"$app/usr/bin/python3.14" -I -m compileall -q -j 0 "$lib/python3.14"
# Exercise the relocated runtime and verify no dev/build packages were bundled,
# and that localized catalogs, aliases, and offline Help assets are present.
"$app/usr/bin/python3.14" -I -c "
import importlib.metadata, pathlib, sys, gi, cairo
from compression import zstd
assert sys.version_info[:2] == (3, 14)
bundled = {d.metadata['Name'].lower() for d in importlib.metadata.distributions()}
forbidden = sorted(bundled & {'pytest', 'pytest-mock', 'pytest-cov', 'ruff', 'pyright', 'pygobject-stubs', 'hatchling', 'editables', 'pip'})
assert not forbidden, f'Dev/build packages bundled in AppImage: {forbidden}'
import dunamodmanager
pkg_root = pathlib.Path(dunamodmanager.__file__).resolve().parent
assert (pkg_root / 'translations' / 'en-US.json').is_file(), 'Missing app en-US.json'
assert (pkg_root / 'translations' / '.metadata' / 'aliases.json').is_file(), 'Missing legacy aliases.json'
assert (pkg_root / 'configs' / 'plugins' / 'index.json').is_file(), 'Missing bundled plugin index.json'
assert list((pkg_root / 'configs' / 'plugins').rglob('translations/en-US.json')), 'Missing nested plugin translations'
wiki_root = pathlib.Path(sys.prefix) / 'share' / 'doc' / 'dunamodmanager' / 'wiki'
for page in ('Home.md', '_Sidebar.md', 'Glossary.md'):
    assert (wiki_root / page).is_file(), f'Missing offline wiki page {page}'
assert list((wiki_root / 'images').glob('*.png')), 'Missing offline wiki image assets'
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_foreign('cairo')
from gi.repository import Gtk, Adw
"
version=$("$python" -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')
image="dunamodmanager-v$version-x86_64.AppImage"
publication=$(mktemp -d "$out/.build.XXXXXXXX")
trap 'rm -rf -- "$work" "$publication"' EXIT
APPIMAGE_EXTRACT_AND_RUN=1 ARCH=x86_64 "$tools/appimagetool" \
    --runtime-file "$tools/runtime" "$app" "$publication/$image"
(
    cd "$publication"
    # A release above this limit cannot be installed by the full-file updater.
    "$app/usr/bin/python3.14" -I -c '
import os, sys
from dunamodmanager.core.services.appimage_update import IMAGE_LIMIT
if not 0 < os.path.getsize(sys.argv[1]) <= IMAGE_LIMIT:
    sys.exit("AppImage outside supported updater size range")
' "$image"
    sha256sum "$image" > "$image.sha256"
)
(
    flock -x 9
    mv -fT -- "$publication/$image" "$out/$image"
    mv -fT -- "$publication/$image.sha256" "$out/$image.sha256"
) 9<"$out"
