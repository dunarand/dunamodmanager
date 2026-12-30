#!/usr/bin/env bash
set -eo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
export REPO_ROOT

usage() {
    cat <<EOF
Duna Mod Manager — Docker Development Environment Runner

Usage:
  ./docker/run.sh [COMMAND] [OPTIONS]

Display Modes:
  broadway        Launch DMM with Broadway Web GUI at http://localhost:8085 (Default)
  native          Launch DMM natively using host Wayland / X11 display
  shell           Open an interactive bash shell in the container

Scenarios & Testing:
  scenario list   List all available scenario catalogs and active test state
  seed            Seed a scenario modlist into the container (e.g. ./docker/run.sh seed --scenario update_chains)
                  Supports: update_chains, dependencies, deploy_order, recipes, bisection,
                            stress (realistic modlist simulation), security
  phase           Toggle scenario phase in the container (e.g. ./docker/run.sh phase --set published)
  bisect          Run automated bisection in the container (e.g. ./docker/run.sh bisect --case culprit)
  scenario        Run any seed_modlist.py command in container (e.g. ./docker/run.sh scenario list)
  verify-games    Run offline headless game-config compatibility suite (e.g. ./docker/run.sh verify-games [--games ...])
  test            Run container smoke tests headlessly via Xvfb

Profiling & Benchmarks:
  recipe-inspect  Inspect recipe decisions and stress profile (e.g. ./docker/run.sh recipe-inspect [--stress] [--count 500])
  benchmark       Run engine batch performance benchmark (e.g. ./docker/run.sh benchmark [--suite SUITE] [--count 100] [--mock|--real] [--trials N] [--warmup N] [--json] [-o FILE])
  benchmark-ui    Run GTK 4 UI main-loop responsiveness & scheduling latency benchmark (alias: benchmark-gui) (e.g. ./docker/run.sh benchmark-ui [--suite SUITE] [--count 100] [--fps HZ] [--mock|--real] [--trials N] [--warmup N] [--json] [-o FILE])

Lifecycle & Maintenance:
  build           Build or rebuild the development container image
  reset           Purge container state volumes for a clean slate
  exec            Execute an arbitrary command in the container (e.g. ./docker/run.sh exec pytest)
  help            Show this help message

Benchmark Suites (benchmark):
  all | core | deploy-order | recipes | bisect | game-switch | dependencies | dep-analyzer | analytics
  (default extract mode: mock; opt-in: real via --real or --extract-mode real; dependencies and dep-analyzer are aliases)

UI Benchmark Suites (benchmark-ui / benchmark-gui):
  all | core | scroll | sort | deploy-order | dep-analyzer | dependencies | filter | game-switch | analytics | activity-feed
  (dependencies is an alias for dep-analyzer; target cadence: --fps HZ [rounds to GLib timeout ticks, not rendered FPS])

Environment Variables & Development Opt-outs:
  DMM_DEV_PLAINTEXT_KEYRING=0  Opt out of container plaintext keyring fallback (defaults to 1 in container)
  DMM_DEV_FAKE_API=0           Opt out of synthetic Nexus Mods API simulation
  DMM_DISABLE_WEBKIT_SANDBOX=1 Explicit workaround for WebKit namespace failures (disables its sandbox)
  BROADWAY_HOST_IP=0.0.0.0     Publish Broadway interface on all network interfaces (default: 127.0.0.1)
  DMM_UID / DMM_GID            Override container runtime UID/GID (default: current host user)
  XAUTHORITY                   Explicit X11 authorization cookie path (fallback: ~/.Xauthority)

Examples:
  ./docker/run.sh scenario list                  # List available catalogs and active state
  ./docker/run.sh seed --scenario update_chains  # Seed declarative scenario into container
  ./docker/run.sh seed --scenario stress --count 50  # Seed realistic modlist with 50 mods
  ./docker/run.sh broadway                       # Start GUI and open browser at http://localhost:8085
  ./docker/run.sh native                         # Display GUI directly on host desktop
  ./docker/run.sh phase --set published          # Trigger simulated Nexus update phase
  ./docker/run.sh bisect --case culprit          # Run automated bisection test case
  ./docker/run.sh bisect --case filtered_path    # Run bisection scoped by path patterns
  ./docker/run.sh recipe-inspect --stress        # Profile recipe transformations and drift
  ./docker/run.sh benchmark --suite all          # Run all engine benchmark suites (default: mock mode)
  ./docker/run.sh benchmark --suite core --real  # Run engine batch lifecycle with bounded synthetic payloads
  ./docker/run.sh benchmark --trials 3 --warmup 1 --json -o /home/dev/.cache/baseline.json # Run repeated engine trials and save to container cache volume
  ./docker/run.sh benchmark-ui --suite scroll    # Benchmark GTK 4 virtualized scrolling scheduling responsiveness
  ./docker/run.sh benchmark-ui --fps 30          # Benchmark UI main-loop latency at 30 Hz scheduling cadence
  ./docker/run.sh reset                          # Wipe container state and reset fake Steam libraries
EOF
}

