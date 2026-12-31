#!/usr/bin/env bash
set -eo pipefail

echo "====================================================="
echo "  Duna Mod Manager — Docker Development Environment  "
echo "====================================================="

# Sanitize GDK_BACKEND: an empty string causes Gdk.Display.get_default() to return None
if [ -z "${GDK_BACKEND:-}" ]; then
    unset GDK_BACKEND
fi

# Sanitize XAUTHORITY: an empty string causes X11 authorization errors
if [ -z "${XAUTHORITY:-}" ]; then
    unset XAUTHORITY
fi

# Reconcile writable QA/cache/report destinations when source mount is read-only
export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-${HOME}/.cache/pycache}"
export RUFF_CACHE_DIR="${RUFF_CACHE_DIR:-${HOME}/.cache/ruff}"
export DMM_QA_LOG_DIR="${DMM_QA_LOG_DIR:-${HOME}/.cache/dmm_qa}"
if [ -z "${PYTEST_ADDOPTS:-}" ]; then
    export PYTEST_ADDOPTS="-o cache_dir=${HOME}/.cache/pytest"
fi

# Ensure user-owned runtime directory without host runtime leakage
CONTAINER_RUNTIME_DIR="${TMPDIR:-/tmp}/runtime-$(id -u)"
mkdir -p "${CONTAINER_RUNTIME_DIR}"
chmod 0700 "${CONTAINER_RUNTIME_DIR}"
if [ -S "/tmp/wayland-sock" ]; then
    ln -sf "/tmp/wayland-sock" "${CONTAINER_RUNTIME_DIR}/${WAYLAND_DISPLAY:-wayland-0}"
elif [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -n "${WAYLAND_DISPLAY:-}" ] && [ -S "${XDG_RUNTIME_DIR}/${WAYLAND_DISPLAY}" ] && [ "${XDG_RUNTIME_DIR}" != "${CONTAINER_RUNTIME_DIR}" ]; then
    ln -sf "${XDG_RUNTIME_DIR}/${WAYLAND_DISPLAY}" "${CONTAINER_RUNTIME_DIR}/${WAYLAND_DISPLAY}"
fi
export XDG_RUNTIME_DIR="${CONTAINER_RUNTIME_DIR}"

WORKSPACE_DIR="${WORKSPACE_DIR:-/workspace/dunamodmanager}"
VENV_DIR="${VENV_DIR:-/opt/venv}"
DMM_METADATA_DIR="${DMM_METADATA_DIR:-/etc/dmm-docker}"

# Preserve Git commit and status provenance across host UID mappings
if command -v git >/dev/null 2>&1; then
    if ! git config --global --get-all safe.directory 2>/dev/null | grep -xF "/workspace/dunamodmanager" >/dev/null; then
        git config --global --add safe.directory /workspace/dunamodmanager
    fi
fi

# 1. Activate image-owned Python virtual environment
if [ -d "${VENV_DIR}/bin" ]; then
    export VIRTUAL_ENV="${VENV_DIR}"
    if [[ ":${PATH}:" != *":${VENV_DIR}/bin:"* ]]; then
        export PATH="${VENV_DIR}/bin:${PATH}"
    fi
fi

# 2. Stale-image detection
if [ -f "${WORKSPACE_DIR}/uv.lock" ] && [ -f "${DMM_METADATA_DIR}/uv.lock.sha256" ]; then
    EXPECTED_LOCK_HASH="$(awk '{print $1}' "${DMM_METADATA_DIR}/uv.lock.sha256" 2>/dev/null || true)"
    ACTUAL_LOCK_HASH="$(sha256sum "${WORKSPACE_DIR}/uv.lock" 2>/dev/null | awk '{print $1}' || true)"
    if [ -n "${EXPECTED_LOCK_HASH}" ] && [ -n "${ACTUAL_LOCK_HASH}" ] && [ "${EXPECTED_LOCK_HASH}" != "${ACTUAL_LOCK_HASH}" ]; then
        echo "[entrypoint] WARNING: Workspace dependency metadata (uv.lock) differs from container image!" >&2
        echo "[entrypoint] Container dependencies in ${VENV_DIR} were built for a different lockfile." >&2
        echo "[entrypoint] Please rebuild your development container image:" >&2
        echo "[entrypoint]   ./docker/run.sh build" >&2
    fi
