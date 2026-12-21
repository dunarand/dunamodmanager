"""Memory-only metadata readiness indicator with mapped-widget timer ownership."""

import weakref
from collections.abc import Callable
from typing import Any

from gi.repository import GLib, Gtk

from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate


class PendingMetadataLabel(Gtk.Label):
    def __init__(self, get_queue: Callable[[], Any], lifecycle_owner: Gtk.Widget) -> None:
        super().__init__(label=translate("ui.downloads.fetch_queue.metadata_pending"), wrap=True)
        self._get_queue = get_queue
        self._identity: tuple[str, str] | None = None
        self._source_id = 0
        self._closed = False
        self._owner_ref = weakref.ref(lifecycle_owner)
        self.add_css_class("dim-label")
        self.set_visible(False)
        self._owner_handlers: tuple[int, ...] = (
            lifecycle_owner.connect("map", self._on_map),
            lifecycle_owner.connect("unmap", self._on_unmap),
        )
        self.connect("destroy", self._on_destroy)
        if lifecycle_owner.get_mapped():
            self._on_map()

    def bind_item(self, game: str, mod_uid: str | None) -> None:
        self._identity = (get_game_domain(game), mod_uid) if mod_uid else None
        self.refresh()

    def refresh(self) -> None:
        if self._closed:
            return
        queue = self._get_queue()
        pending = bool(
            queue is not None
            and self._identity is not None
            and "metadata" in queue.portions(*self._identity)
        )
        self.set_visible(pending)

    def _on_map(self, *_args: Any) -> None:
        if self._closed or self._source_id:
            return
        ref = weakref.ref(self)

        def tick() -> bool:
            label = ref()
            if label is None or label._closed:
                return False
            label.refresh()
            return label._source_id != 0

        self._source_id = GLib.timeout_add_seconds(1, tick)

    def _on_unmap(self, *_args: Any) -> None:
        source_id = getattr(self, "_source_id", 0)
        if source_id:
            GLib.source_remove(source_id)
            self._source_id = 0

    def _on_destroy(self, *_args: Any) -> None:
        self.close()

    def close(self) -> None:
        """Release the timer when its owning pane is cleaned up while still mapped."""
        self._closed = True
        self._on_unmap()
        owner_ref = getattr(self, "_owner_ref", None)
        owner = owner_ref() if owner_ref is not None else None
        if owner is not None:
            for handler in getattr(self, "_owner_handlers", ()):
                if owner.handler_is_connected(handler):
                    owner.disconnect(handler)
        self._owner_handlers = ()
        self._identity = None
        self._get_queue = lambda: None
