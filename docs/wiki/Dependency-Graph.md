# Dependency Graph

Use the **Dependency Graph** to see which mods require a shared library, which mods depend on the
one you selected, and which requirements are missing or disabled.

Open **Game Tools** → **Dependency Graph**, or right-click a mod and choose
**View in Dependency Graph** to start from that mod. Select a node to inspect its connections. Use
the legend to read link and status styles. Required links are solid and optional links are dashed.

![Dependency Graph isolated view focusing on a selected mod's required and optional prerequisites with directional arrows and legend](images/dmm-dependency-graph-isolated.png)

![Dependency Graph full galaxy view showing all mod relationships and shared core frameworks across a large loadout](images/dmm-dependency-graph.png)

## Update or edit requirements

Use the graph's requirements sync control if upstream data needs refreshing. To inspect or adjust a
particular mod's rules, right-click the mod in the library and open **Manage Requirements**. For a
list of missing or disabled prerequisites, use [Dependency Analyzer](Dependency-Analyzer.md).

The graph requires WebKitGTK 6.0 in builds that provide it. You can inspect requirements in the
analyzer when the graph is unavailable. [FAQ](FAQ.md)
