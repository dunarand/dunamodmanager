# Troubleshooter Configuration Guide (`troubleshoot.yaml`)

`dunamodmanager` features a pluggable, interactive **Troubleshooting Assistant**. Workflows are
modeled as a declarative directed state machine in YAML (`troubleshoot.yaml`), optionally augmented
by Python diagnostic hooks (`troubleshoot_hooks.py`).

This allows community members and mod authors to build diagnostic workflows that detect common crash
signatures, verify staging integrity, check missing prerequisites, and perform dependency-aware mod
bisection without writing complex GUI code.

---

## 1. System Base + User Overlay Architecture

Troubleshooting trees adhere to the same overlay model as game plugins:

```text
┌─────────────────────────────────────────────────────────────┐
│ Bundled Defaults                                            │
│ src/dunamodmanager/configs/plugins/<game>/troubleshoot.yaml │
└──────────────────────────────┬──────────────────────────────┘
                               │
                               ▼ Deep Recursive Merge
┌──────────────────────────────┴──────────────────────────────┐
│ User Overrides                                              │
│ ~/.config/dunamodmanager/plugins/<game>/troubleshoot.yaml   │
└──────────────────────────────┬──────────────────────────────┘
                               │
                               ▼
┌──────────────────────────────┴──────────────────────────────┐
│ Resolved Active State Machine                               │
│ (Loaded by TroubleshootingEngine)                           │
└─────────────────────────────────────────────────────────────┘
```

If a game does not define a custom `troubleshoot.yaml`, `dunamodmanager` automatically uses
`src/dunamodmanager/configs/plugins/generic/troubleshoot.yaml` for baseline bisection and deployment
verification.

Bundled plugins can opt into a shared workflow by placing a single field in the game's
`troubleshoot.yaml`:

```yaml
workflow: unreal_ue4ss
```

DMM loads the complete graph from `configs/plugins/_workflows/<workflow>/troubleshoot.yaml`, uses
the game plugin's domain, and then applies the user's per-game override. The shared file uses the
regular graph schema and can omit `game_id`. Choose a workflow that matches the game's deployment
and loader. For example, the BepInEx Mono workflow assumes a Windows build running under Proton with
the `winhttp` loader.

For bundled workflows, use `"i18n:local.<key>"` for messages owned by that game or workflow and
`"i18n:shared.<key>"` for shared generic messages in display fields such as step titles,
descriptions, and option or action labels. Define owner-specific English text in a
`translations/en-US.json` catalog beside the declaring `troubleshoot.yaml` (or in
`src/dunamodmanager/configs/plugins/generic/translations/en-US.json` for shared entries). Sibling
locale catalogs provide translated entries, with English as the fallback. Community translation
submissions are paused during alpha while we finalize the internationalization architecture ahead of
beta. See the [contribution guide](Contributing.md) for the policy. Existing plugins and user
overrides can also supply literal display text.

---

## 2. Complete Schema Reference

