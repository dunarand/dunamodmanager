# Brand assets

Core visual identity assets: standalone marks, section headers, and dividers.

## Contents

- `logos/`: Standalone marks (`mark-on-dark.*`, `mark-on-light.*`, `mark-monochrome.*`).
- `sections/`: Category headers (`features`, `requirements`, `installation`, `getting-started`,
  `support`, `uninstallation`, `license`), 1200 × 112 px.
- `spacers/`: Connected-node rule (`rule.*`, 1200 × 48 px) and curved-fork divider (`branch.*`, 1200
  × 64 px).
- `brand-kit-preview.png`: Visual overview of spacers and section headers.

Canonical app icon source:
[`share/icons/hicolor/scalable/apps/com.github.dunarand.dunamodmanager.svg`](../../../share/icons/hicolor/scalable/apps/com.github.dunarand.dunamodmanager.svg).
The repository README and source distributions use the 512 × 512 export at
[`../dunamodmanager.png`](../dunamodmanager.png); render any other tile size on demand with
`rsvg-convert`.

## Palette

| Role | Value | Notes |
| --- | --- | --- |
| Background | `#090b10` | Banner / deep canvas |
| Surface | `#242733` | App tile / section background |
| Primary text | `#eeeff7` | Headings and mark geometry |
| Secondary text | `#b5bfce` | Supporting text |
| Purple accent | `#a855f7` | Core node / primary accent |
| Green accent | `#32c88a` | Mod nodes |
| Cyan accent | `#38c8e8` | Dependency links |

## Export

```sh
# Render any app icon size from the canonical SVG
rsvg-convert --width 512 --height 512 --output ../dunamodmanager.png \
  ../../../share/icons/hicolor/scalable/apps/com.github.dunarand.dunamodmanager.svg

# Render a section header
rsvg-convert --output sections/features.png sections/features.svg
```
