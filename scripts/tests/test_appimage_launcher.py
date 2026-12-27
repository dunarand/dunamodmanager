"""Exercise the real AppRun against isolated mounted and extracted runtime fixtures."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[2] / "packaging/appimage/AppRun"


@pytest.fixture
def bundle(tmp_path):
    appdir = tmp_path / "bundle"
    bin_dir = appdir / "usr/bin"
    bin_dir.mkdir(parents=True)
    launcher = appdir / "AppRun"
    shutil.copyfile(LAUNCHER, launcher)
    launcher.chmod(0o700)
    loaders = appdir / "usr/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache.in"
    loaders.parent.mkdir(parents=True)
    loaders.write_text("@DMM_PIXBUF_DIR@")
    # Only stand in for the running CLI. Run other Python commands unchanged.
    python = bin_dir / "python3.14"
    python.write_text("""#!/bin/sh
set -eu
if [ "$2" != "-m" ]; then exec "$HOST_PYTHON" "$@"; fi
[ "$4" = "one-shot" ]
[ -s "$GDK_PIXBUF_MODULE_FILE" ]
if [ -z "${DMM_IMAGE_ID:-}" ]; then exit 0; fi
mv "$HOME/candidate" "$APPIMAGE"
sha256sum < "$APPIMAGE" | cut -d' ' -f1 > "$DMM_RESTART_FILE"
case "$FAULT" in
    mismatch) echo changed >> "$APPIMAGE" ;;
    shutdown) exit 42 ;;
esac
""")
    python.chmod(0o700)
    candidate = tmp_path / "candidate"
    candidate.write_text("""#!/bin/sh
set -eu
[ "$#" = 0 ]
[ "$PATH" = /usr/bin:/bin ]
[ -z "${APPDIR:-}${DMM_APPIMAGE:-}${GDK_PIXBUF_MODULE_FILE:-}${DMM_RESTART_FILE:-}" ]
[ ! -e "/proc/$$/fd/1023" ]
echo "new image: ${APPIMAGE_EXTRACT_AND_RUN:-mounted}"
""")
    candidate.chmod(0o700)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    image = tmp_path / "My App.AppImage"
    shutil.copyfile("/bin/sh", image)
    image.chmod(0o700)
    return {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "HOST_PYTHON": sys.executable,
        "APPDIR": str(appdir),
        "APPIMAGE": str(image),
        "DMM_DISABLE_WEBKIT_SHIM": "1",
        "TMPDIR": str(scratch),
    }


def launch(env, mode, fault=""):
    # The pinned runtime either waits as the parent, or execs AppRun while
    # holding a descriptor for the FUSE mount at 1023.
    launcher = str(Path(env["APPDIR"]) / "AppRun")
    if mode == "mounted":
        cmd = [
            sys.executable,
            "-I",
            "-c",
            """
import os,sys
os.dup2(os.open(os.environ['APPDIR'],os.O_DIRECTORY),1023)
os.execv(sys.argv[1],sys.argv[1:])
""",
            launcher,
            "one-shot",
        ]
    elif mode == "extracted":
        cmd = [
            env["APPIMAGE"],
            "-c",
            '"$1" one-shot; exit $?',
            "runtime",
            launcher,
        ]
    else:
        cmd = [launcher, "one-shot"]
    result = subprocess.run(
        cmd, env={**env, "FAULT": fault}, capture_output=True, text=True, timeout=15
    )
    assert not list(Path(env["TMPDIR"]).iterdir())
    return result


@pytest.mark.parametrize(("mode", "expected"), [("mounted", "mounted"), ("extracted", "1")])
def test_restart_releases_old_runtime_and_launches_once(bundle, mode, expected):
    result = launch(bundle, mode)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"new image: {expected}", result.stderr


@pytest.mark.parametrize("fault", ["shutdown", "mismatch", "noexec"])
def test_restart_rejects_failed_handoff(bundle, fault):
    if fault == "noexec":
        (Path(bundle["HOME"]) / "candidate").chmod(0o600)
    result = launch(bundle, "mounted", fault)
    assert result.returncode != 0
    assert not result.stdout


def test_direct_apprun_does_not_relaunch_inherited_image(bundle):
    result = launch(bundle, "direct")
    assert result.returncode == 0, result.stderr
    assert not result.stdout


@pytest.mark.parametrize("suffix", [" with spaces", ":copy"])
def test_webkit_shim_loads_from_renamed_mount(bundle, suffix):
    compiler = shutil.which("cc")
    if not compiler:
        pytest.skip("A C compiler is required to exercise LD_PRELOAD")
    original = Path(bundle["APPDIR"])
    mounted = original.rename(original.with_name(original.name + suffix))
    bundle["APPDIR"] = str(mounted)
    scratch = Path(bundle["TMPDIR"])
    bundle["TMPDIR"] = str(scratch.rename(scratch.with_name("temp dir")))
    bundle.pop("DMM_DISABLE_WEBKIT_SHIM")
    shim = mounted / "usr/lib/libdmm_webkit_reloc.so"
    subprocess.run(
        [compiler, "-shared", "-fPIC", "-x", "c", "-", "-o", str(shim)],
        input="int test_webkit_shim(void) { return 1; }\n",
        text=True,
        check=True,
    )
    (mounted / "usr/bin/python3.14").write_text(
        '#!/bin/sh\ngrep -Fq libdmm_webkit_reloc.so "/proc/$$/maps"\n'
    )
    result = launch(bundle, "mounted")
    assert result.returncode == 0, result.stderr
    assert "cannot be preloaded" not in result.stderr