```yaml
# =====================================================================
# State Machine Metadata
# =====================================================================
schema_version: 1                   # Troubleshooter schema version (currently 1)
game_id: "cyberpunk2077"            # Domain slug or identifier of target game

# =====================================================================
# Preflight Checks (1-Click Diagnostics)
# =====================================================================
# Displayed in the troubleshooting header/sidebar for immediate testing
preflight_checks:
  - id: "staging_integrity"
    tool: "verify_deployments"
    label: "Verify Staged File Deployment Integrity"
    description: "Scan deployed game directory for broken links, missing assets, or desynchronized files."

  - id: "dependency_check"
    tool: "check_dependencies"
    label: "Check for Missing Mod Prerequisites"
    description: "Verify all required framework libraries, core dependencies, and prerequisite mods are installed."

  - id: "gamelogs_parser"
    tool: "gamelogs_parser"
    label: "Parse Latest Game Logs"
    description: "Scan recent game and engine logs for crash signatures, stack traces, and error messages."

# The step ID where the workflow begins
entry_point: "select_symptom"

# =====================================================================
# State Machine Decision Nodes
# =====================================================================
steps:
  # -------------------------------------------------------------------
  # 1. QUESTION Node: Solicits user input / symptom choice
  # -------------------------------------------------------------------
  select_symptom:
    type: "question"
    title: "What issue are you encountering?"
    description: "Select the symptom that best describes your problem."
    options:
      - id: "crash_startup"
        label: "Game crashes immediately on launch / before main menu"
        icon: "dialog-error-symbolic"
        next: "analyze_startup_logs"
      - id: "redscript_error"
        label: "Redscript / Script compilation error popup"
        icon: "code-symbolic"
        next: "run_redscript_hook"
      - id: "crash_gameplay"
        label: "Game crashes randomly during gameplay"
        icon: "system-run-symbolic"
        next: "start_bisection"

  # -------------------------------------------------------------------
  # 2. ACTION Node: Executes internal diagnostic tool
  # -------------------------------------------------------------------
  analyze_startup_logs:
    type: "action"
    tool: "parse_game_logs"
    params:
      force_refresh: true
    next: "evaluate_startup_logs"

  # -------------------------------------------------------------------
  # 3. BRANCH Node: Conditional routing based on tool results
  # -------------------------------------------------------------------
  evaluate_startup_logs:
    type: "branch"
    conditions:
      - check: "has_crash_signature"
        signature: "redscript_compilation_failure"
        next: "run_redscript_hook"
      - check: "has_faulting_mod"
        next: "show_faulting_mod_resolution"
    default_next: "start_bisection"

  # -------------------------------------------------------------------
  # 4. CUSTOM_PYTHON Node: Delegates to troubleshoot_hooks.py
  # -------------------------------------------------------------------
  run_redscript_hook:
    type: "custom_python"
    module: "troubleshoot_hooks"
    function: "triage_redscript_errors"
    fallback_next: "start_bisection"

  # -------------------------------------------------------------------
  # 5. BISECTOR Node: Automated dependency-aware binary search
  # -------------------------------------------------------------------
  start_bisection:
    type: "bisector"
    capture_snapshot: true          # Captures baseline mod loadout snapshot prior to bisection
    mode: "culprit"                 # "culprit" (single mod isolation)
    initial_conflict_check: true    # Test complement group on Round 1 to detect multi-mod conflicts
    exclude_tiers:                  # Mod tiers pinned active throughout bisection
      - "core_engine"
    preserve_dependencies: true     # Automatically include transitive dependencies (A+ = A ∪ deps(A))
    on_complete: "show_bisection_resolution"

  # -------------------------------------------------------------------
  # 6. RESOLUTION Node: Displays diagnosis and executable fix actions
  # -------------------------------------------------------------------
  show_faulting_mod_resolution:
    type: "resolution"
    title: "Faulting Mod Detected"
    severity: "ERROR"               # INFO, WARNING, ERROR, CRITICAL
    description: "Log inspection identified a crashing module associated with an installed mod."
    actions:
      - type: "disable_mod"
        target: "$context.faulting_mod_uid"
        label: "Disable Culprit Mod"
      - type: "reinstall_mod"
        target: "$context.faulting_mod_uid"
        label: "Clean Reinstall Mod"

  show_bisection_resolution:
    type: "resolution"
    title: "Follow up on your bisection results"
    severity: "INFO"
    description: "Use the bisection results to decide which mods to check for updates."
    actions:
      - type: "navigate_view"
        target: "list"
        label: "Open Mod Library"
```

---

## 3. Node Types in Detail

### A. `question`

Presents a user prompt with multiple selectable cards.

- **`title`** (`string`): The headline question.
- **`description`** (`string`): Optional subtitle or context.
- **`options`** (`list[object]`): Choices displayed to the user:
  - `id`: Unique option identifier.
  - `label`: Text description for the option.
  - `icon`: Freedesktop symbolic icon name (e.g. `dialog-error-symbolic`, `code-symbolic`,
    `system-run-symbolic`).
  - `next`: Step ID to advance to when chosen.

### B. `action`

Invokes a backend diagnostic tool headlessly without requiring user intervention.

- **`tool`** (`string`): Tool identifier:
  - `"parse_game_logs"`: Uses the shared Game Logs analyzer for the latest session. Set
    `params.force_refresh: true` to pick up a new launch after a preflight scan.
  - `"verify_deployments"`: Validates staged links vs. filesystem state.
  - `"check_dependencies"`: Evaluates missing required framework mods.
  - `"capture_snapshot"`: Explicitly captures baseline mod loadout snapshot.
- **`params`** (`dict`): Parameters passed to the tool (e.g. `time_window`, `severity`).
- **`next`** (`string`): Step ID to transition to after completion.

### C. `branch`

Evaluates condition predicates against the output of the preceding action or context state.

- **`conditions`** (`list[object]`): Predicate checks evaluated sequentially:
  - `check`: `"has_crash_signature"`, `"has_faulting_mod"`, or custom predicate.
  - `signature`: Optional signature token to match.
  - `next`: Step ID to jump to if predicate is satisfied.
- **`default_next`** (`string`): Fallback step ID if no conditions match.

### D. `bisector`

Launches the automated mod bisector engine.

