# Game launch hooks

`GameLauncherService.launch_game` is a blocking backend preparation API. GUI
callers must use a worker. Its return value means dispatch was accepted; Steam URI
acceptance and Proton wrapper exit do not establish game startup or game exit.
`get_launch_state` exposes the latest immutable lifecycle snapshot;
`wait_for_launch` waits on a worker for lifetime observation and post hooks.

## Preparation policy

Registered pre-launch tools are required by default. A nonzero exit, missing
executable, failed output capture, or timeout prevents game dispatch. Callers may
explicitly pass `optional_tool_ids`; those failures are logged and excluded from
`pre_launch_tools_ran`. Cancellation stops the workflow even for optional tools.
There is no persisted optional-hook setting. `hook_timeout` defaults to 120 seconds
per dispatched hook and must be finite and positive.

Only enabled/Active Tool source packages with matching prepared staging are
eligible. Disabled packages are skipped. Source identity must belong to the game.
The canonical tool runner resolves executable ownership and working directories;
hooks do not search for alternate binaries. Preparation and dispatch share the
existing deployment lock. Lock acquisition and runner preflight are not interruptible;
the deadline covers the dispatched process and output capture.

Hooks consume their own execution's terminal callback, including log failures.
For native tools this describes the dispatched process; for Proton it describes
the Proton wrapper. A detached Windows GUI child is not certified as completed by
a zero wrapper exit. Use hooks for bounded CLI work whose invocation waits for
completion. Cancellation/timeout signals only the owned direct child/wrapper and
never kills descendants, wineserver, or the game. An uncooperative child remains
tracked by the tool runner; the launch task does not wait indefinitely for it.

## Arguments and working directories

Arguments use shell-style tokenization without executing a shell. Expansion occurs
after tokenization, preserving spaces in a replacement as part of one argument:

- `{game_dir}` expands to the absolute host game root.
- `{game_dir_windows}` is available to Proton hooks and maps the game root through
  the selected prefix's actual `dosdevices` drive links. The most specific containing
  drive wins. Missing prefix or drive mapping is an error; no `Z:` mapping is assumed.

For example, `deploy -root={game_dir_windows}` supplies a single Windows game-root
argument. Arguments otherwise pass unchanged to the canonical runner.

Working directories remain host filesystem paths for `Popen`/the Proton wrapper.
An unset directory means the executable's logical parent. `game_dir` selects the
game root; a relative custom directory is relative to the executable's parent.
Do not put a Windows drive path in the host working-directory field. Required
compiler/deployment CLIs can use `working_dir: game_dir` plus an explicit Windows
argument token without game-specific core logic.

Manual manager tool launches (including unsaved Test Launch) support these same
two root tokens. Saved argument strings remain unchanged. The low-level tool
runner receives the prepared arguments.

## Target requirements

A launch target can declare `pre_launch_tools: [prepare_assets]`, an ordered list
of preset IDs from `tools.yaml`. Target resolution precedes preparation. Each
requirement uses one matching saved registration, retaining its settings, or an
existing contained game-local executable declared by the preset. It never
installs, stages, registers, or downloads a tool implicitly. Missing/unknown
presets and ambiguous registrations fail before game dispatch.
A tool registered from a generic scan match can satisfy a requirement after you
enable its pre-launch hook in the tool settings.
If the preset declares arguments but a saved registration has an empty command,
the requirement fails with a configuration error instead of accepting a help-only
invocation. Nonempty custom arguments remain the user's responsibility.

The selected target's Steam app identity is used by preparation, post hooks and
game dispatch alike, without changing the registry's stored plugin.

Target requirements run even if their saved pre-launch checkbox is off. A disabled
source package fails rather than silently skipping required work. Required target
tools cannot be made optional with `optional_tool_ids`; validation overrides do
not bypass them. Matching global pre-launch registrations are excluded from a
second execution. Normal global hooks retain their existing eligibility policy.
Use a separate target with explicit game arguments when preparation requires a
particular game mode; a Steam URI does not apply `command_args` to the game.

## Game lifetime

Game-local executables must resolve inside the game directory or match an active
deployment manifest's staging symlink. Native launch can add owner execute
permission to the selected managed or game-local file. An explicitly registered
standalone executable uses its existing permissions.

Native/direct game binaries use their owned child lifetime. Native loader targets
that differ from configured game executables, Proton targets, and Steam dispatch
use Linux process observations armed before dispatch. Plugins must identify the
actual game in `exe_names`; a preferred loader is not the game when those names
are present. Native binaries match exact executable paths. Windows processes need
an exact game-root executable argument and matching Steam app identity or prefix;
Windows drive paths use actual prefix mappings. Basenames and arbitrary command
line substrings are never sufficient.

Process identity includes PID and kernel start time. A matching pre-existing game
is rejected for observed launches. Previously inaccessible baseline processes are
excluded by incarnation; if one later reveals itself as the game, observation
fails rather than adopting it. Newly inaccessible process data fails observation.
Games that are invisible across process namespaces are unsupported.

The startup observation deadline defaults to 120 seconds after dispatch acceptance.
No game observed by that deadline produces a failed lifecycle, not post hooks.
Polling can miss a game that starts and exits entirely between scans. Once started,
post hooks run exactly once after no matching game remains; duplicate exit reports
are ignored. A native executable that daemonizes itself must be configured as a
loader with distinct actual game executable names. A zero wrapper exit alone never
triggers post hooks. Nonzero game exit still counts as actual exit.

`cancel_launch` and `close` cancel preparation and detach observation/post hooks
without terminating games. Cancellation cannot revoke an already claimed OS
spawn. Closing rejects new launches. Terminal snapshots retain asynchronous startup,
observation, and post-hook errors. If no post hooks exist and a Steam target lacks
an observable game identity, dispatch is allowed with an explicit `detached` state;
post hooks with that configuration are rejected before dispatch.

## Runtime verification limits

Temporary native child processes and isolated Wine processes exercise process
identity on Linux. This does not certify native or Flatpak Steam dispatch, Proton
runtime namespace visibility, launcher handoffs, or every Windows application.
Those require a disposable Steam/Proton environment. In particular, a Protontricks
version may dereference a symlinked executable itself; retaining the lexical path
in Python does not prove Windows companion-file lookup behavior.
