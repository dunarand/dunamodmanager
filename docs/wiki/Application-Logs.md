# Application Logs

Open **Management** → **Logs** to review messages from DMM itself. Use it when the manager reports
an error during staging, deployment, downloads, or launch.

1. Repeat the action that failed and note what DMM showed.
2. Open **Logs**. Look for warnings or errors near the time of the action. Use the toolbar to open
   the latest session log or copy a sanitized diagnostic report.
3. Review the report before sharing it. Include your DMM version, distribution, and the steps
   leading up to the error.
   [GitHub issue tracker](https://github.com/dunarand/dunamodmanager/issues)

![Application Logs view showing severity filter badges, search bar, diagnostic toolbar, and sanitized session entries](images/dmm-app-logs.png)

For errors emitted by a running game or its loader, see [Game Log Parser](Game-Log-Parser.md). For
terminal commands and JSON exports, see [CLI Reference](CLI-Reference.md).
