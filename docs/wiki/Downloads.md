# Downloads

**Downloads** shows active transfers and completed download history. Open it under **Management** in
the sidebar. To start a Nexus transfer from a browser, connect your account and open a
**Mod Manager Download** link. [Nexus Mods Integration](Nexus-Mods-Integration.md)

## Follow a transfer

- **Downloads Queue** shows the current transfer state and progress. The controls on each row let
  you pause, resume, cancel, or retry when those actions are available.
- **Nexus Metadata Queue** appears above the queue when **Queue Nexus metadata and requirements** is
  enabled in **Preferences → Behavior**. When unpaused, complete groups of 4 mods for a game fetch
  automatically while smaller remainders wait for the collection window. Use its controls to pause
  or resume the countdown timer, fetch queued information immediately, or retry incomplete items.
- **Download History** helps you find the archive after a transfer completes. Use the mod library to
  check its installation state and choose what to deploy.

![Downloads view showing active cross-game transfers in the queue above completed Download History](images/dmm-downloads.png)

## Use the finished download

A new mod normally appears in the library as **Downloaded**. Choose **Stage** to inspect and extract
the archive, then **Enable** to deploy it. You can also choose **Enable** directly to stage and
deploy in one operation. Updates to a mod you already use can follow a different workflow based on
your update preferences. [Mod Library](Managing-Mods.md)

If a Nexus link hands off to the wrong application or never arrives, check the desktop URL
association. If the archive is already on disk, use **Add Mod** in the library to select it.
[Nexus Mods Integration](Nexus-Mods-Integration.md)

## Stream progress to external apps and widgets

While Duna Mod Manager is running, external scripts and desktop widgets (such as Waybar or Polybar)
can observe active downloads on demand without polling internal files:

```bash
# Show current active downloads once
dmm download status --json

# Stream live updates across all games and reconnect if DMM restarts
dmm download watch --json --reconnect
```

To pair live progress with human-readable game names, icons, and cover art, query
`dmm game list --available --json` alongside the stream. See the
[CLI Reference](CLI-Reference.md#dmm-download-status-and-dmm-download-watch) for the full stream
schema and
[`download_progress_widget.py`](https://github.com/dunarand/dunamodmanager/blob/main/docs/examples/download_progress_widget.py)
for a ready-to-run widget adapter script.
