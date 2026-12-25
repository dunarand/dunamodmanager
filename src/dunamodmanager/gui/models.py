from math import isfinite
from typing import Any

import gi

gi.require_version("GObject", "2.0")
from gi.repository import GLib, GObject

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.i18n.markup import sanitize_display_text
from dunamodmanager.core.models import ModSourceType, ModStatus
from dunamodmanager.core.utils.formatting import (
    format_relative_time_variants,
    parse_iso_timestamp,
)


def _format_date_val(val: str) -> tuple[str, str]:
    """Convert a stored date to full and compact display text."""
    if not val:
        return "", ""
    ts = parse_iso_timestamp(val)
    if ts is not None and isfinite(ts):
        return format_relative_time_variants(ts)
    return sanitize_display_text(val), translate("formatting.relative_time.compact.unknown")


class ModItem(GObject.Object):
    """Data model representing a Mod in the UI."""

    __gtype_name__ = "ModItem"

    def __init__(
        self,
        mod_uid: str = "",
        title: str = "",
        author: str = "",
        categories: str = "",
        category_id: int = 0,
        status: str = "",
        publish_date: str = "",
        update_date: str = "",
        download_date: str = "",
        url: str = "",
        picture_url: str = "",
        is_outdated: bool = False,
        update_file_id: str = "",
        active_file_name: str = "",
        tags: str = "",
        user_tags: list[dict[str, str]] | None = None,
        update_ignored: bool = False,
        needs_repair: bool = False,
        is_unavailable: bool = False,
        files: list | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__()
        self._mod_uid = mod_uid
        self.source = str(kwargs.get("source") or ModSourceType.OFFSITE)
        self._provider_mod_id = str(kwargs.get("provider_mod_id") or "")
        self._title = title
        self._author = author
        self._categories = categories
        self._category_id = int(category_id or 0)
        self._status = status
        self._publish_date = publish_date
        self._update_date = update_date
        self._download_date = download_date
        self._url = url
        self._picture_url = picture_url
        self._is_outdated = is_outdated
        self._update_file_id = update_file_id
        self._active_file_name = active_file_name
        self._tags = tags
        self.user_tags: list[dict[str, Any]] = user_tags or []

        self._is_tool = bool(kwargs.get("is_tool", False))
        self._is_isolated_tool = bool(kwargs.get("is_isolated_tool", False))
        self._tool_strategy = kwargs.get("tool_strategy")

        self._update_ignored = update_ignored
        self._needs_repair = needs_repair
        self._has_conflict = bool(kwargs.get("has_conflict", False))
        self._conflict_tooltip = str(kwargs.get("conflict_tooltip", ""))
        self._description = str(kwargs.get("description") or "")
        self.custom_url = str(kwargs.get("custom_url") or url or "")
        self.latest_version = str(kwargs.get("latest_version") or "")
        self._is_unavailable = bool(
            is_unavailable
            or kwargs.get("is_unavailable")
            or "Unavailable on Nexus Mods" in self._description
            or "Unavailable on GitHub" in self._description
            or "Unavailable on Thunderstore" in self._description
        )
        self.files: list = files or []
        self.is_optional_file = bool(kwargs.get("is_optional_file", False))
        self.file_category_id = kwargs.get("file_category_id")
        self.file_category_name = str(kwargs.get("file_category_name") or "")

        self._active_version = ""
        self._active_upstream_version = ""
        self._active_status = "Unknown"
        self._active_is_outdated = False
        self._active_download_date = ""
        self.update_date_text = ("", "")
        self.download_date_text = ("", "")
        self._version_markup = ""
        self._version_tooltip = ""
        self._version_is_plain = True
        self._plain_version_text = ""
        self._sanitized_title = ""
        self._sanitized_author = ""
        self._sanitized_categories = ""
        self._search_index = ""
        self._status_sort_order = 2

        # Tier 1 Presentation Model Caching (0ms instant sync UI rendering)
        self.cached_requirements: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None
        self.has_requirements_synced: bool | None = None
        self.cached_file_entries: list[str] | None = None
        self.cached_archive_entries: list[str] | None = None
        self.cached_staged_entries: list[str] | None = None
        self.cached_staged_size: int | None = None
        self.cached_nested_tree: dict[str, Any] | None = None
        self.cached_issues: dict[str, Any] | None = None

        self._recalculate_cached_fields()
        if not self.files and update_file_id:
            self._update_file_id = update_file_id

    def invalidate_staging_cache(self) -> None:
        """Invalidate cached disk staging size, issues, and file entries."""
        self.cached_staged_size = None
        self.cached_staged_entries = None
        self.cached_issues = None

    def invalidate_requirements_cache(self) -> None:
        """Invalidate cached mod and DLC requirements."""
        self.cached_requirements = None
        self.has_requirements_synced = None

    def invalidate_file_tree_cache(self) -> None:
        """Invalidate cached archive and staging file tree entries."""
        self.cached_file_entries = None
        self.cached_archive_entries = None
        self.cached_staged_entries = None
        self.cached_nested_tree = None

    def _recalculate_status_sort_order(self) -> bool:
        previous = self._status_sort_order
        if self._needs_repair:
            self._status_sort_order = -1
        elif self._active_status == ModStatus.ENABLED:
            self._status_sort_order = 0
        elif self._active_status == ModStatus.DISABLED:
            self._status_sort_order = 1
        else:
            self._status_sort_order = 2
        return self._status_sort_order != previous

    def _recalculate_cached_fields(self) -> list[str]:
        """Precompute active file attributes and display formats.

        Returns a list of GObject property names whose values actually changed.
        """
        old_status = self._active_status
        old_version = self._active_version
        old_upstream_version = self._active_upstream_version
        old_mod_is_outdated = self._is_outdated
        old_update_file_id = self._update_file_id
        old_download_date = self._active_download_date
        old_fmt_update_date = self.update_date_text
        old_fmt_download_date = self.download_date_text
        old_version_markup = self._version_markup
        old_version_tooltip = self._version_tooltip
        old_search_index = self._search_index

        matched = None
        for f in self.files:
            if f.get("file_name") == self._active_file_name:
                matched = f
                break

        if matched:
            self._active_version = matched.get("local_version", "")
            self._active_upstream_version = matched.get("version", "")
            self._active_status = matched.get("status", "Unknown")
            self._active_is_outdated = (
                False if self._update_ignored else matched.get("is_outdated", False)
            )
            self._active_download_date = matched.get("download_date", "")
            self._is_outdated = self._active_is_outdated
            self._update_file_id = str(matched.get("update_file_id") or "")
            if "is_optional_file" in matched:
                self.is_optional_file = bool(matched.get("is_optional_file"))
            if "file_category_id" in matched:
                self.file_category_id = matched.get("file_category_id")
            if "file_category_name" in matched:
                self.file_category_name = str(matched.get("file_category_name") or "")
        else:
            self._active_version = ""
            self._active_upstream_version = ""
            self._active_status = "Unknown"
            self._active_is_outdated = False
            self._active_download_date = ""
            self._is_outdated = False
            self._update_file_id = ""

        # Precompute sanitized display strings so bind_text_cell avoids per-cell scanning
        title_str = self._title if isinstance(self._title, str) else str(self._title or "")
        self._sanitized_title = (
            title_str.replace("\x00", "\ufffd") if "\x00" in title_str else title_str
        )
        author_str = self._author if isinstance(self._author, str) else str(self._author or "")
        self._sanitized_author = (
            author_str.replace("\x00", "\ufffd") if "\x00" in author_str else author_str
        )
        cat_str = (
            self._categories if isinstance(self._categories, str) else str(self._categories or "")
        )
        self._sanitized_categories = (
            cat_str.replace("\x00", "\ufffd") if "\x00" in cat_str else cat_str
        )

        # Precompute formatted relative dates
        self.update_date_text = _format_date_val(self._update_date)
        self.download_date_text = _format_date_val(self._active_download_date)

        # Precompute version markup and tooltip
        has_multi_files = len(self.files) > 1
        prefix = (
            f"<span foreground='#3584e4'>({len(self.files)})</span> " if has_multi_files else ""
        )

        raw_ver = str(self._active_version)
        clean_ver = raw_ver.replace("\x00", "\ufffd") if "\x00" in raw_ver else raw_ver
        self._plain_version_text = clean_ver
        self._version_is_plain = not has_multi_files and not self._active_is_outdated
        esc_ver = GLib.markup_escape_text(clean_ver)
        if self._active_is_outdated:
            raw_up_ver = str(self._active_upstream_version)
            clean_up_ver = (
                raw_up_ver.replace("\x00", "\ufffd") if "\x00" in raw_up_ver else raw_up_ver
            )
            esc_up_ver = GLib.markup_escape_text(clean_up_ver)
            self._version_markup = f"{prefix}{esc_ver} <span fgcolor='orange'>→ {esc_up_ver}</span>"
            if has_multi_files:
                self._version_tooltip = f"({len(self.files)}) {clean_ver} → {clean_up_ver}"
            else:
                self._version_tooltip = f"{clean_ver} → {clean_up_ver}"
        else:
            self._version_markup = f"{prefix}{esc_ver}"
            if has_multi_files:
                self._version_tooltip = f"({len(self.files)}) {clean_ver}"
            else:
                self._version_tooltip = clean_ver

        mod_uid = self._mod_uid
        if self.user_tags:
            tag_names = " ".join(
                f"{t.get('name', '')} {t.get('description', '')}".strip()
                for t in self.user_tags
                if not t.get("is_internal")
            )
            self._search_index = (
                f"{self._title} {mod_uid} {self._author} "
                f"{self._active_file_name} {self._categories} {tag_names}"
            ).lower()
        else:
            self._search_index = (
                f"{self._title} {mod_uid} {self._author} "
                f"{self._active_file_name} {self._categories}"
            ).lower()

        changed: list[str] = []
        if self._active_status != old_status:
            changed.append("active-status")
            changed.append("status")
        if self._active_version != old_version:
            changed.append("active-version")
        if self._active_upstream_version != old_upstream_version:
            changed.append("active-upstream-version")
        if self._is_outdated != old_mod_is_outdated:
            changed.append("is-outdated")
        if self._update_file_id != old_update_file_id:
            changed.append("update-file-id")
        if self._active_download_date != old_download_date:
            changed.append("active-download-date")
        if self.update_date_text != old_fmt_update_date:
            changed.append("formatted-update-date")
        if self.download_date_text != old_fmt_download_date:
            changed.append("formatted-download-date")
        if self._version_markup != old_version_markup:
            changed.append("version-markup")
        if self._version_tooltip != old_version_tooltip:
            changed.append("version-tooltip")
        if self._search_index != old_search_index:
            changed.append("search-index")
        if self._recalculate_status_sort_order():
            changed.append("status-sort-order")
        return changed

    def refresh_derived_fields(self) -> None:
        """Recalculate derived fields and notify bindings of changed values."""
        for prop in self._recalculate_cached_fields():
            self.notify(prop)

    def update_from_dict(self, data: dict[str, Any]) -> None:
        """Update ModItem properties in-place and notify UI bindings."""
        self.freeze_notify()
        try:
            changed_props: list[str] = []
            recalc = False

            if "source" in data:
                self.source = str(data["source"])
                recalc = True
            if "provider_mod_id" in data and self._provider_mod_id != str(
                data["provider_mod_id"] or ""
            ):
                self._provider_mod_id = str(data["provider_mod_id"] or "")
                changed_props.append("provider-mod-id")
                recalc = True
            if "title" in data and self._title != data["title"]:
                self._title = str(data["title"])
                changed_props.append("title")
                recalc = True
            if "author" in data and self._author != data["author"]:
                self._author = str(data["author"])
                changed_props.append("author")
                recalc = True
            if "categories" in data and self._categories != data["categories"]:
                self._categories = str(data["categories"])
                changed_props.append("categories")
                recalc = True
            if "category_id" in data and self._category_id != data["category_id"]:
                self._category_id = int(data["category_id"] or 0)
                changed_props.append("category-id")
            if "url" in data and self._url != data["url"]:
                self._url = str(data["url"])
                changed_props.append("url")
            if "picture_url" in data and self._picture_url != data["picture_url"]:
                self._picture_url = str(data["picture_url"])
                changed_props.append("picture-url")
            if "description" in data and self._description != data["description"]:
                self._description = str(data["description"])
                changed_props.append("description")
            if "status" in data and self._status != data["status"]:
                self._status = str(data["status"])
                changed_props.append("status")
            if "update_date" in data and self._update_date != data["update_date"]:
                self._update_date = str(data["update_date"])
                self.update_date_text = _format_date_val(self._update_date)
                changed_props.append("update-date")
                changed_props.append("formatted-update-date")
            if "is_outdated" in data and self._is_outdated != data["is_outdated"]:
                self._is_outdated = bool(data["is_outdated"])
                changed_props.append("is-outdated")
            if "update_file_id" in data and self._update_file_id != data["update_file_id"]:
                self._update_file_id = str(data["update_file_id"])
                changed_props.append("update-file-id")
            if "needs_repair" in data and self._needs_repair != data["needs_repair"]:
                self._needs_repair = bool(data["needs_repair"])
                changed_props.append("needs-repair")
            if "has_conflict" in data and self._has_conflict != bool(data["has_conflict"]):
                self._has_conflict = bool(data["has_conflict"])
                changed_props.append("has-conflict")
                changed_props.append("active-status")
            if "conflict_tooltip" in data and self._conflict_tooltip != str(
                data["conflict_tooltip"]
            ):
                self._conflict_tooltip = str(data["conflict_tooltip"])
                changed_props.append("conflict-tooltip")
                if self._has_conflict:
                    changed_props.append("active-status")
            if "is_unavailable" in data and self._is_unavailable != data["is_unavailable"]:
                self._is_unavailable = bool(data["is_unavailable"])
                changed_props.append("is-unavailable")

            if "user_tags" in data and self.user_tags != data["user_tags"]:
                self.user_tags = data["user_tags"] or []
                changed_props.append("title")
                recalc = True
            if "files" in data and self.files != data["files"]:
                self.files = data["files"]
                self.invalidate_file_tree_cache()
                self.invalidate_staging_cache()
                recalc = True
            if "active_file_name" in data and self._active_file_name != data["active_file_name"]:
                self._active_file_name = str(data["active_file_name"])
                self.invalidate_file_tree_cache()
                self.invalidate_staging_cache()
                changed_props.append("active-file-name")
                recalc = True

            if recalc:
                recalc_changed = self._recalculate_cached_fields()
                changed_props.extend(recalc_changed)
            elif "needs-repair" in changed_props and self._recalculate_status_sort_order():
                changed_props.append("status-sort-order")

            for prop in set(changed_props):
                self.notify(prop)
        finally:
            self.thaw_notify()

    @GObject.Property(type=str)
    def update_file_id(self) -> str:
        return self._update_file_id

    @GObject.Property(type=str)
    def mod_uid(self) -> str:
        return self._mod_uid

    @GObject.Property(type=str, default="")
    def provider_mod_id(self) -> str:
        return self._provider_mod_id

    @provider_mod_id.setter
    def provider_mod_id(self, val: str) -> None:
        val_str = str(val or "")
        if self._provider_mod_id != val_str:
            self._provider_mod_id = val_str
            self.notify("provider-mod-id")

    @GObject.Property(type=int, default=2)
    def status_sort_order(self) -> int:
        return self._status_sort_order

    @GObject.Property(type=str, default="")
    def search_index(self) -> str:
        return self._search_index

    @search_index.setter
    def search_index(self, val: str) -> None:
        if self._search_index != val:
            self._search_index = val
            self.notify("search-index")

    @GObject.Property(type=bool, default=False)
    def is_offsite(self) -> bool:
        return self.source == ModSourceType.OFFSITE

    @GObject.Property(type=bool, default=False)
    def is_github(self) -> bool:
        return self.source == ModSourceType.GITHUB

    @GObject.Property(type=bool, default=False)
    def is_thunderstore(self) -> bool:
        return self.source == ModSourceType.THUNDERSTORE

    @GObject.Property(type=bool, default=False)
    def is_nexus(self) -> bool:
        return self.source == ModSourceType.NEXUS

    @GObject.Property(type=str, default="offsite")
    def source_type(self) -> str:
        return self.source

    @GObject.Property(type=str)
    def title(self) -> str:
        return self._title

    @title.setter
    def title(self, val: str) -> None:
        if self._title != val:
            self._title = val
            self._recalculate_cached_fields()
            self.notify("title")

    @GObject.Property(type=str)
    def group_id(self) -> str:
        return f"{self._mod_uid}_{self._title}"

    @GObject.Property(type=str)
    def author(self) -> str:
        return self._author

    @author.setter
    def author(self, val: str) -> None:
        if self._author != val:
            self._author = val
            self._recalculate_cached_fields()
            self.notify("author")

    @GObject.Property(type=str)
    def categories(self) -> str:
        return self._categories

    @categories.setter
    def categories(self, val: str) -> None:
        if self._categories != val:
            self._categories = val
            self._recalculate_cached_fields()
            self.notify("categories")

    @GObject.Property(type=int, default=0)
    def category_id(self) -> int:
        return self._category_id

    @category_id.setter
    def category_id(self, val: int) -> None:
        val_int = int(val or 0)
        if self._category_id != val_int:
            self._category_id = val_int
            self.notify("category-id")

    @GObject.Property(type=str)
    def status(self) -> str:
        return self._status

    @GObject.Property(type=str)
    def publish_date(self) -> str:
        return self._publish_date

    @GObject.Property(type=str)
    def update_date(self) -> str:
        return self._update_date

    @GObject.Property(type=str)
    def formatted_update_date(self) -> str:
        return self.update_date_text[0]

    @GObject.Property(type=str)
    def download_date(self) -> str:
        return self._download_date

    @GObject.Property(type=str)
    def formatted_download_date(self) -> str:
        return self.download_date_text[0]

    @GObject.Property(type=str)
    def url(self) -> str:
        return self._url

    @url.setter
    def url(self, val: str) -> None:
        if self._url != val:
            self._url = val
            self.notify("url")

    @GObject.Property(type=bool, default=False)
    def is_outdated(self) -> bool:
        return self._active_is_outdated

    @GObject.Property(type=bool, default=False)
    def update_ignored(self) -> bool:
        return self._update_ignored

    @update_ignored.setter
    def update_ignored(self, val: bool) -> None:
        if self._update_ignored != val:
            self._update_ignored = val
            self._recalculate_cached_fields()
            self.notify("update-ignored")
            self.notify("is-outdated")
            self.notify("version-markup")
            self.notify("version-tooltip")

    @GObject.Property(type=str)
    def picture_url(self) -> str:
        return self._picture_url

    @picture_url.setter
    def picture_url(self, val: str) -> None:
        if self._picture_url != val:
            self._picture_url = val
            self.notify("picture-url")

    @GObject.Property(type=str, default="")
    def description(self) -> str:
        return self._description

    @description.setter
    def description(self, val: str) -> None:
        if self._description != val:
            self._description = val
            self.notify("description")

    @GObject.Property(type=str)
    def active_file_name(self) -> str:
        return self._active_file_name

    @active_file_name.setter
    def active_file_name(self, val: str) -> None:
        self._active_file_name = val
        changed = set(self._recalculate_cached_fields())
        for prop in (
            "active-file-name",
            "active-status",
            "active-version",
            "is-outdated",
            "version-markup",
            "version-tooltip",
        ):
            self.notify(prop)
            changed.discard(prop)
        for prop in changed:
            self.notify(prop)

    def update_file_status(self, file_name: str, new_status: str) -> None:
        """Update status for a specific file and recalculate cached fields."""
        old_status = None
        for f in self.files:
            if f.get("file_name") == file_name:
                old_status = f.get("status")
                f["status"] = new_status
        from dunamodmanager.core.models.enums import format_aggregate_mod_status

        self._status = format_aggregate_mod_status(self.files)
        changed = set(self._recalculate_cached_fields())
        # Only invalidate staging size cache if files were actually staged or unstaged on disk
        if (
            old_status == ModStatus.DOWNLOADED
            or new_status == ModStatus.DOWNLOADED
            or old_status is None
        ):
            self.invalidate_staging_cache()
            self.invalidate_file_tree_cache()
        for prop in ("status", "active-status"):
            self.notify(prop)
            changed.discard(prop)
        for prop in changed:
            self.notify(prop)

    # Fast O(1) properties referencing precomputed active file details
    @GObject.Property(type=str)
    def active_version(self) -> str:
        return self._active_version

    @GObject.Property(type=str)
    def active_upstream_version(self) -> str:
        return self._active_upstream_version

    @GObject.Property(type=str)
    def active_status(self) -> str:
        return self._active_status

    @GObject.Property(type=str)
    def active_download_date(self) -> str:
        return self._active_download_date

    @GObject.Property(type=str)
    def version_markup(self) -> str:
        return self._version_markup

    @GObject.Property(type=str)
    def version_tooltip(self) -> str:
        return self._version_tooltip

    @GObject.Property(type=bool, default=False)
    def needs_repair(self) -> bool:
        return self._needs_repair

    @needs_repair.setter
    def needs_repair(self, val: bool) -> None:
        if self._needs_repair != val:
            self._needs_repair = val
            if self._recalculate_status_sort_order():
                self.notify("status-sort-order")
            self.notify("needs-repair")

    @GObject.Property(type=bool, default=False)
    def has_conflict(self) -> bool:
        return self._has_conflict

    @has_conflict.setter
    def has_conflict(self, val: bool) -> None:
        new_val = bool(val)
        if self._has_conflict != new_val:
            self._has_conflict = new_val
            self.notify("has-conflict")
            self.notify("active-status")

    @GObject.Property(type=str, default="")
    def conflict_tooltip(self) -> str:
        return self._conflict_tooltip

    @conflict_tooltip.setter
    def conflict_tooltip(self, val: str) -> None:
        new_val = str(val)
        if self._conflict_tooltip != new_val:
            self._conflict_tooltip = new_val
            self.notify("conflict-tooltip")
            if self._has_conflict:
                self.notify("active-status")

    @GObject.Property(type=bool, default=False)
    def is_unavailable(self) -> bool:
        return self._is_unavailable

    @is_unavailable.setter
    def is_unavailable(self, val: bool) -> None:
        if self._is_unavailable != val:
            self._is_unavailable = val
            self.notify("is-unavailable")

    @property
    def is_enabled(self) -> bool:
        return self._active_status == ModStatus.ENABLED

    @property
    def is_active_tool(self) -> bool:
        return self._active_status == ModStatus.ACTIVE_TOOL

    @property
    def is_tool(self) -> bool:
        return (
            self.is_active_tool
            or any(f.get("status") == ModStatus.ACTIVE_TOOL for f in self.files)
            or any(bool(f.get("is_tool")) for f in self.files)
            or bool(getattr(self, "_is_tool", False))
        )

    @property
    def is_isolated_tool(self) -> bool:
        return (
            bool(getattr(self, "_is_isolated_tool", False))
            or any(bool(f.get("is_isolated_tool")) for f in self.files)
            or self.tool_strategy == "isolated"
        )

    @property
    def tool_strategy(self) -> str | None:
        return getattr(self, "_tool_strategy", None) or next(
            (f.get("tool_strategy") for f in self.files if f.get("tool_strategy")), None
        )

    @property
    def is_staged(self) -> bool:
        return self._active_status in (
            ModStatus.ENABLED,
            ModStatus.DISABLED,
            ModStatus.STAGED,
            ModStatus.ACTIVE_TOOL,
        )

    @property
    def is_disabled(self) -> bool:
        return self._active_status in (ModStatus.DISABLED, ModStatus.STAGED)
