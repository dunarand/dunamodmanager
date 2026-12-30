# Duna Mod Manager — Task Runner
set dotenv-load := false
set positional-arguments := true
export PATH := justfile_directory() + "/.venv/bin:" + env_var('PATH')

# Default recipe: show available tasks
default:
    @just --list

# -----------------------------------------------------------------------------
# Development & Application Execution
# -----------------------------------------------------------------------------

# Launch GTK 4 GUI locally (options: just run --help)
run *args:
    python -m dunamodmanager "$@"

# Launch GUI with simulated offline API and mock downloads (options: just run-offline --help)
run-offline *args:
    DMM_DEV_FAKE_API=1 DMM_DEV_FAKE_DOWNLOADS=1 python -m dunamodmanager "$@"

# Launch a developer harness: nxm|ror2mm|conflicts|mock-proton|troubleshoot|stress|launch (flags: just harness NAME --help)
harness name *args:
    dmm dev "$@"

# -----------------------------------------------------------------------------
# Quality Assurance & Code Health
# -----------------------------------------------------------------------------

# Format and auto-fix explicitly selected paths (for example: just fmt scripts/qa.py)
fmt +paths:
    ruff format "$@"
    ruff check --fix "$@"

# Static type checking
types:
    pyright

# Architectural & safety rule checks
lint-rules:
    python scripts/lint_rules.py

# Run all read-only linters and static checks
check:
    @python scripts/qa.py --compact --profile static

# Read-only completion gate: static checks, plugin/i18n validation, tests (profiles and options: just qa --help)
qa *args:
    @python scripts/qa.py "$@"

# -----------------------------------------------------------------------------
# Testing
# -----------------------------------------------------------------------------

# Run headless test suite
test *args:
    python -m scripts.pytest_xvfb "$@"

alias t := test

# Run test suite and report slowest test durations (default: top 10)
test-time *args:
    count="${1:-10}"; if [ "$#" -gt 0 ]; then shift; fi; python -m scripts.pytest_xvfb --durations="$count" "$@"

# Run unit and core service tests only
test-unit *args:
    python -m scripts.pytest_xvfb tests/unit tests/core "$@"

# Run integration tests only
test-int *args:
    python -m scripts.pytest_xvfb tests/integration "$@"

# Run GTK 4 GUI tests headlessly
test-gui *args:
    python -m scripts.pytest_xvfb tests/gui "$@"

# Explicit slower GUI fallback for environments that cannot create namespaces
test-broadway *args:
    DMM_TEST_DISPLAY=broadway pytest "$@"

# Run maintenance script tests
test-scripts *args:
    pytest scripts/tests "$@"

# Run tests with coverage summary
test-cov *args:
    python -m scripts.pytest_xvfb --cov=dunamodmanager --cov-report=term-missing "$@"

# Re-run only previously failed tests
test-failed *args:
    @python -m scripts.pytest_xvfb -p scripts.pytest_cached_failures --last-failed --last-failed-no-failures=none -o verbosity_test_cases=1 "$@"

# -----------------------------------------------------------------------------
# Localization (i18n) & Game Plugins
# -----------------------------------------------------------------------------

# Translation catalog tool; no arguments runs the strict audit (commands: just tr --help; flags: just tr CMD --help)
tr *args:
    if [ "$#" -eq 0 ]; then set -- audit --strict; fi; python scripts/i18n.py "$@"

# Report translation completeness for every locale, or one: [LOCALE] [-v|--verbose] [-a|--all]
tr-status *args:
    python scripts/i18n.py status "$@"

# Validate one game plugin by directory name, or every plugin when omitted
validate-plugin game="":
    if [ -n "$1" ]; then python scripts/validate_plugin.py "src/dunamodmanager/configs/plugins/$1/"; else python scripts/validate_plugin.py --all; fi

# -----------------------------------------------------------------------------
# Containerized Environment & Benchmarks (Docker)
# -----------------------------------------------------------------------------