# Parameterize UID/GID for container execution
export DMM_UID="${DMM_UID:-$(id -u)}"
export DMM_GID="${DMM_GID:-$(id -g)}"

cmd="${1:-broadway}"

# Ensure dedicated writable benchmark directory exists on host before running container commands
if [ "$cmd" != "help" ] && [ "$cmd" != "-h" ] && [ "$cmd" != "--help" ]; then
    mkdir -p "${REPO_ROOT}/benchmarks"
fi

case "$cmd" in
    broadway|"")
        shift || true
        echo "[dmm-docker] Starting Broadway Web GUI (bound to ${BROADWAY_HOST_IP:-127.0.0.1}:${BROADWAY_PORT:-8085})..."
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm --service-ports dmm-broadway gui "$@"
        ;;
    native|wayland|x11)
        shift || true
        echo "[dmm-docker] Starting native display GUI..."

        # Resolve native backend selection without exporting empty string
        if [ "$cmd" = "wayland" ]; then
            export GDK_BACKEND="${GDK_BACKEND:-wayland}"
        elif [ "$cmd" = "x11" ]; then
            export GDK_BACKEND="${GDK_BACKEND:-x11}"
        elif [ "$cmd" = "native" ]; then
            if [ -z "${GDK_BACKEND:-}" ]; then
                unset GDK_BACKEND
            fi
        fi

        # Exact Wayland display socket mount
        if [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -S "${XDG_RUNTIME_DIR}/${WAYLAND_DISPLAY}" ]; then
            export DMM_WAYLAND_SOCKET="${XDG_RUNTIME_DIR}/${WAYLAND_DISPLAY}"
        fi

        # Exact X11 authorization with temporary grant revocation trap
        if [ -n "${DISPLAY:-}" ]; then
            XAUTH="${XAUTHORITY:-${HOME}/.Xauthority}"
            if [ -f "${XAUTH}" ]; then
                export DMM_XAUTHORITY="${XAUTH}"
                export XAUTHORITY="${XAUTH}"
            elif command -v xhost &>/dev/null; then
                LOCAL_USER="${USER:-$(id -un 2>/dev/null || true)}"
                XHOST_OUT="$(xhost 2>/dev/null || true)"
                OWNED_XHOST_GRANT=""

                # Check if access control is already disabled or user already authorized
                if grep -qi "access control disabled" <<< "${XHOST_OUT}"; then
                    : # Broad host access already permitted by host; preserve state
                elif [ -n "${LOCAL_USER}" ] && grep -qiE "SI:localuser:(#${DMM_UID}|${LOCAL_USER})" <<< "${XHOST_OUT}"; then
                    : # Preexisting per-user grant found; preserve state
                elif [ -z "${LOCAL_USER}" ] && grep -qiE "SI:localuser:#${DMM_UID}" <<< "${XHOST_OUT}"; then
                    : # Preexisting UID grant found; preserve state
                elif grep -qi "LOCAL:" <<< "${XHOST_OUT}"; then
                    : # Preexisting local family grant found; preserve state
                else
                    # Add exact per-user authorization (never broad family +local: grant)
                    if xhost +si:localuser:"#${DMM_UID}" &>/dev/null; then
                        OWNED_XHOST_GRANT="si:localuser:#${DMM_UID}"
                    elif [ -n "${LOCAL_USER}" ] && xhost +si:localuser:"${LOCAL_USER}" &>/dev/null; then
                        OWNED_XHOST_GRANT="si:localuser:${LOCAL_USER}"
                    fi

                    if [ -n "${OWNED_XHOST_GRANT}" ]; then
                        cleanup_xhost() {
                            if [ -n "${OWNED_XHOST_GRANT:-}" ]; then
                                xhost -"${OWNED_XHOST_GRANT}" &>/dev/null || true
                                OWNED_XHOST_GRANT=""
                            fi
                        }
                        trap cleanup_xhost EXIT INT TERM
                    fi
                fi
            fi
        fi

        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-native gui "$@"
        ;;
    shell|bash)
        shift || true
        echo "[dmm-docker] Opening interactive container shell..."
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway bash "$@"
        ;;
    test)
        shift || true
        echo "[dmm-docker] Running headless container tests..."
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway test "$@"
        ;;
    verify-games)
        shift || true
        echo "[dmm-docker] Running offline game-config compatibility suite (--network none)..."
        docker run --rm --init \
            --network none \
            --user "${DMM_UID}:${DMM_GID}" \
            -e DMM_DEV_CONTAINER=1 \
            -e DMM_DEV_PLAINTEXT_KEYRING=1 \
            -e PYTHONPYCACHEPREFIX=/tmp/pycache \
            --tmpfs /home/dev:exec,mode=1777,size=512M \
            --tmpfs /tmp:exec,mode=1777,size=2G \
            --tmpfs /mnt/secondary_drive:exec,mode=1777,size=512M \
            -v "${REPO_ROOT}:/workspace/dunamodmanager:ro" \
            dunamodmanager-dev:latest \
            python docker/scenarios/verify_game_configs.py "$@"
        ;;
    recipe-inspect|inspect-recipes)
        shift
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway python docker/scenarios/inspect_recipes.py "$@"
        ;;
    benchmark)
        shift
        # Benchmark scratch I/O runs in RAM tmpfs; when invoking docker run directly, pass --tmpfs /tmp:exec,mode=1777,size=4G
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway python docker/scenarios/benchmark_stress.py "$@"
        ;;
    benchmark-ui|benchmark-gui)
        shift
        # Benchmark scratch I/O runs in RAM tmpfs; when invoking docker run directly, pass --tmpfs /tmp:exec,mode=1777,size=4G
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway python docker/scenarios/benchmark_ui_stress.py "$@"
        ;;
    build)
        echo "[dmm-docker] Building development container image..."
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" build
        ;;
    reset)
        echo "[dmm-docker] Resetting container state volumes..."
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" down -v --remove-orphans
        echo "[dmm-docker] Volumes removed. Next run will initialize a fresh clean slate."
        ;;
    seed)
        shift
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway python docker/scenarios/seed_modlist.py seed "$@"
        ;;
    phase)
        shift
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway python docker/scenarios/seed_modlist.py phase "$@"
        ;;
    bisect)
        shift
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway python docker/scenarios/seed_modlist.py bisect "$@"
        ;;
    scenario)
        shift || true
        subcmd="${1:-}"
        if [ "$subcmd" = "list" ] || [ -z "$subcmd" ]; then
            echo "[dmm-docker] Listing available scenario catalogs..."
            shift || true
            docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway python docker/scenarios/seed_modlist.py list "$@"
        else
            shift || true
            docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway python docker/scenarios/seed_modlist.py "$subcmd" "$@"
        fi
        ;;
    exec)
        shift
        docker compose -f "${SCRIPT_DIR}/docker-compose.yml" run --rm dmm-broadway "$@"
        ;;
    help|-h|--help)
        usage
        ;;
    *)
        echo "Unknown command: ${cmd}"
        usage
        exit 1
        ;;
esac
