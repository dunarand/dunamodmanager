# Deploy Order

Use **Deploy Order** to control the order in which a game loads eligible mod assets or plugins. The
controls depend on the game's configuration and the type of files supplied by enabled mods.

1. Select your game and open **Game Tools** → **Deploy Order**.
2. Read the rule shown for the game. **First-wins** gives precedence to earlier entries.
   **Last-wins** gives precedence to later entries.
3. Use the available order controls. Drag the reorder handle or edit the priority number where those
   controls are offered. For games that give standard files their filename order, use **Head** or
   **Tail** to pin a mod before or after that group.
4. Click the checkmark in the header to apply your changes. Use **Discard** to reload the saved
   order while editing.

![Deploy Order view showing plugin counts, missing master warning, drag handles, priority numbers, and Head/Tail sections](images/dmm-deploy-order.png)

## Game-specific controls

**Head** means earlier and **Tail** means later. The game's priority rule determines which end wins.
A game's rules can limit ordering to particular file types, so an enabled mod may have no assets
shown here.

When DMM prompts you to synchronize a game manifest, use the displayed **Sync Manifest** or
**Sync plugins.txt** action. Address validation errors shown in the view before trying again. For
example, a plugin may require a master that is missing, disabled, or loaded too late.

If two mods supply the same destination file and you need to choose its owner, use
[Deployment Health](Deployment-Health.md).
