"""Owned launch lifetime, distinct from URI dispatch and launcher wrapper exit."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from enum import StrEnum
from uuid import uuid4

from dunamodmanager.core.services.game_process_observer import GameProcessObserver

logger = logging.getLogger(__name__)


class GameLaunchState(StrEnum):
    PREPARING = "preparing"
    WAITING = "waiting_for_game"
    RUNNING = "running"
    EXITED = "exited"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DETACHED = "detached"


@dataclass(frozen=True)
class GameLaunchSnapshot:
    execution_id: str
    state: GameLaunchState
    error: str | None = None


class GameLaunchSession:
    """Serialize lifecycle decisions; cancellation detaches without killing a game."""

    def __init__(self, cancel_event: threading.Event | None = None) -> None:
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self._lock = threading.Lock()
        self._snapshot = GameLaunchSnapshot(str(uuid4()), GameLaunchState.PREPARING)
        self._exit_claimed = False
        self._dispatched = threading.Event()
        self._dispatch_time: float | None = None
        self.done = threading.Event()

    @property
    def snapshot(self) -> GameLaunchSnapshot:
        with self._lock:
            return self._snapshot

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            self.cancel()
            raise InterruptedError("Game launch cancelled")
        if self.done.is_set():
            raise RuntimeError(self.snapshot.error or "Game launch is no longer active")

    def cancel(self) -> None:
        self.cancel_event.set()
        self._set(GameLaunchState.CANCELLED, terminal=True)

    def _set(
        self, state: GameLaunchState, error: str | None = None, *, terminal: bool = False
    ) -> None:
        with self._lock:
            if self.done.is_set():
                return
            self._snapshot = GameLaunchSnapshot(self._snapshot.execution_id, state, error)
            if terminal:
                self.done.set()

    def fail(self, error: Exception) -> None:
        self._set(GameLaunchState.FAILED, str(error), terminal=True)

    def detach(self, reason: str) -> None:
        self._set(GameLaunchState.DETACHED, reason, terminal=True)

    def dispatched(self, *, direct: bool) -> None:
        with self._lock:
            if not self.done.is_set() and self._snapshot.state != GameLaunchState.RUNNING:
                self._snapshot = GameLaunchSnapshot(
                    self._snapshot.execution_id,
                    GameLaunchState.RUNNING if direct else GameLaunchState.WAITING,
                )
            self._dispatch_time = time.monotonic()
            self._dispatched.set()

    def exited(self, post_hooks: Callable[[], None], *, returncode: int | None = None) -> None:
        with self._lock:
            if self._exit_claimed or self.done.is_set() or self.cancel_event.is_set():
                return
            self._exit_claimed = True
        if returncode is not None and returncode != 0:
            self._set(
                GameLaunchState.FAILED,
                f"Game exited with non-zero status {returncode}",
                terminal=True,
            )
            return
        try:
            post_hooks()
        except InterruptedError, CancelledError:
            self.cancel()
        except Exception as error:
            logger.exception("Post-game preparation failed")
            self.fail(error)
        else:
            self._set(GameLaunchState.EXITED, terminal=True)

    def observe(
        self,
        observer: GameProcessObserver,
        post_hooks: Callable[[], None],
        *,
        start_timeout: float,
        interval: float = 0.1,
    ) -> None:
        """Arm before dispatch; retain a short game's exit until dispatch succeeds.

        Polling cannot certify a process that starts and exits entirely between
        scans. Such a launch fails its startup deadline instead of running hooks.
        """
        if observer.capture():
            raise RuntimeError("A matching game process was already running before launch")

        def watch() -> None:
            started = False
            try:
                while not self.done.is_set():
                    self.check_cancelled()
                    present = observer.capture()
                    if present:
                        started = True
                        self._set(GameLaunchState.RUNNING)
                    elif started:
                        while not self._dispatched.wait(interval):
                            if self.done.is_set() or self.cancel_event.is_set():
                                return
                        self.exited(post_hooks)
                        return
                    elif (
                        self._dispatch_time is not None
                        and time.monotonic() - self._dispatch_time >= start_timeout
                    ):
                        raise TimeoutError("Game process was not observed before startup deadline")
                    self.cancel_event.wait(interval)
            except InterruptedError:
                self.cancel()
            except Exception as error:
                logger.exception("Game lifetime observation failed")
                self.fail(error)

        threading.Thread(target=watch, daemon=True, name="game-lifetime").start()
