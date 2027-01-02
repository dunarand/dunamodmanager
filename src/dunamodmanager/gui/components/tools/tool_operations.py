"""Immutable tool transfers and view-owned process feedback."""

from __future__ import annotations

import json
import weakref
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from dunamodmanager.core.events import ToolProcessChanged, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.models.process_execution import ProcessSnapshot, ProcessState
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.gui.utils.async_helpers import run_in_background


@dataclass(frozen=True)
class ToolData:
    """An operation-owned value that cannot mutate a form or repository record."""

    payload: str

    @classmethod
    def from_tool(cls, tool: Tool) -> ToolData:
        return cls(json.dumps(asdict(tool)))

    def to_tool(self) -> Tool:
        values = json.loads(self.payload)
        values["runner_type"] = ToolRunnerType(values["runner_type"])
        values["deployment_strategy"] = ToolDeploymentStrategy(values["deployment_strategy"])
        return Tool(**values)


class ToolLaunchFeedback:
    """Observe one view's launch attempt without retaining it after invalidation."""

    def __init__(
        self,
        manager: Any,
        on_feedback: Callable[[str], None],
        on_busy: Callable[[bool], None],
    ) -> None:
        self.manager: Any = manager
        self.on_feedback: Callable[[str], None] = on_feedback
        self.on_busy: Callable[[bool], None] = on_busy
        self._generation = 0
        self._unsubscribe: Callable[[], None] | None = None
        self._disposed = False

    def invalidate(self) -> None:
        self._generation += 1
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if callable(self.on_busy):
            self.on_busy(False)

    def dispose(self) -> None:
        self.invalidate()
        self._disposed = True
        self.manager = None
        self.on_feedback = None  # type: ignore[assignment]
        self.on_busy = None  # type: ignore[assignment]

    def launch(self, tool: Tool, *, override: bool = False) -> None:
        if self._disposed:
            return
        self.invalidate()
        generation = self._generation
        manager = self.manager
        data = ToolData.from_tool(tool)
        game_id, tool_id, name = tool.game_id, tool.tool_id, tool.name
        owner = weakref.ref(self)
        accepted_pid: int | None = None
        execution_id: str | None = None
        pending: dict[str, ProcessSnapshot] = {}
        terminal = False
        self.on_busy(True)
        self.on_feedback(translate("ui.tool_config.process_dispatched", name=name))

        def current() -> ToolLaunchFeedback | None:
            view = owner()
            if view is None or view._disposed or view._generation != generation:
                return None
            return view

        def render(snapshot: ProcessSnapshot) -> None:
            nonlocal terminal
            view = current()
            if view is None or terminal:
                return
            if snapshot.state == ProcessState.FAILED:
                message = translate(
                    "ui.tool_config.process_failed",
                    name=name,
                    error=snapshot.error or snapshot.returncode,
                )
            elif snapshot.state == ProcessState.EXITED:
                key = (
                    "ui.tool_config.process_wrapper_exited"
                    if snapshot.tracking_scope == "proton_wrapper"
                    else "ui.tool_config.process_exited"
                )
                message = translate(key, name=name, code=snapshot.returncode)
            elif snapshot.state == ProcessState.RUNNING:
                message = translate("ui.tool_config.process_running", name=name, pid=snapshot.pid)
            else:
                message = translate("ui.tool_config.process_dispatched", name=name)
            view.on_feedback(message)
            if snapshot.state in (ProcessState.FAILED, ProcessState.EXITED):
                terminal = True
                view.on_busy(False)
                if view._unsubscribe is not None:
                    view._unsubscribe()
                    view._unsubscribe = None

        def on_event(event: ToolProcessChanged) -> None:
            nonlocal execution_id
            if current() is None or event.game_id != game_id or event.tool_id != tool_id:
                return
            snapshot = event.snapshot
            if accepted_pid is None:
                pending[snapshot.execution_id] = snapshot
            else:
                if execution_id is None and snapshot.pid == accepted_pid:
                    execution_id = snapshot.execution_id
                if snapshot.execution_id == execution_id:
                    render(snapshot)

        self._unsubscribe = event_bus.subscribe(ToolProcessChanged, on_event, dispatch_to_ui=True)

        def task() -> tuple[int, ProcessSnapshot | None]:
            if override:
                process = manager.launch_tool(game_id, tool_id, tool_override=data.to_tool())
            else:
                process = manager.launch_tool(game_id, tool_id)
            snapshot = manager.tool_runner_service.get_process_state(game_id, tool_id)
            return process.pid, snapshot

        def success(result: tuple[int, ProcessSnapshot | None]) -> None:
            nonlocal accepted_pid, execution_id
            view = current()
            if view is None:
                return
            accepted_pid, snapshot = result
            if snapshot is not None and snapshot.pid == accepted_pid:
                execution_id = snapshot.execution_id
                render(pending.get(execution_id, snapshot))
            else:
                # A different caller may already have started another completed run.
                for candidate in pending.values():
                    if candidate.pid == accepted_pid:
                        execution_id = candidate.execution_id
                        render(candidate)
                        break
            pending.clear()

        def error(exc: Exception) -> None:
            view = current()
            if view is None:
                return
            view.on_feedback(translate("ui.tool_config.process_failed", name=name, error=str(exc)))
            view.invalidate()

        run_in_background(task, on_success=success, on_error=error)
