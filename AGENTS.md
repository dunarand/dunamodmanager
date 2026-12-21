# dunamodmanager — External Agent & Contributor Guidelines

`dunamodmanager` is a modern, native Linux mod manager with a CLI and GTK 4 / Libadwaita GUI powered
by the Nexus Mods Web API.

This document outlines core architectural invariants and coding practices for developers and AI
coding assistants contributing to the repository.

---

## 1. AI Contribution Policy

- **Human Verification Required**: All AI-assisted code contributions must be thoroughly reviewed,
  understood, and tested by the human author prior to opening a pull request.
- **No Automated / Unsolicited PRs**: Automated bot pull requests or uninspected AI dumps will not
  be accepted and will be closed immediately.

---

## 2. Mandatory Architectural Invariants

### A. Strict UI / Backend Thread Separation

- **Zero Blocking I/O on Main Loop**: GTK 4 widgets must NEVER perform disk I/O, SQLite queries,
  HTTP requests, or archive operations on the main thread.
- **Async Execution**: Long-running or blocking tasks must be dispatched via
  `run_in_background(_task, _on_success, _on_error)`.
- **Thread Mutation**: Background threads must NEVER mutate GObject properties or call GTK widget
  methods directly. Dispatch UI mutations strictly on the main loop via `GLib.idle_add` or
  background task callbacks.

### B. Mandatory Internationalization (i18n)

- **Zero Hardcoded User-Facing Strings**: All widget labels, button text, dialog titles,
  notifications, and tooltips must be defined in `src/dunamodmanager/translations/en-US.json`.

- **Canonical Imports**: Use
  `from dunamodmanager.core.i18n import translate, translate_plural, translate_markup`.

- **Catalog Validation**: Ensure translation catalogs pass validation with:

  ```bash
  python scripts/i18n.py audit --strict
  ```

### C. Pango Markup Escaping & Formatting

- **Escape Dynamic Variables**: In GTK 4 / Libadwaita (`Adw.ActionRow.set_title`,
  `Gtk.Label.set_markup`), all dynamic user, mod, author, and path strings MUST be escaped using
  `safe_markup_escape()` before interpolation to prevent `GMarkupError` crashes.
- **Monospace Tags**: Pango XML supports `<tt>` for monospace formatting and rejects HTML `<code>`
  tags. Always use `<tt>` or `translate_markup()`.

### D. Filesystem Safety & Atomic Persistence

- **Zip Slip Traversal Prevention**: Archive extraction and symlink resolution must strictly verify
  `resolve().is_relative_to(target_dir)` before extracting or linking files.
- **Automatic Rollback**: Any staging deployment failure must automatically roll back and clean up
  staged links to prevent corrupted game directories.
- **Atomic File Writing**: Configuration and state JSON/YAML files must be written atomically
  (`tempfile.NamedTemporaryFile`, `f.flush()`, `os.fsync()`, and atomic `os.replace`).

### E. Zero Production Shims for Tests

- Never add dummy attributes, properties, or test mock shims to `src/` to appease unit tests.
  Production code must remain 100% agnostic of test implementations. Tests must inspect public
  observable state.

### F. Behavioral & State-Driven Testing

- **Observable Outcomes over Cosmetic Introspection**: Tests must assert on observable state
  transitions, emitted signals, and public domain outcomes. Never assert on CSS padding, margins,
  spacing, widget hierarchy depth, or static label equality without behavioral verification.
- **Negative & Failure-Mode Coverage**: Every new feature must test error boundaries (`ENOSPC`,
  `EACCES`, network drops, corrupted inputs), not just the happy path.
- **Zero Arbitrary Sleeps**: Arbitrary `time.sleep()` is strictly banned in tests. Use deterministic
  condition polling or synchronous mock dispatchers.

### G. Generic & Game-Agnostic Test Data

- Unit, staging, core, and GUI tests must **never** hardcode concrete game names
  (`"Cyberpunk 2077"`), domains (`"cyberpunk2077"`), or mod titles (`"TweakXL"`).
- Tests must assert against fixture-derived properties (`mod.game_domain == test_plugin.domain`) or
  generic synthetic identifiers (`"test_game"`). Real game names are permitted strictly in plugin
  YAML schema tests (`tests/test_plugins.py`).

---

## 3. Pre-Commit Quality Checks

Run the unified QA check gate using `just`:

```bash
# Unified QA validation gate
just qa

# Token-efficient compact mode (recommended for AI agents & CI)
just qa --compact
```

> **Note for AI Coding Assistants**: Always pass `--compact` to `just qa`. The default is read-only
> and includes plugin/catalog validation and application tests. Tests of the QA/CI tooling are
> opt-in (`just test-scripts`); run them when changing that tooling, not during regular application
> checks. `--profile static` (or `--skip-tests`) is an intermediate check, not a full completion
> gate. Pass pytest selectors after `--`; the summary identifies narrowed scope. Full logs are
> retained under `.pytest_cache/qa/`, with a per-command deadline configurable via `--timeout`.

CI runs the same checks through `--profile ci`, adding ShellCheck, AppStream, and desktop-entry
validation. These extra checks require their system tools. For fixes, run `just fmt <owned paths>`
explicitly; verification never auto-fixes.

You can also run individual checks manually if needed:

```bash
# 1. Linting & Formatting
ruff check src/ tests/ scripts/
ruff format --check src/ tests/ scripts/

# 2. Static Type Checking
pyright src/

# 3. Architectural Safety Linter
python scripts/lint_rules.py

# 4. Translation Catalog Audit
python scripts/i18n.py audit --strict

# 5. Headless Test Suite
pytest -ra -q
```

Default pytest collection includes only `tests/`; `scripts/tests/` is explicitly opt-in. Plugin
definitions can also be checked independently with `python scripts/validate_plugin.py --all`.
