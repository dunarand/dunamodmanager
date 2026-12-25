"""In-process decoupled EventBus and domain event definitions."""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.process_execution import ProcessSnapshot

logger = logging.getLogger(__name__)


# Base Event
@dataclass(frozen=True)
class Event:
    """Base class for all domain events."""

    pass


# Domain Events
@dataclass(frozen=True)
class ToolProcessChanged(Event):
    game_id: str
    tool_id: str
    snapshot: ProcessSnapshot


@dataclass(frozen=True)
class ModStatusChanged(Event):
    game_id: str
    mod_uid: str
    old_status: str | ModStatus | None
    new_status: str | ModStatus


@dataclass(frozen=True)
class DependenciesUpdated(Event):
    game_id: str
    mod_uid: str | None = None


@dataclass(frozen=True)
class ProfileActivated(Event):
    game_id: str
    profile_id: str


@dataclass(frozen=True)
class GameSelected(Event):
    game_id: str


@dataclass(frozen=True)
class GamePluginsChanged(Event):
    domain_name: str | None = None
    removed: bool = False


@dataclass(frozen=True)
class LibraryRootsChanged(Event):
    """Configured download or staging roots changed; watchers should rebind."""


@dataclass(frozen=True)
class ModListUpdated(Event):
    game_id: str


@dataclass(frozen=True)
class DownloadCompleted(Event):
    game_domain: str
    mod_uid: str
    file_id: str
    file_name: str
    file_path: Path
    title: str = ""
    is_update: bool = False
    deferred_information: bool = False


@dataclass(frozen=True)
class DownloadQueueChanged(Event):
    """A job was queued or retried; idle download monitors may need to restart."""

    pass


@dataclass(frozen=True)
class NexusCredentialsChanged(Event):
    """Explicit account changes invalidate pending provider response ownership."""


@dataclass(frozen=True)
class NexusDownloadInfoUpdated(Event):
    game_id: str
    mod_uid: str
    metadata: bool
    requirements: bool


@dataclass(frozen=True)
class ActivityFeedUpdated(Event):
    game_id: str
    unread_count: int = 0
    dismissed_activity_uid: str | None = None


@dataclass(frozen=True)
class ModVersionSwitched(Event):
    game_id: str
    mod_uid: str
    title: str
    new_file_name: str
    previous_file_name: str | None
    status: str
    success: bool
    reason: str = ""
    recipe_drift: bool = False
    drift_reason: str = ""


@dataclass(frozen=True)
class GameCoverArtUpdated(Event):
    domain_name: str


@dataclass(frozen=True)
class DeployOrderUpdated(Event):
    game_id: str
    profile_id: str


E = TypeVar("E", bound=Event)
EventHandler = Callable[[Any], None]


@dataclass(eq=False)
class _Subscription:
    """Identity-tracked EventBus registration."""

    handler: EventHandler
    dispatch_to_ui: bool
    active: bool = True


class EventBus:
    """
    Thread-safe in-process Publish-Subscribe event bus.
    Supports direct execution and automatic GLib UI-thread dispatching if requested.
    """

    def __init__(self) -> None:
        self._subscribers: dict[type[Event], list[_Subscription]] = defaultdict(list)
        self._lock = threading.RLock()

    def subscribe(
        self,
        event_type: type[E],
        handler: Callable[[E], None],
        dispatch_to_ui: bool = False,
    ) -> Callable[[], None]:
        """
        Subscribe a handler function to an event type.
        If dispatch_to_ui is True, handler execution is scheduled via GLib.idle_add.
        Returns an unsubscribe function.
        """
        subscription = _Subscription(handler=handler, dispatch_to_ui=dispatch_to_ui)
        with self._lock:
            self._subscribers[event_type].append(subscription)

        def unsubscribe() -> None:
            self._unsubscribe_subscription(event_type, subscription)

        return unsubscribe

    def _unsubscribe_subscription(
        self, event_type: type[Event], subscription: _Subscription
    ) -> bool:
        """Deactivate and remove a single subscription token by identity."""
        with self._lock:
            subscription.active = False
            subscribers = self._subscribers.get(event_type)
            if not subscribers:
                return False
            for index, existing in enumerate(subscribers):
                if existing is subscription:
                    del subscribers[index]
                    return True
            return False

    def unsubscribe(self, event_type: type[E], handler: Callable[[E], None]) -> bool:
        """Deactivate and remove one matching handler registration."""
        with self._lock:
            subscribers = self._subscribers.get(event_type)
            if not subscribers:
                return False
            for index, existing in enumerate(subscribers):
                if existing.handler == handler:
                    existing.active = False
                    del subscribers[index]
                    return True
            return False

    def publish(self, event: Event) -> None:
        """Publish an event to all registered subscribers."""
        event_type = type(event)
        with self._lock:
            # Copy subscriber list to avoid modification during iteration
            subscriptions = list(self._subscribers.get(event_type, []))

        for subscription in subscriptions:
            if subscription.dispatch_to_ui:
                with self._lock:
                    if not subscription.active:
                        continue
                self._dispatch_ui(subscription, event)
            else:
                self._invoke_subscription(subscription, event)

    def _invoke_subscription(self, subscription: _Subscription, event: Event) -> bool:
        with self._lock:
            if not subscription.active:
                return False
            subscribers = self._subscribers.get(type(event))
            if not subscribers or not any(sub is subscription for sub in subscribers):
                return False
            handler = subscription.handler
        return self._invoke_handler(handler, event)

    def _invoke_handler(self, handler: EventHandler, event: Event) -> bool:
        try:
            handler(event)
        except Exception as e:
            logger.error(
                "Error handling event %s in %s: %s",
                type(event).__name__,
                handler,
                e,
                exc_info=True,
            )
        return False

    def _dispatch_ui(self, subscription: _Subscription, event: Event) -> None:
        try:
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import (
                GLib,  # type: ignore[import-untyped, unused-ignore, reportAttributeAccessIssue]
            )

            GLib.idle_add(self._invoke_subscription, subscription, event)
        except (ImportError, ValueError, AttributeError) as e:
            logger.debug("GLib unavailable or dispatch failed, invoking handler directly: %s", e)
            self._invoke_subscription(subscription, event)

    def clear(self) -> None:
        """Clear all registered event subscribers."""
        with self._lock:
            for subs in self._subscribers.values():
                for sub in subs:
                    sub.active = False
            self._subscribers.clear()


# Global EventBus instance
event_bus = EventBus()
