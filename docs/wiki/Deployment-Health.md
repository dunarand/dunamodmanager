# Deployment Health

Use **Deployment Health** to see when enabled mods supply files for the same destination, when
mutually exclusive variants are enabled, or when deployed files need repair.

1. Select the affected game and activate the loadout you want to inspect.
2. In the sidebar, open **Game Tools** → **Deployment Health**. You can also click a mod's collision
   indicator in the library to jump to its findings.
3. Run a health scan. Use **File Collisions**, **Variant Warnings**, or **Repairs** to narrow the
   results.

![Deployment Health view showing issue category filters, Physical File Collisions, Mutually Exclusive Variant Warnings, and deep inspection shortcuts](images/dmm-deployment-health.png)

## Choose which mod supplies a shared file

Expand an entry under **Physical File Collisions** and read the affected paths before choosing
**Set as Winner** on the mod you want to supply them. The competing mod's files remain in staging.
When you disable the winner, DMM can restore an eligible competing file.

If an individual mod shows a variant warning, open **Mod Details** → **Files** and keep the intended
option pack active. Follow the mod author's instructions when choosing variants.

## Repair a deployment

Expand a result under **Deployment Integrity & Repairs** to see what changed. **Repair** redeploys
the affected files from staging. If you intentionally edited a deployed file, review the finding
before repairing it.

For asset priority managed by the game, see [Deploy Order](Deploy-Order.md). If a game crashes and
the scan gives you no clear cause, see [Game Troubleshooting](Game-Troubleshooting-Guide.md).