- **`mode`**: `"culprit"` for a single broken mod or `"conflict"` for interacting mods.
- **`capture_snapshot`** (`boolean`): Requests a baseline snapshot. In the assistant, the preview
  leaves the loadout alone and bisection captures the baseline in the background before any test
  deployment.
- **`initial_conflict_check`** (`boolean`): If `true` and the first group boots, tests the
  complement. If both groups boot separately, tests their combined loadout before reporting a
  multi-mod conflict.
- **`exclude_tiers`** (`list[string]`): Mod tiers kept enabled in all bisection rounds (e.g.
  `["core_engine"]` so CET or SKSE stay active).
- **`preserve_dependencies`** (`boolean`): When testing candidate mod *A*, automatically pulls in
  its required dependencies (*A*⁺ = *A* ∪ dependencies(*A*)), preventing false-positive missing
  prerequisite crashes.
- **`depends_on`** (`list[string]`): Mod dependencies to restrict candidate scope to (e.g. `["107"]`
  or `["redscript"]`). Only candidate mods requiring at least one of these dependencies (direct or
  transitive) are included in the bisection test pool.
- **`path_patterns`** (`list[string]`): Staged file path glob patterns (e.g.
  `["r6/scripts/*", "*.reds"]`). Only candidate mods deploying at least one file matching any
  pattern are included in the bisection pool.
- **`filter_rules`** (`object`): Declarative filtering container object containing `depends_on`
  and/or `path_patterns`.
- **`on_complete`** (`string`): Step ID offered after bisection finishes and the original loadout is
  restored. The assistant first displays the bisection findings and actions. Choose
  **Proceed to Next Step** to open the configured destination. A failed restoration keeps recovery
  available and delays this transition.

In culprit mode, final verification compares a crashing loadout containing the candidate with a
clean loadout that differs only by removal of that candidate. The comparison includes the required
dependencies and pinned mods from the crashing loadout. If those mods cannot run without the
candidate, bisection reports the failing group with the individual cause unresolved.

### E. `custom_python`

Delegates diagnostic execution to a custom Python function in `troubleshoot_hooks.py`.

- **`module`** (`string`): Python module name without the `.py` extension (defaults to
  `"troubleshoot_hooks"`).
- **`function`** (`string`): Name of the function to invoke.
- **`fallback_next`** (`string`): Fallback step ID if the hook raises an exception or fails to
  import.

### F. `resolution`

Displays final diagnosis and one-click remediation buttons.

- **`title`** (`string`): Resolution header.
- **`severity`** (`string`): `"INFO"`, `"WARNING"`, `"ERROR"`, or `"CRITICAL"`.
- **`description`** (`string`): Markdown explanation of the cause and recommended action.
- **`actions`** (`list[object]`): Executable fix buttons:
  - `type`:
    - `"disable_mod"`: Disables the mod indicated by `target`.
    - `"reinstall_mod"`: Cleans staging and re-extracts the mod.
    - `"restore_snapshot"`: Restores the session snapshot taken before troubleshooting started.
    - `"capture_snapshot"`: Explicitly captures baseline mod loadout snapshot.
    - `"open_url"`: Opens documentation or web link in the browser.
    - `"navigate_view"`: Requests navigation to a registered application view (`"list"`,
      `"game_logs"`, `"downloads"`, `"logs"`, `"troubleshoot"`, `"modding_tools"`, `"deploy_order"`,
      `"deployment_health"`, `"dependency_analyzer"`, or `"analytics"`).
    - `"parse_logs"`: Opens the game log parser.
    - `"launch_tool"`: Launches a saved tool by its registration ID or a preset ID with one matching
      registration. If no registration matches, opens the supplied fallback `url`. If several
      registrations match, the user chooses the intended tool in Modding Tools.
  - `target`: Target ID or context variable (e.g. `"$context.faulting_mod_uid"`, or tool identifier
    like `"redscript_compiler"`).
  - `label`: Button label displayed in the UI.
  - `url`: Optional fallback URL (e.g. Nexus link) opened if tool is not registered.

### G. `snapshot`

Captures an initial mod loadout snapshot as an explicit step transition without executing other
tools.

- **`next`** (`string`): Step ID to transition to after capturing the snapshot.

### Deferred Session Snapshot Lifecycle & Modlist Safety Invariant

To eliminate unnecessary disk reading, hashing, and staging calculations on initial view mount,
session snapshots are **deferred** until actively required. Passive diagnostics (preflight checks,
symptom questions, game log parsing, and environment inspection) do not alter the user's mod
configuration, and opening the troubleshooting assistant should never perform costly eager
snapshotting or show a misleading "Revert & Exit" action.

However, troubleshooting decision paths, community hooks, or resolution steps may ultimately alter
the user's modlist, enabled statuses, or staging deployments (e.g. isolating crash culprits via
bisection, disabling broken mods, or running reinstallations). To ensure the user's library can
always be cleanly restored:

