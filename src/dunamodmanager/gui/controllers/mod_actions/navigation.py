from __future__ import annotations

import logging
from typing import Any

from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.staging import get_mod_staging_dir, get_staged_file_name
from dunamodmanager.gui.controllers.base import (
    ControllerAccessMixin,
    get_active_game_id,
    get_config,
    run_in_background,
)
from dunamodmanager.gui.utils.async_helpers import is_window_game_current
from dunamodmanager.gui.utils.desktop import open_path, open_url, reveal_in_file_manager

logger = logging.getLogger(__name__)


class NavigationActionsMixin(ControllerAccessMixin):
    """Actions for opening external file managers, download folders, and Nexus pages."""

    def on_browse_staged(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        item = self.window._get_mod_item_by_id(mod_uid)
        if not item:
            return

        game_name = get_active_game_id()
        item_uid = item.mod_uid
        item_title = item.title
        active_file_name = item.active_file_name
        active_status = item.active_status
        is_tool = bool(getattr(item, "is_tool", False))

        def _task() -> tuple[str | None, Any, bool]:
            staged_file = get_staged_file_name(game_name, item_uid, item_title)
            mod_dir = get_mod_staging_dir(game_name, item_uid, item_title)
            return staged_file, mod_dir, mod_dir.exists()

        def _success(result: tuple[str | None, Any, bool]) -> None:
            if not is_window_game_current(self.window, game_name, get_active_game_id()):
                return
            staged_file, mod_dir, exists = result
            if exists and (
                staged_file == active_file_name
                or (
                    not staged_file
                    and (
                        active_status
                        in (
                            ModStatus.STAGED,
                            ModStatus.ENABLED,
                            ModStatus.ACTIVE_TOOL,
                            ModStatus.DISABLED,
                        )
                        or is_tool
                    )
                )
            ):
                try:
                    item.cached_issues = None
                except Exception as e:
                    logger.debug("Failed resetting cached_issues on item: %s", e)
                open_path(mod_dir)
            else:
                self.show_toast(
                    translate("ui.controllers.mod_actions.navigation.not_staged", title=item_title)
                )

        def _error(err: Exception) -> None:
            logger.warning("Failed inspecting staged directory for %s: %s", item_title, err)
            if not is_window_game_current(self.window, game_name, get_active_game_id()):
                return
            self.show_toast(
                translate("ui.controllers.mod_actions.navigation.not_staged", title=item_title)
            )

        run_in_background(_task, _success, _error)

    def on_show_dl(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        item = self.window._get_mod_item_by_id(mod_uid)
        if not item:
            return

        config = get_config()
        game_name = get_active_game_id()
        download_dir = config.get_game_download_dir(get_game_domain(game_name))

        dl_path = download_dir / item.active_file_name if item.active_file_name else download_dir
        reveal_in_file_manager(dl_path)

    def on_open_mod_page(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        item = self.window._get_mod_item_by_id(target_id)
        mod_uid = str(item.mod_uid) if item else target_id
        game_name = get_active_game_id()

        def _open(url: str | None) -> None:
            if url:
                open_url(url)

        run_in_background(
            lambda: self.manager.get_mod_browser_url(game_name, mod_uid),
            _open,
            lambda err: logger.warning("Could not resolve mod page: %s", err),
        )

    def on_open_author_page(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        item = self.window._get_mod_item_by_id(target_id)
        if not item:
            return
        game_name = get_active_game_id()
        game_domain = get_game_domain(game_name)
        author = item.author if item.author and item.author != "Unknown" else ""

        if item.is_thunderstore:
            if author:
                plugin = plugin_registry.find_plugin(game_name) or plugin_registry.get_plugin(
                    game_name
                )
                community = getattr(plugin, "thunderstore_community", None)
                if community:
                    url = f"https://thunderstore.io/c/{community}/p/{author}/"
                else:
                    url = f"https://thunderstore.io/package/{author}/"
                open_url(url)
            return
        plugin = plugin_registry.find_plugin(game_name)
        nexus_domain = plugin.nexus_domain if plugin is not None else (game_domain or None)
        if not nexus_domain:
            return
        if author:
            url = f"https://next.nexusmods.com/profile/{author}/mods?gameId={nexus_domain}"
        else:
            url = f"https://www.nexusmods.com/{nexus_domain}/users"

        open_url(url)

    def on_open_category_page(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        item = self.window._get_mod_item_by_id(target_id)
        if not item:
            return
        game_name = get_active_game_id()
        game_domain = get_game_domain(game_name)
        plugin = plugin_registry.find_plugin(game_name)
        nexus_domain = plugin.nexus_domain if plugin is not None else (game_domain or None)
        if not nexus_domain:
            return
        cat_id = getattr(item, "category_id", 0)
        if cat_id and cat_id > 0:
            url = f"https://www.nexusmods.com/{nexus_domain}/mods/categories/{cat_id}/"
        else:
            url = f"https://www.nexusmods.com/{nexus_domain}/mods/categories/"

        open_url(url)

    def on_open_properties_mod(self, action: Any, param: Any) -> None:
        """Open the unified ModPropertiesWindow dialog for the targeted mod."""
        target_id = param.get_string()
        item = self.window._get_mod_item_by_id(target_id)
        if not item:
            return
        from dunamodmanager.gui.mod_details import ModPropertiesWindow

        ModPropertiesWindow.open(item, transient_for=self.window, default_tab="description")
