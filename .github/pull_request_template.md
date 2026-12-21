## Description
<!-- Summarize the changes and motivation. If logs are relevant, use excerpts from ~/.local/share/dunamodmanager/logs/dmm_*.log or review an export from `dmm log export --out dmm-diagnostics.json` before sharing. -->

## Related Issues
<!-- Link related issues (e.g., Closes #123, Fixes #456), or write None for a standalone change. -->
- Fixes #

## Type of Change
<!-- Select all that apply. -->
- [ ] Bug fix (non-breaking change fixing an issue)
- [ ] Security fix (vulnerability remediation, path sanitization, permission hardening)
- [ ] New feature (non-breaking change adding functionality)
- [ ] Game plugin support (new or updated game.yaml, troubleshoot.yaml, or tools.yaml)
- [ ] English copy or localization infrastructure
- [ ] Performance optimization
- [ ] Code refactoring
- [ ] Documentation update
- [ ] Tests or CI improvements

---

## Protected Files Notice

The **Protected files guard** in Continuous Integration fails when a PR targeting `main` or `master`
changes a path listed in `scripts/check_protected_paths.py`, including `.github/workflows/`. If your
proposal needs a protected change, discuss the path and reason with a maintainer before opening a
PR. Keep the protected change out of the ordinary PR and let maintainers coordinate its review and
application. The current guard has no PR approval exception.

---

## Contributor Verification Checklist

### Universal (All Pull Requests)

- [ ] Changes adhere to the project's code conventions and quality standards.
- [ ] This PR leaves all paths listed in `scripts/check_protected_paths.py` untouched.
- [ ] If AI coding assistance was used, all generated code has been manually inspected, tested, and
  is fully understood by the author (no automated bot submissions).

### For Python Code Changes (Bug Fixes, Features, Refactoring)

<details>
<summary>Click to view code checklist</summary>

- [ ] Automated tests added or updated for new or modified behavior.
- [ ] The read-only completion gate passes (`just qa --compact`); tooling changes also pass the
  opt-in maintenance suite (`just test-scripts`).
- [ ] Any narrowed/intermediate checks are identified; formatting fixes were limited to intended
  paths.
- [ ] Application type checks pass (`pyright` / `just types`).
- [ ] Architectural and safety rules pass (`python scripts/lint_rules.py`).
- [ ] **Thread Safety & UI Responsiveness**: Zero blocking I/O, SQLite queries, or network requests
  on the main thread (dispatched via `run_in_background` or `GLib.idle_add`).
- [ ] **Pango Markup Safety**: User/path strings rendered in Pango XML are escaped with
  `safe_markup_escape()` and use `<tt>` instead of `<code>`.
- [ ] **Zero Hardcoded UI Strings**: All user-facing strings are defined in
  `src/dunamodmanager/translations/en-US.json` and rendered via `translate()` or
  `translate_markup()`.

</details>

### For Game Plugin Changes (`game.yaml`, `troubleshoot.yaml`, `tools.yaml`)

<details>
<summary>Click to view game plugin checklist</summary>

- [ ] YAML files adhere to the plugin schema specification in `docs/wiki/Game-Config-Schema.md`.
- [ ] Validated with
      `python scripts/validate_plugin.py src/dunamodmanager/configs/plugins/<domain_name>/`.
- [ ] Directory paths and staging roots are validated on Linux / Steam Proton.
- [ ] `game_id` identifies the game by name and `domain_name` matches the Nexus Mods domain and
  plugin directory name.
- [ ] Tested mod installation and uninstallation locally with at least one sample mod.

</details>

### For English Copy and Localization Changes

Community translation submissions are paused during alpha while we finalize the internationalization
architecture ahead of beta. English copy and localization infrastructure changes are welcome. See
the
[contribution guide](https://github.com/dunarand/dunamodmanager/blob/main/CONTRIBUTING.md#localization--translations).

<details>
<summary>Click to view localization checklist</summary>

- [ ] Target catalog JSON in `src/dunamodmanager/translations/` is valid JSON and preserves all
      placeholder variables (e.g., `{count}`, `{name}`).
- [ ] Plural forms correctly provide CLDR variants (`one`, `other`, etc.).
- [ ] Checked with `python scripts/i18n.py audit --strict` (catalog, reference, formatting, and
      markup checks).

</details>

### For Security Fixes

<details>
<summary>Click to view security checklist</summary>

- [ ] No regression or risk of directory traversal (Zip Slip, unvalidated symlink dereferencing).
- [ ] Sensitive user data (e.g. API keys) remains protected in system keyring / safe storage and is
      never written to log files.

</details>
