# Duna Mod Manager

**Native Linux mod manager built to keep complex modlists working.**

Duna Mod Manager (DMM) is built for Linux desktop PCs and handhelds, with touch-friendly controls
for Steam Deck. It supports 99 games out of the box—plus easy-to-write game configs with no coding
required—along with automatic archive layout fixes, saved Mod Recipes, built-in version switching,
separate mod profiles, dependency checks, and guided crash bisection.

![Duna Mod Manager main window showing a populated mod library, active game sidebar, and mod details pane](images/dmm-modlist-mod-details.png)

## Start here

1. [Install DMM](Installation-Guide.md) on your Linux desktop (AppImage recommended), see
   [AppImage Desktop Integration](AppImage-Desktop-Integration.md) if you don't use an AppImage
   manager, or follow the [Steam Deck setup](Steam-Deck-Setup.md).
2. Follow the [first mod quickstart](Quickstart-Tutorial.md) to add a game, import or download a
   mod, enable it, and launch the game.
3. Connect your Nexus account if you want downloads and metadata from Nexus Mods.
   [Nexus Mods setup](Nexus-Mods-Integration.md)

Find your game in [Supported Games](Supported-Games.md) for deployment, loader, and Proton notes.

## Use DMM

- [Managed Games](Managed-Games.md) covers adding installations, switching games, and launching.
- [Mod Library](Managing-Mods.md) explains mod states, filters, and file inspection.
- [Downloads](Downloads.md) explains the queue and what to do when an archive is ready.
- [Mod Profiles](Mod-Profiles.md) covers saving, editing, switching, and exporting loadouts.
- [Modding Tools](Modding-Tools-Guide.md) explains how to run native and Proton tools.
- [Appearance and Accessibility](Appearance.md) covers themes and mod-list columns.
- [Application Updates](Application-Updates.md) explains release checks and upgrades.
- [Activity Feed](Activity-Feed.md) shows where to review events and update notifications.
- [Mod Analytics](Mod-Analytics.md) covers library charts and shareable loadout cards.

## Fix a problem

| What you see | Where to start |
| --- | --- |
| Two enabled mods supply the same file, or deployed files need repair | [Deployment Health](Deployment-Health.md) |
| A patch or plugin needs a different load position | [Deploy Order](Deploy-Order.md) |
| A prerequisite is missing or disabled | [Dependency Analyzer](Dependency-Analyzer.md) |
| You need to trace relationships between mods | [Dependency Graph](Dependency-Graph.md) |
| A loader or game reported an error | [Game Log Parser](Game-Log-Parser.md) |
| A modded game crashes, and you need a guided investigation | [Game Troubleshooting](Game-Troubleshooting-Guide.md) |
| DMM reports an error while downloading, staging, or deploying | [Application Logs](Application-Logs.md) |
| DMM itself has rendering or icon issues | [DMM Troubleshooting](DMM-Troubleshooting-Guide.md) |

For installation and storage questions, see the [FAQ](FAQ.md) and
[Multi-Drive Staging](Multi-Drive-Staging.md). To report a DMM problem, use the
[GitHub issue tracker](https://github.com/dunarand/dunamodmanager/issues).

## Reference and contributing

- [CLI Reference](CLI-Reference.md) covers launch commands, read-only inspection, logs, and updates.
- [Game Config Schema](Game-Config-Schema.md) and [Plugin Archetypes](Plugin-Archetypes-Guide.md)
  explain how to add game support.
- [Troubleshooter Schema](Troubleshooter-Schema.md) explains how to write game diagnostics.
- [Contributing](Contributing.md), [Architecture](Architecture.md),
  [Development Harness](Development-Harness.md), and [Docker Development](Docker-Dev-Environment.md)
  cover working on DMM itself.
