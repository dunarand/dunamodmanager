# Nexus Mods assets

Assets formatted for the Nexus Mods page header, card thumbnail, and media gallery.

## Page artwork & copy

| Asset | Dimensions | Description |
| --- | --- | --- |
| [Header banner](banner.png) | 1300 × 372 | Page header with dark left safe-zone for Nexus dynamic UI |
| [Card thumbnail](thumbnail.png) | 1600 × 900 | High-visibility card thumbnail with prominent headers and pillars |
| [BBCode hero logo](logo-128.png) | 128 × 128 | Compact app logo sized for the Nexus BBCode description header |
| [Description BBCode](description.bbcode) | — | Copy-paste Nexus Mods description mirroring `README.md` |

## Showcase gallery

[`screenshots/`](screenshots/) keeps the complete, ordered 14-image 1080p set in one directory for
direct Nexus Mods media uploads.

> **Duplicate notice:** 10 of these 14 files are intentional copies of screenshots in
> `docs/wiki/images/` (the other 4 — `06`, `08`, `09`, and `14` — are uncropped full-window 1080p
> captures where the wiki uses cropped dialog shots). When refreshing screenshots in
> `docs/wiki/images/`, update the matching file below to avoid drift:

| # | Nexus gallery file | Wiki counterpart (`docs/wiki/images/`) | Relationship |
| --- | --- | --- | --- |
| 01 | [`01-mod-library.png`](screenshots/01-mod-library.png) | [`dmm-modlist-mod-details.png`](../../wiki/images/dmm-modlist-mod-details.png) | Exact copy |
| 02 | [`02-managed-games.png`](screenshots/02-managed-games.png) | [`dmm-managed-games-library.png`](../../wiki/images/dmm-managed-games-library.png) | Exact copy |
| 03 | [`03-dependency-graph.png`](screenshots/03-dependency-graph.png) | [`dmm-dependency-graph.png`](../../wiki/images/dmm-dependency-graph.png) | Exact copy |
| 04 | [`04-dependency-graph-isolated.png`](screenshots/04-dependency-graph-isolated.png) | [`dmm-dependency-graph-isolated.png`](../../wiki/images/dmm-dependency-graph-isolated.png) | Exact copy |
| 05 | [`05-dependency-analyzer.png`](screenshots/05-dependency-analyzer.png) | [`dmm-dependency-analyzer.png`](../../wiki/images/dmm-dependency-analyzer.png) | Exact copy |
| 06 | [`06-deployment-health.png`](screenshots/06-deployment-health.png) | [`dmm-deployment-health.png`](../../wiki/images/dmm-deployment-health.png) | Uncropped 1080p |
| 07 | [`07-deploy-order.png`](screenshots/07-deploy-order.png) | [`dmm-deploy-order.png`](../../wiki/images/dmm-deploy-order.png) | Exact copy |
| 08 | [`08-downloads.png`](screenshots/08-downloads.png) | [`dmm-downloads.png`](../../wiki/images/dmm-downloads.png) | Uncropped 1080p |
| 09 | [`09-game-log-parser.png`](screenshots/09-game-log-parser.png) | [`dmm-game-log-parser.png`](../../wiki/images/dmm-game-log-parser.png) | Uncropped 1080p |
| 10 | [`10-card-studio.png`](screenshots/10-card-studio.png) | [`dmm-mod-analytics-card-studio.png`](../../wiki/images/dmm-mod-analytics-card-studio.png) | Exact copy |
| 11 | [`11-technical-analytics.png`](screenshots/11-technical-analytics.png) | [`dmm-mod-analytics-technical-charts.png`](../../wiki/images/dmm-mod-analytics-technical-charts.png) | Exact copy |
| 12 | [`12-card-studio-export.png`](screenshots/12-card-studio-export.png) | [`dmm-mod-analytics-export-example.png`](../../wiki/images/dmm-mod-analytics-export-example.png) | Exact copy |
| 13 | [`13-theme-game-artwork.png`](screenshots/13-theme-game-artwork.png) | [`dmm-theme-game-artwork.png`](../../wiki/images/dmm-theme-game-artwork.png) | Exact copy |
| 14 | [`14-activity-feed.png`](screenshots/14-activity-feed.png) | [`dmm-activity-feed.png`](../../wiki/images/dmm-activity-feed.png) | Uncropped 1080p |

## Export

```sh
rsvg-convert --output banner.png banner.svg
rsvg-convert --output thumbnail.png thumbnail.svg
rsvg-convert --width 128 --height 128 --output logo-128.png \
  ../../../share/icons/hicolor/scalable/apps/com.github.dunarand.dunamodmanager.svg
```