> **Mandatory Modlist Safety Invariant**: A baseline mod loadout snapshot is **strictly mandatory**
> before any action, hook, or bisection round that alters the user's active modlist or mod status.

#### Triggering Snapshot Capture

A snapshot is captured when:

1. **Explicit Step Node**: A step configured with `type: "snapshot"`.
2. **Step-Level Flag**: A step configured with `capture_snapshot: true`. The assistant defers a
   bisector node's snapshot until the user starts bisection.
3. **Automated Tool**: An action step invoking `tool: "capture_snapshot"`.
4. **Resolution Action**: A remediation action configured with `type: "capture_snapshot"`.
5. **Python Hook**: Calling `ctx.ensure_snapshot()` within a `troubleshoot_hooks.py` function before
   mutating mod states.
6. **Automatic Engine Guardrail**: If a troubleshooting configuration reaches a modlist-altering
   resolution action (`disable_mod`, `reinstall_mod`, `update_mod`) or starts bisection without an
   existing snapshot, the engine and GUI runtime automatically and mandatorily capture the baseline
   snapshot first.

#### Dynamic Toolbar Button State

- **Before Snapshot**: The header action button displays **"Exit"**
  (`ui.troubleshooting.header.exit_btn`). Clicking it immediately leaves the assistant without
  performing any restoration or modifying mod states.
- **After Snapshot**: As soon as a snapshot is created, the button changes to **Revert & Exit**
  (`ui.troubleshooting.header.revert_btn`). Clicking it restores the captured mod loadout and cleans
  up troubleshooting state.

---

## 4. Community Python Hooks (`troubleshoot_hooks.py`)

For advanced game diagnostics (e.g. analyzing script compilation logs, scanning Wine prefix registry
keys, or inspecting DirectX/Vulkan shader caches), developers can supply a Python hook file adjacent
to `troubleshoot.yaml`:

`src/dunamodmanager/configs/plugins/<domain>/troubleshoot_hooks.py`

### The `TroubleshootingContext` API

Every hook function receives a `TroubleshootingContext` object:

```python
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.models import ResolutionAction, StepResult


def triage_redscript_errors(ctx: TroubleshootingContext) -> StepResult:
    """Scan r6/logs/redscript.log for script compilation errors."""
    log_content = ctx.read_game_log("r6/logs/redscript.log")
    if not log_content or "Compilation failed" not in log_content:
        return StepResult.next_step("start_bisection")

    return StepResult.resolution(
        title=ctx.translate("local.redscript_failed.title"),
        severity="error",
        description=ctx.translate("local.redscript_failed.description"),
        actions=[ResolutionAction.parse_logs(label=ctx.translate("local.redscript_failed.open_logs"))],
    )
```

#### Context Attributes & Helper Services

- **`ctx.game_id`**: Active game identifier.
- **`ctx.game_path`**: Absolute `Path` to the game deployment root, when configured.
- **`ctx.prefix_path`**: Absolute `Path` to Proton/Wine prefix (or `None`).
- **`ctx.read_game_log(relative_path)`**: Returns log text or `None` if the file cannot be read.
- **`ctx.logs`**: `LogDiagnosticService` for log queries and crash signatures.
- **`ctx.mods`**: `ModQueryService` for listing installed mods and looking up a mod by UID.
- **`ctx.dependencies`**: Optional `DependencyService` for dependency graph traversal.
- **`ctx.system`**: `LinuxEnvironmentService` for Proton and runner environment checks.
- **`ctx.get_state(key, default)` / `ctx.set_state(key, value)`**: Session state storage across
  steps.
- **`ctx.translate(key, **kwargs)`**: Resolves a localized message key (`"local.<key>"` or
  `"shared.<key>"`) from the executing hook's packaged translation catalog, falling back to English.

---

## 5. Contributing a Troubleshooting Tree

### Step 1: Place Files in the Game Plugin Folder

Place `troubleshoot.yaml` (and optionally `troubleshoot_hooks.py`) in:
`src/dunamodmanager/configs/plugins/<domain>/`

### Step 2: Validate the State Machine

Ensure that:

1. Every `next` pointer references a valid step ID in `steps`.
2. The `entry_point` exists in `steps`.
3. Bisector nodes specify valid `on_complete` destinations.
4. Python hooks handle missing logs gracefully without raising unhandled exceptions.

### Step 3: Test in the Application

Launch `dunamodmanager`, navigate to **Game Tools → Troubleshooting**, and step through your
decision tree.

### Step 4: Submit a Pull Request

Open a pull request on GitHub!
