"""Native WebKit sandbox startup failures must stay inside the preflight child."""

import ctypes.util
import os
import shutil
import subprocess
import sys

import pytest

from dunamodmanager.gui.dependency_graph.sandbox import check_webkit_sandbox

pytestmark = pytest.mark.gui

_RESTRICTED_STARTUP = """
import ctypes
import os
import subprocess
from dunamodmanager.gui.dependency_graph.sandbox import check_webkit_sandbox

os.environ.pop("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", None)

class Comparison(ctypes.Structure):
    _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                ("a", ctypes.c_uint64), ("b", ctypes.c_uint64)]

lib = ctypes.CDLL("libseccomp.so.2")
lib.seccomp_init.argtypes = [ctypes.c_uint32]
lib.seccomp_init.restype = ctypes.c_void_p
lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
lib.seccomp_rule_add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
    ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Comparison)]
lib.seccomp_load.argtypes = [ctypes.c_void_p]
lib.seccomp_release.argtypes = [ctypes.c_void_p]
context = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
assert context
# Deny AF_NETLINK sockets: user namespaces still work, but bwrap cannot
# configure loopback when WebKit requests a network namespace.
rule = Comparison(0, 4, 16, 0)  # SCMP_CMP_EQ, AF_NETLINK
assert lib.seccomp_rule_add_array(context, 0x50001,
    lib.seccomp_syscall_resolve_name(b"socket"), 1, ctypes.byref(rule)) == 0
assert lib.seccomp_load(context) == 0
lib.seccomp_release(context)
minimal = subprocess.run(["/usr/bin/bwrap", "--unshare-user", "--ro-bind",
    "/", "/", "--", "true"], capture_output=True, timeout=5)
assert minimal.returncode == 0, minimal.stderr
result = check_webkit_sandbox()
assert not result.is_available, result
assert result.detail, result
print("preflight contained startup failure", flush=True)
"""


def test_preflight_survives_native_failure_after_user_namespace_probe_passes():
    if os.environ.get("GDK_BACKEND") != "x11":
        pytest.skip("Native WebKit probe requires the isolated Xvfb test runner")
    if not ctypes.util.find_library("seccomp") or not shutil.which("dbus-run-session"):
        pytest.skip("Native sandbox regression requires libseccomp and dbus-run-session")
    completed = subprocess.run(
        ["dbus-run-session", "--", sys.executable, "-c", _RESTRICTED_STARTUP],
        env={**os.environ, "GIO_USE_VFS": "local", "GTK_USE_PORTAL": "0"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "preflight contained startup failure" in completed.stdout


def test_preflight_ignores_packages_in_the_launch_directory(monkeypatch, tmp_path):
    package = tmp_path / "dunamodmanager"
    package.mkdir()
    marker = tmp_path / "shadow_imported"
    (package / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise SystemExit(0)\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    # Exercise child startup even on hosts without the optional sandbox tools.
    monkeypatch.setattr(
        "dunamodmanager.gui.dependency_graph.sandbox.os.access", lambda *_args: True
    )

    check_webkit_sandbox()

    assert not marker.exists()
