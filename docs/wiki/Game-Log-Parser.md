# Game Log Parser

Open **Game Tools** → **Game Log Parser** to read the engine and framework logs supported by the
active game's configuration. This is useful when a game starts with errors or closes during startup.

1. Select the game and parse the latest session. Press `F5` in the log parser to run it again.
2. Use the source list and time window to focus on the failed run. Search for a loader name, a
   missing file, or a phrase from the error you saw.
3. Inspect the matching lines around the error. If startup messages are missing, widen the time
   window or enable informational messages.
4. Use the report control to copy a diagnostic report. Review it before sharing it.

![Game Log Parser showing a detected crash banner, suspect mod identification, severity filters, source and session selectors, and parsed warnings](images/dmm-game-log-parser.png)

If DMM reports that log parsing is unavailable, check whether your game configuration defines log
locations and whether the game or framework has run far enough to write a log.
[Game Troubleshooting](Game-Troubleshooting-Guide.md)
