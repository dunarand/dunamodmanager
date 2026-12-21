# Managed Games

**Managed Games** is where you add a game, switch the active library, and open game-specific
settings. Add the installation that you actually launch, especially if you keep multiple
installations or can run both a native Linux build and a Proton build.

1. Select **Managed Games** in the sidebar, then click **Add Game**.
2. Choose a detected Steam installation, or use the manual folder option for a local installation.
   Select the game installation folder, where the game's executable and data live.
3. Open the game from **Managed Games**. Its mod library and game tools are now available.

![Managed Games library grid showing multiple configured games with mod counts and switch controls](images/dmm-managed-games-library.png)

![Add Game to Manage dialog showing discovered Steam installations with Manage buttons and Manually Select Folder control](images/dmm-add-game.png)

If the game is on another drive, DMM may offer a staging folder on that filesystem. See
[Multi-Drive Staging](Multi-Drive-Staging.md). For game-specific deployment and launch notes, see
[Supported Games](Supported-Games.md).

## Launch the active game

Use **Launch Game** in the header or press `Ctrl+G`. When the game offers multiple launch targets,
check **Game Launch Preferences** for the configured target. Some mods require a particular loader
or Proton setup. Follow the game's and framework's instructions when choosing the launch target.
[Modding Tools](Modding-Tools-Guide.md)
