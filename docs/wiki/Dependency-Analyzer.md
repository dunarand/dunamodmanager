# Dependency Analyzer

Use **Dependency Analyzer** to find missing or disabled prerequisites for the active game. Open
it from **Game Tools** in the sidebar.

1. Start with **Missing Required**. Expand an entry to see which mods need it and follow the
   provider link where available.
2. Review prerequisites already present in the library. Enable the required mod when it is ready,
   then refresh the scan to verify the result.
3. Review **Missing Optional** entries against the mod author's instructions. Optional components
   can provide features you may want for your loadout.

![Dependency Analyzer showing missing required and downloaded-but-disabled prerequisites with dependent mods and action controls](images/dmm-dependency-analyzer.png)

Use a replacement rule when another installed mod provides the same prerequisite. Use an ignore
rule only when you know the original requirement can be skipped. The configured aliases and ignored
rules section shows overrides you can review later.

For connected relationships, see [Dependency Graph](Dependency-Graph.md). For files that compete
for the same destination, see [Deployment Health](Deployment-Health.md).