# Start Docker environment (Broadway Web GUI at http://127.0.0.1:8085; commands: just dev help)
dev *args:
    ./docker/run.sh "$@"

alias d := dev

# Launch container GUI natively on host Wayland / X11 display
dev-native: (dev "native")

# Open interactive container shell
dev-shell: (dev "shell")

# Run container smoke tests headlessly
dev-test: (dev "test")

# Reset container volumes and fake Steam libraries
dev-reset: (dev "reset")

# Build or rebuild the development container image
dev-build: (dev "build")

# Daemon-free Docker environment, simulation, lint, type and shell checks (options: just qa --help)
qa-docker *args:
    @python scripts/qa.py --compact --profile docker "$@"

# Explicit Docker QA image setup; requires unique --image TAG --uid-image TAG and --log-dir DIR
qa-docker-build *args:
    @python scripts/docker_build.py "$@"

# Opt-in real-image tests; requires DMM_DOCKER_IMAGE and DMM_DOCKER_UID_IMAGE
qa-docker-images *args:
    @python scripts/qa.py --compact --profile docker-images "$@"

# Standalone Docker image integration checks, also run by qa-docker-images (flags: just dev-integration --help)
dev-integration *args:
    @python scripts/docker_integration.py "$@"

# Run container engine benchmarks for SUITE (suites and flags: just bench all --help)
bench *args:
    suite="${1:-all}"; if [ "$#" -gt 0 ]; then shift; fi; ./docker/run.sh benchmark --suite "$suite" "$@"

# Run container GTK 4 UI responsiveness benchmarks for SUITE (suites and flags: just bench-ui all --help)
bench-ui *args:
    suite="${1:-all}"; if [ "$#" -gt 0 ]; then shift; fi; ./docker/run.sh benchmark-ui --suite "$suite" "$@"

# Run an arbitrary command inside the container (e.g. just dev-exec pytest tests/docker)
dev-exec +args:
    ./docker/run.sh exec "$@"

# List scenario catalogs and the active scenario state
scenario-list: (dev "scenario" "list")

# Seed scenario NAME into the container (names: just scenario-list; flags: just scenario-seed NAME --help)
scenario-seed *args:
    name="${1:-update_chains}"; if [ "$#" -gt 0 ]; then shift; fi; ./docker/run.sh seed --scenario "$name" "$@"

# Show the remote Nexus update phase, or switch it (installed | published)
scenario-phase phase="":
    if [ -n "$1" ]; then ./docker/run.sh phase --set "$1"; else ./docker/run.sh phase; fi

# Remove seeded scenario mods and state, optionally for one --scenario NAME
scenario-reset *args:
    ./docker/run.sh scenario reset "$@"

# Run a bisection simulation for CASE (cases and flags: just scenario-bisect culprit --help)
scenario-bisect *args:
    case="${1:-culprit}"; if [ "$#" -gt 0 ]; then shift; fi; ./docker/run.sh bisect --case "$case" "$@"

# Inspect recipe decisions and stress profile (flags: just recipe-inspect --help)
recipe-inspect *args:
    ./docker/run.sh recipe-inspect "$@"

# Run offline headless game-config compatibility suite (flags: just verify-games --help)
verify-games *args:
    ./docker/run.sh verify-games "$@"

# Run offline game-config compatibility suite across all bundled plugins (flags: just verify-games-all --help)
verify-games-all *args:
    ./docker/run.sh verify-games --all-plugins "$@"

# -----------------------------------------------------------------------------
# Setup & Maintenance
# -----------------------------------------------------------------------------

# Bootstrap virtual environment with system site packages (for GTK4/PyGObject)
setup:
    uv venv --python 3.14
    uv sync --extra dev

# Sync dependencies using uv.lock
sync:
    uv sync --extra dev

# Remove caches and build artifacts
clean:
    rm -rf .pytest_cache .ruff_cache .coverage htmlcov dist build *.egg-info
    find . -type d -name "__pycache__" -exec rm -rf {} +
