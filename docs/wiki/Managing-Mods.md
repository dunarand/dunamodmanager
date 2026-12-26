# Mod Library

Open a game from **Managed Games** to see its mod library. The library is where you import archives,
choose which mods to enable, and inspect versions, files, and requirements.

![Mod Library showing installed mods, deployment status indicators, version updates, and the Details inspector](images/dmm-modlist-mod-details.png)

## Add and enable a mod

- To import a local mod, choose **Add Mod** in the header and select an archive. The menu also
  offers an uncompressed folder, a GitHub release, or a Thunderstore package.
- For a mod you downloaded through DMM, wait for it to appear in the library.
  [Downloads](Downloads.md)

![Add Mod from GitHub dialog showing repository URL lookup, release selection, and archive download](images/dmm-add-mod-from-github.png)

GitHub release lookups and update checks work without a token. If you reach GitHub's API limit, see
[Optional GitHub Token Setup](GitHub-Token-Setup.md) for a higher quota.

| State | What it means | Next action |
| --- | --- | --- |
| **Downloaded** | DMM has the archive. | **Stage** to extract it, or **Enable** to stage and deploy it. |
| **Disabled** | The extracted files are in staging. | **Enable** to deploy them. **Unstage** removes those files and keeps the archive. |
| **Enabled** | DMM has deployed the files using the game's rules. | **Disable** to remove the deployment and keep the staged files. |

Right-click a mod for the available actions. When the mod includes an installer, follow its prompts
to choose the appropriate variant and any required patches.

![Downloaded mod row with its context menu open showing Enable, Stage, Update Mod, Properties, Files, Tags, and Dependencies actions](images/dmm-mod-context-menu.png)

## Find and inspect a mod

Press `Ctrl+F` to search the library. Open the filters pane with `Ctrl+Shift+F`. Clear the search
and any filters if an expected mod is missing from the table.

Select a row and open the side pane if it is collapsed. **Details** shows the available mod
metadata, **Reqs** lists prerequisites, and **Files** shows archives and staged files. Right-click a
mod for version, requirement, and other actions available for that entry.

![Mod Details Files tab showing selective staged file toggles and Apply File Changes](images/dmm-mod-details-files.png)

![Mod Details Requirements tab showing required prerequisites and enabled status](images/dmm-mod-details-requirements.png)

### Mod Properties

Open **Properties** from a mod's context menu to read its full description, manage custom
requirement overrides and replacement aliases, or edit metadata for local mods.

![Mod Properties Description tab showing formatted mod overview and collapsible spoiler sections](images/dmm-mod-properties-description.png)

![Mod Properties Dependencies tab showing upstream requirements, custom requirement controls, and replacement aliases](images/dmm-mod-properties-dependencies.png)

![Local Mod Properties Metadata tab showing editable title, author, version, category, cover image, and description](images/dmm-local-mod-properties-metadata.png)

## Switch mod versions

To keep another version of a local mod, right-click it and choose **Add Version**. Select an archive
or uncompressed folder, check the suggested version, and choose **Add**. DMM keeps the current
version selected and leaves deployed files alone. Using **Add Mod** instead creates a separate
library entry for a new external import.

If two versions share a label, use their filenames to tell them apart. To correct a label, select
that version and edit **Version** in **Properties → Metadata**. The title, author, and description
apply to every version of that mod.

- Right-click a mod and choose **Change Version** (or use the version selector in the **Files** tab)
  to switch between downloaded archives for that mod.
- Under **Preferences → Behavior**, you can choose whether switching versions keeps the mod's
  staged/enabled status, automatically unstages the old version's files, or automatically switches
  when an update finishes downloading.

## Archive transforms and Mod Recipes

Many mod archives ship with extra wrapper folders or non-standard layouts. DMM handles them
automatically:

- **Archive transforms** reshape messy archive folders during staging so files land in the right
  game directories. You can customize or test transform rules for any game under
  **Preferences → Games → Edit Advanced Settings**.
- **Mod Recipes** save the layout rules and installer (FOMOD) choices used when staging a mod. When
  you update or reinstall that mod later, DMM replays your recipe automatically—and prompts you only
  if the new archive's structure changed.

## Work with a loadout

- **Tags**: Right-click a mod and choose **Tags** to organize your library with custom user tags,
  filter by tag in the filters pane (`Ctrl+Shift+F`), or hide tagged groups from the main list.
- **Profiles**: Use [Mod Profiles](Mod-Profiles.md) to save a configuration you want to return to.
- **Conflicts & requirements**: For a collision indicator, start in
  [Deployment Health](Deployment-Health.md). For a missing prerequisite, open
  [Dependency Analyzer](Dependency-Analyzer.md).

Before verifying files through Steam, disable the enabled mods in DMM. After Steam finishes, enable
the same mods again.
