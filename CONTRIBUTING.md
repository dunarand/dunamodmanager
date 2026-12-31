# Contributing to dunamodmanager

Thank you for your interest in contributing to **dunamodmanager**! Whether you are adding support
for a new game, fixing a bug, or improving documentation, your contributions are welcome.

Please take a few moments to review these guidelines before submitting an issue or pull request.

---

## Table of Contents

1. [Code of Conduct](#code-of-conduct)
2. [AI-Assisted Contributions](#ai-assisted-contributions)
3. [Ways to Contribute](#ways-to-contribute)
   - [Reporting Bugs](#reporting-bugs)
   - [Requesting Features](#requesting-features)
   - [Choosing a Discussion Category](#choosing-a-discussion-category)
   - [Issue and Pull Request Template Checks](#issue-and-pull-request-template-checks)
   - [Authoring Game Plugins](#authoring-game-plugins)
   - [Localization & Translations](#localization--translations)
   - [Code Contributions](#code-contributions)
4. [Development Environment Setup](#development-environment-setup)
5. [Running the Application](#running-the-application)
6. [Development & Simulation Harness](#development--simulation-harness)
7. [Testing & Quality Assurance](#testing--quality-assurance)
8. [Architectural & Coding Guidelines](#architectural--coding-guidelines)
9. [Protected Files Notice](#protected-files-notice)
10. [Git Workflow & Conventional Commits](#git-workflow--conventional-commits)
11. [Release Stages](#release-stages)

---

## Code of Conduct

Participation in **dunamodmanager** is governed by our [Code of Conduct](CODE_OF_CONDUCT.md). By
contributing to this repository, you agree to abide by its standards.

---

## AI-Assisted Contributions

We welcome contributions assisted by AI tools (such as GitHub Copilot, Claude, Gemini, ChatGPT,
etc.). However,
**all generated code must be thoroughly inspected, tested, and understood by the human author**.
Unreviewed, automated bot pull requests or spam will be closed immediately.

---

## Ways to Contribute

### Reporting Bugs

If you encounter a bug or unexpected crash:

1. Search existing issues to ensure it hasn't already been reported.
2. Open a new issue using the **[Bug Report](.github/ISSUE_TEMPLATE/bug_report.yml)** template.
3. Briefly describe the problem and what happened or how to reproduce it. Intermittent bugs and
   reports from older releases are welcome. Add your DMM version, installation method (AppImage or
   source), Linux distribution, and logs if available. Desktop and display-server details help with
   GUI problems. To export diagnostics, use `dmm log export --out dmm-diagnostics.json` and review
   the output for personal information before sharing it.

### Requesting Features

Use [Ideas](https://github.com/dunarand/dunamodmanager/discussions/categories/ideas) to explore a
problem, compare possible approaches, or ask whether a capability would be useful. Use a
**Feature Request issue** when you can describe a specific problem and the desired behavior clearly
enough to track implementation. You do not need prior discussion or maintainer approval to file a
concrete request.

1. Search existing issues and discussions; add to an existing topic when it covers your request.
2. Open a new issue using the **[Feature Request](.github/ISSUE_TEMPLATE/feature_request.yml)**
   template.
3. Explain the problem or use case and the desired behavior. Link any earlier Ideas discussion so
   decisions and alternatives remain discoverable; keep implementation progress in the issue.

### Choosing a Discussion Category

- **Ideas**: Explore possible features and alternatives before there is a concrete implementation
  request. See [Requesting Features](#requesting-features) for when to open an issue.
- **General**: Share your setup, modding experiences, introductions, and broad feedback. A casual
  report that you enjoy using DMM belongs here.
- **Compatibility Testing**: Record reproducible distro or bundled game configuration test results,
  including DMM version, environment, checks exercised, and outcomes. Use the structured form even
  when every check passes. These reports provide evidence for the compatibility matrix; general
  impressions belong in General. For a failure, also open or link a bug issue to track the fix.
- **Q&A**: Ask for help using DMM or understanding configuration. Include what you tried and your
  environment. Report confirmed defects through the bug issue forms.
- **Development**: Discuss implementation plans, architecture, plugin design, and substantial
  changes before a pull request. Link the relevant issue; use Ideas for exploring user needs.
- **Translations**: Discuss localization tooling, terminology, and future language support.
  Translation submissions remain paused during alpha; see
  [Localization & Translations](#localization--translations).
- **Announcements**: Maintainers publish release news, project updates, and actions for users.

### Issue and Pull Request Template Checks

Issues require only **Summary** and **Details**: what the problem or request is, and what happened
or what outcome you want. Everything else is optional. Game requests do not require researching
installation paths or deployment rules. Prior issue-form headings are also accepted for existing
reports.

Pull requests require only **Summary** and **Validation**: what changed and why, and how you
verified it. Include check results and limitations; if checks were not run, explain why. Related
issue links are optional. Contribution rules below still apply, including human verification of
AI-assisted code before opening a PR; removing checkboxes does not waive these responsibilities.

Checks run when an issue or PR is opened, edited, or reopened, and when a PR receives commits or is
marked ready for review. Missing or placeholder answers add a `needs-info` label and create or
update one feedback comment. Edit the body to supply short answers; the label is removed and the
comment updated automatically when complete. The runner manages this label on both issues and PRs;
reserve it for template feedback. Other labels are preserved. Issues remain open, and PR draft state
remains under contributor control. No automatic closing or promotion to ready for review occurs.
Heading capitalization and level do not matter. These checks establish minimum information, not
usefulness or correctness; maintainers still triage reports and review contributions.

The workflows become active after they reach the default branch. Maintainers can require the
`PR template` commit status in branch protection or a ruleset to block merges with incomplete
templates. The workflow publishes that status on the PR's head commit and reads validation code and
templates from the trusted base branch. Repository protection settings are configured separately.

### Authoring Game Plugins

Game support in dunamodmanager is completely plugin-driven! Adding a new game or improving an
existing one rarely requires writing Python code; instead, games are configured via declarative YAML
files:

- `game.yaml`: Directories, staging root definitions, load order behaviors, and collision handling.
- `troubleshoot.yaml`: Diagnostic health checks, sanity tests, and self-healing fixes (or
  `troubleshooting.yaml`).
- `tools.yaml`: Launchers, script extenders, and third-party modding tools.

To request or contribute game plugins:

- For requests, use the **[New Game Support Request](.github/ISSUE_TEMPLATE/game_request.yml)**
  template.

- For bugs or rule updates in existing plugins, use the
  **[Game Plugin Bug or Rule Update](.github/ISSUE_TEMPLATE/game_plugin_bug.yml)** template.

- To author a plugin yourself, see the starter template in
  **[docs/examples/starter_plugin/](docs/examples/starter_plugin/)** and consult
  **[Game Config Schema](https://github.com/dunarand/dunamodmanager/wiki/Game-Config-Schema)** for
  full schema specifications.

- Validate your plugin before opening a pull request:

  ```bash
  just validate-plugin <game_domain>
  ```

### Localization & Translations

Use the [Glossary](docs/wiki/Glossary.md) for feature names. Edit
[the terminology registry](docs/terminology.yaml) to change an English concept while preserving its
stable ID, including an example, guide link, related concepts, implementation identifiers, and
translation guidance. Locale maintainers can add optional companion files under
`docs/terminology/<locale>.yaml` keyed by concept ID to supply preferred locale terms and usage
notes. Run `python scripts/terminology.py --write` to regenerate `docs/wiki/Glossary.md` and
available localized glossaries (`docs/wiki/locales/<locale>/Glossary.md`), and
`python scripts/terminology.py --audit` to review discouraged wording in context.

The localization architecture, review tooling, CI synchronization, and packaged resource contracts
are ready for reopening community translations in beta (tracked in #34; the first reviewed
non-English release is tracked separately in #38). Community translation PRs remain paused until
beta opens; English copy fixes and localization tooling improvements are welcome now.

#### Maintaining the translation tools

Run `just tr` for the strict audit or `just tr --help` for the command list. The entry points
`scripts/i18n.py`, `scripts/terminology.py`, and `scripts/i18n_evidence.py` load the
[translation tools](scripts/i18n_tools/). The application uses
[core/i18n](src/dunamodmanager/core/i18n/) at runtime and does not import the tools.

- Start in `cli.py` for argument parsing and command dispatch. The `*_commands.py` modules
  coordinate catalog edits, reviews, synchronization, and reporting.
- For audit changes, see `audit.py` and `validation.py`. The scanners in `references.py` and
  `hardcoded.py` inspect source code. `coverage.py` combines usage, catalogs, and review metadata.
- Keep plugin field discovery in `scripts/plugin_messages.py` so plugin validation and translation
  checks agree. Keep the privileged PR comment publisher in `scripts/i18n_comment.py` standalone.

Import the relevant module from `scripts.i18n_tools` in regression tests. Run `just test-scripts`
after changing the tools, alongside `just tr` to check the repository catalogs.

#### Catalog Ownership

Keep every message in the catalog owned by its declaring source:

- **Application UI, CLI, and common errors**: `src/dunamodmanager/translations/<locale>.json`
- **Game plugins**: `src/dunamodmanager/configs/plugins/<game_domain>/translations/<locale>.json`
  (referenced via `i18n:local.<key>`)
- **Shared troubleshooting workflows**:
  `src/dunamodmanager/configs/plugins/_workflows/<workflow_id>/translations/<locale>.json`
  (referenced via `i18n:local.<key>`)
- **Shared generic plugin messages**:
  `src/dunamodmanager/configs/plugins/generic/translations/<locale>.json` (referenced via
  `i18n:shared.<key>`)
- **Optional in-app Help pages**: `docs/wiki/locales/<locale>/<Page>.md` with optional
  `navigation.json` labels and a `manifest.json` tracking reviewed English digests. Complete Help
  coverage is optional; untranslated, unreadable, or withdrawn pages fall back to English by whole
  page, and generated `Glossary.md` pages are excluded from manual Help translation queues.

Keep tool names, game names, identifiers, paths, commands, and URLs literal. Preserve formatting
placeholders and plural forms, and validate changes with `just tr`
(`python scripts/i18n.py audit --strict`). Locale catalogs can be partial because missing entries
fall back to English.

#### Beta Translator & Maintainer Workflow

Translators can edit JSON catalogs or Help Markdown directly in the GitHub web editor or locally
without manually editing `.metadata/` files or calculating hashes:

- **Inspect pending work**: `just tr pending <locale>` (supports `--plugin <id>`, `--workflow <id>`,
  `--component app|generic|workflow|game`, `--missing`, and `--outdated`). Shows file usage,
  previous/current English, existing translation, and locale terminology guidance with fallback and
  stale-guidance indicators. Use `--component help` with `pending` or `review` for Markdown pages.
  Enter `@path/to/page.md` to import a translated page. Accepting a page saves the reviewed English
  text and its digest in the locale manifest.
- **Review locally or via GitHub**: `just tr review <locale>` supports editing, accepting unchanged
  wording, skipping, or quitting. Use `--prepare-review-list <file>` or the **Translation Review**
  GitHub Actions workflow (`i18n-review.yml`) to confirm unchanged wording without editing catalog
  files.
- **Validate locally**: `just tr validate <locale>` runs the same contract, metadata, Help, and
  terminology checks as CI.
- **Rename or move English keys**: Developers declare key moves once with
  `just tr rename <old_key> <new_key>` (supporting `[owner::]key`). CI (`i18n-sync.yml`) propagates
  declared moves, prunes deleted keys, reconciles confirmed reviews, regenerates derived glossaries,
  and maintains one rolling synchronization PR. Pull requests receive a read-only projected impact
  report (`i18n-pr-impact.yml`), and the pinned **Translation Progress Dashboard**
  (`i18n-dashboard.yml`) tracks Application, Plugins, and Help progress separately.

For GitHub review, download `review-preview.md`, check the approved entries, then submit the header
and checked rows together on one line in the workflow’s confirmations field. The bot opens a PR with
the resulting metadata.

### Code Contributions

Please discuss substantial architectural changes or large features via an Issue or Discussion first
before spending time writing code.

Before submitting a change:

- Add or update tests for changed behavior, including relevant failure cases. Tests should verify
  observable outcomes, use synthetic game data, and avoid arbitrary sleeps.
- Run the read-only completion gate, `just qa --compact`, for application code. For maintenance
  scripts and CI tooling, also run `just test-scripts`. Report narrowed checks and any checks you
  could not run in the PR's Validation section. Limit formatting fixes to intended paths.
- For game plugins, validate the schema, confirm paths on Linux / Proton, and test installing and
  uninstalling a sample mod. Ensure `game_id` identifies the game and `domain_name` matches the
  Nexus domain and plugin directory.
- For English copy or localization infrastructure, preserve placeholders and plural forms and run
  `python scripts/i18n.py audit --strict`. Community translations remain paused during alpha.
- Follow the architectural rules below. Security fixes must preserve traversal protections and keep
  API keys and other sensitive data out of logs. Coordinate protected-path changes with a maintainer
  as described under [Protected Files Notice](#protected-files-notice).

---

## Development Environment Setup

### 1. System Dependencies

`dunamodmanager` requires Python 3.14+ and native GTK 4, Libadwaita, and WebKitGTK 6.0 libraries
with their introspection typelibs. Ubuntu 24.04 is the minimum Ubuntu build/runtime baseline.
Install [uv](https://docs.astral.sh/uv/getting-started/installation/) for private Python
provisioning and dependency syncing, and [just](https://just.systems/man/en/packages.html) for
development and QA recipes.

The lockfile provides Linux source distributions for PyGObject and pycairo. `uv sync --extra dev`
builds matching extensions into the private environment; distribution bindings compiled for another
Python version are not reused. The builds need a C compiler, `pkg-config`, Cairo development files,
and GIRepository 2.0 development files (GLib >=2.80). uv's managed Python supplies its own Python
headers. [PyGObject build prerequisites](https://pygobject.gnome.org/getting_started.html)

#### Arch Linux / CachyOS / Manjaro

```bash
pacman -S python gcc pkgconf cairo glib2-devel gobject-introspection \
  gtk4 libadwaita webkitgtk-6.0 gsettings-desktop-schemas 7zip adwaita-icon-theme
```

#### Fedora

```bash
dnf install gcc pkgconf-pkg-config python3-devel cairo-devel cairo-gobject-devel \
  glib2-devel gobject-introspection-devel gtk4-devel libadwaita-devel \
  webkitgtk6.0-devel gsettings-desktop-schemas p7zip p7zip-plugins adwaita-icon-theme
```

#### Ubuntu 24.04+ / Debian 13+

```bash
apt install build-essential pkg-config python3-dev libcairo2-dev \
  libgirepository-2.0-dev gobject-introspection libgtk-4-dev libadwaita-1-dev \
  libwebkitgtk-6.0-dev gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-webkit-6.0 \
  gsettings-desktop-schemas p7zip-full adwaita-icon-theme librsvg2-common
```

#### openSUSE Tumbleweed

```bash
zypper install gcc pkg-config python3-devel cairo-devel glib2-devel \
  gobject-introspection-devel gtk4-devel libadwaita-devel \
  typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 typelib-1_0-WebKit-6_0 \
  gsettings-desktop-schemas adwaita-icon-theme
```

#### Headless GUI Tests

Application test recipes (`just test`, `just test-gui`, and the related application test shortcuts)
and application QA profiles use isolated Xvfb by default. Install Bubblewrap (`bwrap`) and Xvfb; on
Ubuntu and Debian:

```bash
sudo apt install bubblewrap xvfb
just test-gui
```

The launcher runs pytest and Xvfb together in a private `/tmp` and a private network namespace.
Localhost services started by the tests still work. Services on the host network and files in the
host's `/tmp` are unavailable inside the launcher. It requires a Linux environment that allows
Bubblewrap's namespaces. For direct Just runs, keep report and coverage destinations inside the
checkout; other host paths are read-only and the launcher's `/tmp` is temporary. QA manages its own
report mount and preserves its configured report destinations. Restricted containers, disabled user
namespaces, or AppArmor policy can prevent startup even when the packages are installed. See the
[Bubblewrap troubleshooting guidance](https://github.com/dunarand/dunamodmanager/wiki/DMM-Troubleshooting-Guide)
for policy restrictions. The application CI jobs already install these tools and configure
Bubblewrap permissions.

If namespaces are unavailable, explicitly use the slower Broadway backend:

```bash
just test-broadway tests/gui
just qa --compact --broadway --profile tests -- tests/gui
```

This fallback requires `gtk4-broadwayd` (`libgtk-4-bin` on Ubuntu and Debian). Its test server uses
Unix sockets in a private runtime directory. Without a connected client, Broadway limits GTK frame
updates to 1 Hz, so layout/paint tests can run much slower. An unavailable Xvfb sandbox reports
failure instead of silently falling back. Native sandbox probes that require Xvfb are skipped on
Broadway, so use the default launcher for full application validation. Direct `pytest` retains the
Broadway path for compatibility; `pytest -m 'not gui'` needs neither display server nor Bubblewrap.
Script-only tests (`just test-scripts`) also keep their existing plain-pytest entry point.

#### Interface icons

Use the named roles in `src/dunamodmanager/gui/symbolic_icons.py` for DMM controls. The bundled GTK
symbolic SVGs live under `src/dunamodmanager/gui/icons/hicolor/scalable/actions/`. Preserve the
Lucide outlines as filled paths and verify the icon in both light and dark appearances.

---

### 2. Option A: Local Virtual Environment Setup

Clone the repository and set up a virtual environment using `uv` (recommended) or standard
`python3 -m venv`:

> [!TIP]
> Use an isolated environment with Python 3.14. uv downloads it when needed, including on Ubuntu
> 24.04, whose system Python remains 3.12.

#### Using `uv`

```bash
git clone https://github.com/dunarand/dunamodmanager.git
cd dunamodmanager
just setup
# (or manually: uv venv --python 3.14 && uv sync --extra dev)
source .venv/bin/activate
```

#### Using `python3 -m venv`

```bash
git clone https://github.com/dunarand/dunamodmanager.git
cd dunamodmanager
python3.14 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

---

### 3. Option B: Containerized Development (Docker)

If you prefer testing in an isolated, neutral environment without touching your local system
configurations or real Steam libraries:

```bash
# Launch DMM with the Broadway Web GUI (Open http://localhost:8085 in your browser)
just dev          # or: ./docker/run.sh broadway

# Or launch natively using host Wayland / X11 display
just dev native   # or: ./docker/run.sh native

# Run automated container smoke tests headlessly via Xvfb
just dev test     # or: ./docker/run.sh test

# Reset container state to a clean slate
just dev reset    # or: ./docker/run.sh reset
```

> **Tip:** You can also use the short alias `just d` (e.g. `just d`, `just d native`,
> `just d shell`).

For full details on the container environment, Broadway browser streaming, dev keyring, and
synthetic Steam seeding, see
**[Docker Dev Environment](https://github.com/dunarand/dunamodmanager/wiki/Docker-Dev-Environment)**.

---

## Running the Application

Launch the development build directly from your virtual environment:

```bash
# Launch the GTK4 GUI
just run

# Or launch the CLI
just run --help
```

---

## Development & Simulation Harness

To develop and test UI workflows without live API keys, active game installations, or large
downloads, use the built-in development harness flags:

| Flag | Purpose |
| :--- | :--- |
| `DMM_DEV_FAKE_DOWNLOADS=1` | Injects synthetic multi-gigabyte downloads (5 GB and 25 GB) into the active download queue with live progress simulation, speed metrics, pause/resume, and cancellation. |
| `DMM_DEV_TEST_NXM=1`<br>*(or `dmm dev nxm`)* | Dispatches a synthetic unmanaged game NXM link on launch to test the unmanaged game detection and add game dialog workflows. |
| `DMM_DEV_FAKE_ACTIVITY=1` | Injects realistic timestamped activity feed records (deployments, conflicts, updates, errors) into the activity view and navigation badge. |
| `DMM_DEV_FAKE_UPDATE=1`<br>*(or `dmm update --simulate`)* | Simulates an available upstream application update to test update notifications and dialogs. |
| `DMM_DEV_FAKE_API=1` | Activates `FakeNexusClient` for offline UI development without an API key or network. |
| `DMM_DEV_FAKE_ARCHIVES=1` | Enables synthetic archive and multi-step FOMOD generator fixtures for installer testing. |
| `DMM_DEV_STRESS_MODS=N`<br>*(or `dmm dev stress --mods N`)* | Injects $N$ synthetic mods into the library to stress-test list virtualization, search, and category grouping under load. |
| `DMM_DEV_FAKE_CONFLICTS=1`<br>*(or `dmm dev conflicts`)* | Injects physical, variant, and load-order collisions to test Deployment Health and conflict resolution matrix. |
| `DMM_DEV_MOCK_PROTON=1`<br>*(or `dmm dev mock-proton`)* | Simulates Steam installation, Steam library folders, and Proton compatibility prefix for Steam Deck and Linux tool testing. |
| `DMM_DEV_FAKE_TROUBLESHOOT=1`<br>*(or `dmm dev troubleshoot`)* | Injects simulated crash logs, missing dependencies, and deployment warnings into the Troubleshooting & Diagnostics engine. |
| `DMM_DEV_SLOW_IO_MS=MS`<br>*(or `dmm dev launch --slow-io-ms MS`)* | Instruments SQLite queries and main-thread I/O operations, logging warnings and capturing stack traces when I/O exceeds threshold milliseconds. |

**[Read the Full Development & Simulation Harness Guide](https://github.com/dunarand/dunamodmanager/wiki/Development-Harness)**

---

## Testing & Quality Assurance

Before submitting a pull request, ensure all tests and quality checks pass locally:

```bash
just qa --compact
```

This read-only completion gate runs formatting/lint, architectural checks, strict catalog
validation, plugin validation, type checks, and application tests. All `tests/docker/` tests are
excluded, regardless of installed Docker/images. Use the dedicated Docker profiles below and
`just test-scripts` for maintenance tests. Format only intended files with `just fmt <paths>`. Quote
each path containing spaces, as in `just fmt "path with spaces/example.py"`. Use
`just qa --compact --profile static` for intermediate checks; its result explicitly says tests were
skipped. Forward pytest options after `--`, for example `just qa --compact -- -k 'alpha or beta'`. A
narrowed run is reported as such. Use pytest directly for collection, fixture, or version queries. A
test check requires a completed session and fresh JUnit results with at least one executed test
case.

Use `just qa` to see pytest's live output. The same output is saved in the command log.
`just qa --compact` prints a short test outcome and a failure excerpt when needed. The test deadline
applies regardless of output mode.

Use `just test-failed` to rerun cached failures. A test that passes on rerun is removed from
pytest's cache. If no cached failures match, pytest exits with its no-tests-collected status (5).

Each run writes `summary.json` beside its full logs. Each test check records its run-specific report
path in the `junit` field. QA manages that report path. Relative artifact paths resolve from the
directory where you invoke QA. Use `--json-summary "path with spaces/summary.json"` for an
additional copy and `--compare-to PREVIOUS.json` to identify new, unchanged, and resolved
diagnostics. Comparison requires matching scope and executed commands; parsing diagnostics is best
effort and never changes failure status. Locations are preserved, so moving code can appear as
resolved/new diagnostics; repeated errors at new call sites remain visible.
`just qa --plan --profile ci` lists the selected commands, detected prerequisite problems, and
expected artifact paths without running checks or creating files. The displayed `<run>` and
`<session>` are placeholders for unique directory names. `--keep-going` runs available checks when a
prerequisite is missing and returns a failure for the incomplete gate. The summary records the
profile, forwarded pytest arguments, type-check exclusions, command durations and exit codes, and
checks omitted by preflight or fail-fast behavior. A narrowed or static pass does not claim a full
gate pass.

CI routes changes by path (`scripts/ci_changes.py`): scoped changes (such as translations, wiki
pages, game plugins, or packaging metadata) run their dedicated lanes, while runtime, dependency, or
test changes run the full matrix (Python 3.14 with `--profile ci` and Python 3.15 with
`--profile tests`). `ci` additionally requires ShellCheck, AppStream, and desktop-file-utils.
Markdown changes are also checked with `rumdl`. Python dependencies come from
`uv sync --frozen --extra dev` in each supported Python environment; native GTK/introspection build
prerequisites are installed before syncing. Use `pytest -m 'not gui'` to select backend tests
without starting a display. Tests in GUI directories are marked `gui`. Widget tests elsewhere must
use `@pytest.mark.gui`. Other pytest selections can collect modules that initialize GTK on import,
so pytest prepares one private display before collection and terminates it at session teardown.
Application QA profiles (`full`, `tests`, and `ci`) use isolated Xvfb by default:

```bash
just qa --compact
```

The test step runs inside Bubblewrap with a private `/tmp` and network namespace. QA still writes
its logs, summary, and JUnit report to the usual paths. Forward pytest selectors after `--`, for
example `just qa --compact --profile tests -- tests/gui`. The existing `--xvfb` flag remains
supported and can also enable the launcher for the separate Docker environment profile; Docker image
tests retain their existing runner. Use `--broadway` for the explicit compatibility fallback
described above. Use `.venv/bin/python -m scripts.pytest_xvfb` when invoking the isolated launcher
directly.

Commands have a configurable per-command deadline (`--timeout`, default 900 seconds). Complete logs
are retained in `.pytest_cache/qa/`, including on failure; `--verbose` prints the interpreter,
commands, and configured Pyright exclusions. Existing exclusions are diagnostic limitations, not
proof those files are typed.

### Run the Test Suite

```bash
just test
```

*Note: Tests run safely in headless mode. Automated fixtures ensure windows are never presented to
the host compositor, preventing desktop hangs.*

### Run Developer Script Tests

Default pytest and QA runs exclude QA/CI tooling tests. When changing maintenance tools or their
validation contracts, opt in explicitly:

```bash
just test-scripts
```

Install Just to exercise the recipe regressions and the headless display prerequisites above for
tests that use a real display. The ordinary application CI matrix runs application tests only.
Releases also require the separate Docker lane. The tooling workflow runs `just test-scripts` when
the `Justfile`, tooling, CI definitions, or relevant validation contracts change, or on manual
dispatch.

### Docker Environment QA

All synthetic scenario/environment coverage stays in `tests/docker/`. Default `pytest` discovery
excludes that directory; explicit `pytest tests/docker/` selects it, including the required-image
tests, so prefer the profiles below.

```bash
# Daemon-free environment/simulation tests, Docker Ruff/Pyright/ShellCheck
just qa-docker

# Explicit setup with unique tags; existing tags are rejected, never overwritten
export DMM_DOCKER_IMAGE="dmm-qa:local-$(date +%s)-$$"
export DMM_DOCKER_UID_IMAGE="${DMM_DOCKER_IMAGE}-uid2001"
just qa-docker-build --image "$DMM_DOCKER_IMAGE" \
  --uid-image "$DMM_DOCKER_UID_IMAGE" --log-dir .pytest_cache/qa/local-docker-build

# Required real-image tests; missing daemon/images fail, never skip or build
just qa-docker-images
```

These map to `scripts/qa.py --profile docker` and `--profile docker-images`. Pass selectors after
`--` to narrow a run within its Docker lane. Image QA runs the full lifecycle runner through pytest
once, alongside mounted source provenance, differing-UID and failure/cleanup tests. Do not also run
`just dev-integration` as part of the same gate; it is a standalone lifecycle command. Pass
`--verbose` to show the Docker commands and setup details. Stress and benchmarks remain separate,
explicitly opt-in commands. The differing-UID image is built during setup, never as a pytest side
effect. Setup bounds base/UID builds to 1200/600 seconds and records image inspection and build
timings; direct image-test Docker calls and runner operations also have deadlines. QA retains
command logs, JSON durations and JUnit timings. Image-test lifecycle logs are retained under the
run's `image-tests/` directory. Setup leaves its unique tags available for inspection; remove only
your own tags when finished. Select a fresh log directory for each run you want to retain.

Application Ruff excludes `docker/`, `tests/docker/`, Docker command scripts, and `scripts/tests/`;
the Docker profile owns the first three and the tooling workflow lints/tests `scripts/tests/`.
Application CI owns installer ShellCheck and distribution metadata; Docker QA owns Docker
ShellCheck. Application types still cover all `src/`, including the shared development harness;
Docker QA also checks the harness together with its orchestrators and Docker command scripts.
Architectural/catalog checks remain application-wide.

In the Docker CI matrix, the core lane runs the shared lint/type/shell checks once. The benchmark/UI
lane uses `scripts/qa.py --profile docker-tests --xvfb` to run only its daemon-free tests, with the
same test isolation, lane restrictions, and result verification. Both lanes must pass. Local
`just qa-docker` continues to run the shared checks and environment tests. The tooling workflow
cancels superseded runs only for the same pull request; push and manual runs remain independent.

Application-only `main`/`master` pushes run three image smoke checks: baked-support imports, offline
mounted-source CLI provenance, and baked GUI startup/shutdown. Application-only PRs use application
CI. Docker, dependency, and harness changes run the complete daemon-free environment and real-image
suites on both PRs and default-branch pushes. Weekly scheduled runs (Mondays at 03:23 UTC), manual
dispatch, and releases also run both complete suites. Missing comparison history fails closed to
full Docker QA. Both CI workflows are reusable: release publishing depends on application CI and the
complete Docker lane succeeding for `github.sha` of the tag event. Both checkouts and image builds
use that revision; an earlier green branch run cannot satisfy a release gate. QA-tooling regressions
remain a separately triggered maintenance workflow.

Image provenance has two distinct scopes: the offline CLI startup probes execute the image's baked
`/opt/venv` application without a source mount. The smoke/GUI scenario lifecycle uses a read-only
checkout mount and validates mounted-source startup, with a separate sentinel-change test proving
import provenance. A mounted-source lifecycle pass does not establish baked-image GUI behavior. CI
builds the image and mounts source from the same exact checked-out revision.

#### Diagnosing Docker QA environment failures

**Docker socket denied in a sandbox.** Run `docker version` in the same context as the failing check
and again from a regular host terminal. If the server responds on the host but a sandboxed agent
(for example, in Codex) gets `permission denied` or `operation not permitted` when connecting to
`/var/run/docker.sock`, rerun from the host terminal or use an approved unsandboxed run. Sandboxes
can also block the private Broadway display socket and D-Bus sockets. Those restrictions can affect
GUI tests even in the daemon-free lane.

**Docker stop falls back to SIGKILL.** The Broadway shutdown test expects `143 false` for the
container exit code and OOM flag. If it observes `137 false`, inspect the Docker daemon log, for
example with `journalctl -u docker --since '10 minutes ago'` on a systemd host. A matching
`runc: unable to signal init: permission denied` error indicates that the runtime could not deliver
SIGTERM. AppArmor profile issues can cause this symptom. Check the kernel audit log and loaded
profiles before attributing it to AppArmor.
[Docker AppArmor diagnostics](https://docs.docker.com/engine/security/apparmor/#debug-apparmor) ·
[Upstream signal denial report](https://github.com/moby/moby/issues/47720)

Keep the full QA log and record the host restriction with the result. Rerun on a host or CI runner
that can deliver Docker stop signals. A pass for the in-container SIGTERM test verifies the
application cleanup path, while the external `docker stop` case remains required for a complete
image gate.

### Code Formatting, Linting & Markdown

We use [Ruff](https://github.com/astral-sh/ruff) for Python linting and formatting, and
[rumdl](https://github.com/rvben/rumdl) for Markdown checks:

```bash
# Check Python lint rules
ruff check .

# Check Python formatting
ruff format --check .

# Check and format-check Markdown files
rumdl check && rumdl fmt --check
```

### Static Type Checking

Use [Pyright](https://github.com/microsoft/pyright) to type-check the configured application source
and QA scripts:

```bash
just types
```

### Internationalization Audit

Verify that no translation keys, formatting placeholders, or hardcoded strings exist:

```bash
just tr
```

### Game Plugin Validation

Verify that all game plugin configurations adhere to expected YAML schemas and deployment
strategies:

```bash
just validate-plugin
```

### Architectural & Safety Rules Check

Verify compliance with codebase architectural invariants:

```bash
just lint-rules
```

`python scripts/lint_rules.py --audit-debt` is an inventory, not a validation pass. Unknown CLI
flags and incomplete source scans fail rather than certify unchecked inputs. The AST rules cover
documented syntactic cases; passing them does not replace review of ownership, trust boundaries, or
failure behavior.

Run `just tr inventory --json` to capture the English baseline, including plural forms, catalog
files and caller locations. Use `--owner app`, `--owner generic`, `--plugin ID` or `--workflow ID`
to select messages owned or used there. Shared messages retain all callers. Tool names are excluded.
An empty usage list flags entries with no detected caller for review.

Translation orphan scans are previews. Destructive pruning requires a complete scan and explicit
repeated `--prune-key KEY` selections, for example:

```bash
just tr find-orphans
just tr find-orphans --prune --prune-key ui.example.obsolete
```

Review the selected keys first; unresolved dynamic references block pruning and a unique sibling
backup preserves the original catalog. Do not retry a mutating command without checking whether its
intended change already occurred.

The test harness normally permits interpreter/plugin finalization. The explicit
`DMM_TEST_FORCE_EXIT=1` escape hatch is reserved for diagnosing toolkit teardown hangs; it prints a
warning and is not used by the completion gate or CI.

### Dependency Management & Lockfile (`uv.lock`)

We maintain a committed `uv.lock` file to guarantee deterministic builds across contributors and CI:

- **Syncing your environment**: After pulling upstream changes or switching branches, run
  `just sync` or `uv sync --extra dev` to retain the development and test tools.
- **Updating dependencies**: Whenever you add, remove, or modify dependency constraints in
  `pyproject.toml`, run `uv lock` to synchronize `uv.lock` and commit the updated lockfile. Pull
  requests are validated in CI via `uv lock --check`.

---

## Architectural & Coding Guidelines

To keep the codebase maintainable, secure, and robust, adhere to these key architectural rules:

1. **Strict UI / Backend Separation**:
   - Never perform blocking I/O, SQLite queries, archive extraction, directory walking, or HTTP
     requests on the main GTK loop.
   - Long-running tasks must execute via `run_in_background(_task, _on_success, _on_error)`.
   - UI widgets must only be updated on the main thread via `GLib.idle_add` or background task
     callbacks.
2. **Mandatory Internationalization (i18n)**:
   - **Zero hardcoded user-facing strings in Python source code.**
   - Define application labels, dialog titles, button text, toasts, and tooltips in
     `src/dunamodmanager/translations/en-US.json`. Define bundled plugin, shared workflow, and
     generic prose in the sibling `translations/en-US.json` beside the declaring YAML file using
     `i18n:local.<key>` or `i18n:shared.<key>`.
   - Access strings using `translate("key.path", **kwargs)` or
     `translate_markup("key.path", **kwargs)`.
3. **Pango Markup Safety**:
   - In GTK 4 / Libadwaita (`Adw.ActionRow`, `Gtk.Label.set_markup`), all dynamic strings (mod
     names, author handles, file paths) must be escaped using `safe_markup_escape()` before
     rendering.
   - Use `<tt>` instead of HTML `<code>` for monospace elements within markup strings.
4. **Filesystem Safety & Rollbacks**:
   - Any staging failure must automatically rollback and clean up linked files.
   - Archive extraction and symlink resolution must strictly guard against path traversal (Zip Slip)
     by verifying `resolve().is_relative_to(...)`.
5. **No Production Shims for Tests**:
   - Never add dummy attributes, mock properties, or alias shims to production classes just to
     satisfy unit tests. Tests must inspect public observable state.

---

## Protected Files Notice

The **Protected files guard** in Continuous Integration fails when a pull request targeting `main`
or `master` adds or modifies a guarded path. It covers two categories:

**Protected repository paths** (tracked files requiring maintainer coordination before changing):

- `LICENSE`
- `src/dunamodmanager/gui/dependency_graph/graph_assets/` (bundled third-party JavaScript libraries)
- `.github/workflows/` (CI pipelines and security checks)

**Blocked local agent & tooling paths** (ignored files that must not be committed to the public
repository):

- `.agents/`, `.agent/`, `.claude/`, `.codex/`, `.gemini/`, `.cursor/`, `.windsurf/`, `.cline/`,
  `.roo/`, and `.kiro/`
- Root files `GEMINI.md`, `CLAUDE.md`, `CLAUDE.local.md`, `CODEX.md`, `.cursorrules`,
  `.windsurfrules`, `.clinerules`, `.mcp.json`, `mcp_config.json`, `implementation_plan.md`, and
  `walkthrough.md`

If a change requires a protected repository path, discuss the path and reason with a maintainer
before opening a pull request. Keep those changes out of the ordinary PR and let maintainers
coordinate how to review and apply them; the current guard has no PR approval exception. Keep
blocked local agent and tooling files untracked on your machine. See the
[protected-path checker](scripts/check_protected_paths.py).

The [code owners file](.github/CODEOWNERS) also routes changes to release inputs, dependency
metadata, and third-party license notices to the maintainer for review. When changing a bundled
dependency, review its attribution alongside the bundled files.

---

## Git Workflow & Conventional Commits

1. **Create a Topic Branch**:

   ```bash
   git checkout -b feature/my-new-feature
   # or
   git checkout -b fix/issue-123
   ```

2. **Follow Conventional Commits**: Structure your commit messages cleanly using
   `<type>(<scope>): <summary>`:
   - `feat(graph): add isolated view mode in dependency graph`
   - `fix(feed): correct cover thumbnail resolution in activity feed`
   - `docs(install): update installation instructions for SteamOS`
   - `feat(plugin): add initial game support for Baldur's Gate 3`
   - `fix(i18n): clarify the English deployment error message`
   - `test(staging): add unit tests for staging recipe resolver`

3. **Submit Your Pull Request**:
   - Push your branch to your fork.
   - Open a pull request against `main`.
   - Fill out the [Pull Request Template](.github/pull_request_template.md).

## Release Stages

Set the release stage in the `Development Status` classifier in `pyproject.toml`. The roadmap
targets alpha from 0.1.0, beta from 0.5.0, and stable from 1.0.0. Release CI uses the classifier to
determine the stage and verifies that the latest AppStream entry uses `development` for alpha or
beta and `stable` for stable. Package versions use `X.Y.Z` and tags use `vX.Y.Z` in every stage.

GitHub publishes alpha and beta as prereleases and marks stable releases as Latest. The CLI reports
the installed stage in `dmm --version`. The CLI and GUI updaters on alpha and beta can install newer
published releases, including prereleases. Stable installations receive stable releases only.