fi

if [ -f "${WORKSPACE_DIR}/pyproject.toml" ] && [ -f "${DMM_METADATA_DIR}/pyproject.toml.sha256" ]; then
    EXPECTED_PYPROJECT_HASH="$(awk '{print $1}' "${DMM_METADATA_DIR}/pyproject.toml.sha256" 2>/dev/null || true)"
    ACTUAL_PYPROJECT_HASH="$(sha256sum "${WORKSPACE_DIR}/pyproject.toml" 2>/dev/null | awk '{print $1}' || true)"
    if [ -n "${EXPECTED_PYPROJECT_HASH}" ] && [ -n "${ACTUAL_PYPROJECT_HASH}" ] && [ "${EXPECTED_PYPROJECT_HASH}" != "${ACTUAL_PYPROJECT_HASH}" ]; then
        echo "[entrypoint] WARNING: Workspace project metadata (pyproject.toml) differs from container image!" >&2
        echo "[entrypoint] Container dependencies in ${VENV_DIR} were built for a different pyproject.toml." >&2
        echo "[entrypoint] Please rebuild your development container image:" >&2
        echo "[entrypoint]   ./docker/run.sh build" >&2
    fi
fi

# 3. Refresh editable installation if workspace repository is mounted
if [ -f "${WORKSPACE_DIR}/pyproject.toml" ]; then
    if [ ! -x "${VENV_DIR}/bin/python" ] || ! command -v uv >/dev/null 2>&1; then
        echo "[entrypoint] ERROR: Mounted workspace detected but Python/uv environment is missing in ${VENV_DIR}" >&2
        echo "[entrypoint] Refusing to silently execute baked application copy." >&2
        exit 1
    fi
    WHEEL_ARGS=()
    if [ -d "${DMM_METADATA_DIR}/wheels" ]; then
        WHEEL_ARGS=(--find-links "${DMM_METADATA_DIR}/wheels")
    fi
    # Target the container virtualenv explicitly, never touching any workspace .venv.
    # Use --no-build-isolation so build dependencies (hatchling, editables) bundled in VENV_DIR are used offline
    if ! uv pip install --no-build-isolation --link-mode=copy "${WHEEL_ARGS[@]}" --python "${VENV_DIR}/bin/python" --no-deps -e "${WORKSPACE_DIR}" >/dev/null; then
        echo "[entrypoint] ERROR: Failed to refresh editable installation for ${WORKSPACE_DIR}" >&2
        echo "[entrypoint] Refusing to silently execute baked application copy." >&2
        exit 1
    fi
fi

# Use baked harnesses when no interactive workspace is mounted.
SUPPORT_DIR="${WORKSPACE_DIR}"
if [ ! -f "${WORKSPACE_DIR}/pyproject.toml" ]; then
    SUPPORT_DIR="/opt/dmm-support"
fi

# 4. Seed Steam libraries if not already seeded
if [ -f "${SUPPORT_DIR}/docker/scenarios/seed_steam.py" ] && [ ! -f "${HOME}/.local/share/Steam/.dmm_seeded" ]; then
    echo "[entrypoint] Initializing clean synthetic Steam environment..."
    python3 "${SUPPORT_DIR}/docker/scenarios/seed_steam.py"
fi

# 5. Check requested command
CMD="${1:-gui}"

