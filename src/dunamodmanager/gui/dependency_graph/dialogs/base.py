"""Shared owned-manager lifecycle and background-task mixin for dependency dialogs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from dunamodmanager.gui.utils.async_helpers import run_in_background


class OwnedManagerDialogMixin:
    """Manages optional owned ModManager lifecycle and inflight background tasks."""

    manager: Any
    _owns_manager: bool
    _closed: bool
    _generation: int
    _inflight_tasks: int
    _manager_closed: bool

    def _init_owned_manager(
        self,
        parent: Any,
        manager: Any | None,
        *,
        connect_close_request: bool = True,
        fallback_to_parent: bool = True,
    ) -> Any:
        if manager is None and fallback_to_parent:
            manager = getattr(parent, "manager", None)
        self._owns_manager = manager is None
        self._closed = False
        self._generation = 0
        self._inflight_tasks = 0
        self._manager_closed = False
        if manager is None:
            from dunamodmanager.core.manager import ModManager

            manager = ModManager()
        self.manager = manager
        if connect_close_request:
            self.connect("close-request", OwnedManagerDialogMixin._on_close_or_destroy)  # type: ignore[attr-defined]
        self.connect("destroy", OwnedManagerDialogMixin._on_close_or_destroy)  # type: ignore[attr-defined]
        return manager

    def _run_task(
        self,
        task: Callable[[], Any],
        on_success: Callable[[Any], None],
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._inflight_tasks += 1

        def _wrapped_success(result: Any) -> None:
            self._inflight_tasks = max(0, self._inflight_tasks - 1)
            try:
                on_success(result)
            finally:
                self._close_owned_manager_if_idle()

        def _wrapped_error(err: Exception) -> None:
            self._inflight_tasks = max(0, self._inflight_tasks - 1)
            try:
                if on_error is not None:
                    on_error(err)
            finally:
                self._close_owned_manager_if_idle()

        run_in_background(task, _wrapped_success, _wrapped_error)

    def _close_owned_manager_if_idle(self) -> None:
        if (
            self._owns_manager
            and self._closed
            and self._inflight_tasks == 0
            and not self._manager_closed
        ):
            self._manager_closed = True
            self.manager.close()

    def _cleanup(self, *_args: Any) -> bool:
        if not self._closed:
            self._closed = True
            self._generation += 1
        self._close_owned_manager_if_idle()
        return False

    def _on_close_or_destroy(self, *_args: Any) -> bool:
        return self._cleanup()

    def destroy(self) -> None:
        self._cleanup()
        super().destroy()  # type: ignore[misc]