case "${CMD}" in
    gui)
        shift || true
        GUI_PID=""
        BROADWAY_PID=""
        # Run the GUI and its private D-Bus session in an owned process group.
        # dbus-run-session does not forward SIGTERM to the application.
        # shellcheck disable=SC2317,SC2329
        cleanup_gui() {
            if [ -n "${GUI_PID}" ]; then
                kill -TERM -- "-${GUI_PID}" 2>/dev/null || true
                wait "${GUI_PID}" 2>/dev/null || true
            fi
            if [ -n "${BROADWAY_PID}" ]; then
                echo "[entrypoint] Stopping Broadway daemon (PID ${BROADWAY_PID})..."
                kill "${BROADWAY_PID}" 2>/dev/null || true
                wait "${BROADWAY_PID}" 2>/dev/null || true
            fi
        }
        trap cleanup_gui EXIT
        trap 'exit 130' INT
        trap 'exit 143' TERM

        if [ "${GDK_BACKEND:-}" = "broadway" ]; then
            PORT="${BROADWAY_PORT:-8085}"
            DISPLAY_NUM="${BROADWAY_DISPLAY:-:5}"
            echo "[entrypoint] Starting GTK 4 Broadway Web Daemon on port ${PORT} (display ${DISPLAY_NUM})..."

            gtk4-broadwayd --port "${PORT}" --address 0.0.0.0 "${DISPLAY_NUM}" &
            BROADWAY_PID=$!

            # Bounded readiness check: wait up to 5s for the socket/port
            POLL_RC=0
            python3 -c '
import os, pathlib, socket, sys, time
pid = int(sys.argv[1])
port = int(sys.argv[2])
proc_stat = pathlib.Path(f"/proc/{pid}/stat")
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    try:
        os.kill(pid, 0)
        if proc_stat.is_file() and proc_stat.read_text(encoding="utf-8", errors="ignore").rpartition(") ")[2].startswith("Z"):
            sys.exit(2)
    except OSError:
        sys.exit(2)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
            sys.exit(0)
    except OSError:
        time.sleep(0.02)
sys.exit(1)
' "${BROADWAY_PID}" "${PORT}" || POLL_RC=$?

            if [ "${POLL_RC}" -eq 2 ]; then
                echo "[entrypoint] ERROR: gtk4-broadwayd exited unexpectedly on startup." >&2
                wait "${BROADWAY_PID}" || true
                exit 1
            elif [ "${POLL_RC}" -ne 0 ]; then
                echo "[entrypoint] ERROR: Timed out waiting for gtk4-broadwayd on port ${PORT}." >&2
                exit 1
            fi

            export BROADWAY_DISPLAY="${DISPLAY_NUM}"
            echo "-----------------------------------------------------"
            echo "  DMM GUI is accessible via your web browser:        "
            echo "  👉  http://localhost:${PORT}                       "
            echo "-----------------------------------------------------"

        fi
        if command -v dbus-run-session >/dev/null 2>&1; then
            setsid dbus-run-session -- dmm "$@" &
        else
            setsid dmm "$@" &
        fi
        GUI_PID=$!
        # Waiting on an asynchronous child lets Bash run signal traps immediately.
        GUI_EXIT=0
        wait "${GUI_PID}" || GUI_EXIT=$?
        exit "${GUI_EXIT}"
        ;;
    test)
        shift || true
        echo "[entrypoint] Running container smoke tests under xvfb..."
        exec "${SUPPORT_DIR}/docker/tests/smoke_test.sh" "$@"
        ;;
    shell|bash)
        shift || true
        if [ "$#" -eq 0 ]; then
            exec /bin/bash
        else
            exec /bin/bash "$@"
        fi
        ;;
    dmm)
        shift || true
        if command -v dbus-run-session >/dev/null 2>&1; then
            exec dbus-run-session -- dmm "$@"
        else
            exec dmm "$@"
        fi
        ;;
    python|python3|*/python|*/python3)
        if command -v dbus-run-session >/dev/null 2>&1; then
            exec dbus-run-session -- "$@"
        else
            exec "$@"
        fi
        ;;
    *)
        exec "$@"
        ;;
esac
