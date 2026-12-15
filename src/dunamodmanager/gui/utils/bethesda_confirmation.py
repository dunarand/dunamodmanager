"""Bethesda deployment warnings with no locks held during user interaction."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import CancelledError
from itertools import islice
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.services.bethesda.models import LoadOrderValidationReport

logger = logging.getLogger(__name__)


class BethesdaDependencyConfirmationError(Exception):
    """Return a completed validation report after the tentative batch rolls back."""

    def __init__(self, report: LoadOrderValidationReport) -> None:
        super().__init__("Load order dependencies need confirmation")
        self.report = report


def _dependency_issues(report: LoadOrderValidationReport) -> frozenset[tuple[str, str, str]]:
    return frozenset(
        (kind, parent.casefold(), required.casefold())
        for kind, mapping in (
            ("missing", report.missing_masters),
            ("disabled", report.disabled_masters),
            ("order", report.out_of_order_masters),
        )
        for parent, requirements in mapping.items()
        for required in requirements
    )


class BethesdaDependencyConfirmation:
    """Confirm only the dependency issues reported by this enable operation.

    A worker requests a warning by raising before publication. Its transaction
    rolls back before the main loop presents the dialog. A retry validates the
    final state again and asks anew if previously unapproved issues appear.
    """

    def __init__(
        self,
        parent: Gtk.Widget,
        is_current: Callable[[], bool],
        cancel_token: threading.Event,
        policy: str,
    ) -> None:
        self._parent = parent
        self._is_current = is_current
        self._cancel_token = cancel_token
        self._policy = policy
        self._approved: frozenset[tuple[str, str, str]] = frozenset()
        self._pending: frozenset[tuple[str, str, str]] = frozenset()
        self._disposed = False
        self._dialog: Adw.AlertDialog | None = None
        self._response_id = 0
        self._proceed: Callable[[], None] | None = None
        self._cancel: Callable[[], None] | None = None

    def confirm(self, report: LoadOrderValidationReport) -> bool:
        """Called by a worker only for the final batch's dependency errors."""
        if self._cancel_token.is_set() or self._disposed:
            raise CancelledError()
        if self._policy == "off":
            return True
        if self._policy != "strict" and _dependency_issues(report).issubset(self._approved):
            return True
        raise BethesdaDependencyConfirmationError(report)

    def present(
        self,
        report: LoadOrderValidationReport,
        on_proceed: Callable[[], None],
        on_cancel: Callable[[], None],
    ) -> None:
        """Present on the main loop, after the worker has released its transaction."""
        self._proceed, self._cancel = on_proceed, on_cancel
        self._pending = _dependency_issues(report)
        try:
            self._show_dialog(report)
        except Exception:
            logger.exception("Could not present the load order dependency warning")
            self.cancel()

    def _show_dialog(self, report: LoadOrderValidationReport) -> None:
        if self._disposed or self._cancel_token.is_set() or not self._is_current():
            self.cancel()
            return

        groups = (
            (report.missing_masters, "dep_missing"),
            (report.disabled_masters, "dep_disabled"),
            (report.out_of_order_masters, "bethesda_dep_out_of_order"),
        )
        total = sum(len(required) for mapping, _ in groups for required in mapping.values())
        issues = (
            (parent, required, key)
            for mapping, key in groups
            for parent, requirements in mapping.items()
            for required in requirements
        )
        prefix = "ui.controllers.mod_actions.lifecycle.dialogs."
        lines = []
        for parent, required, key in islice(issues, 5):
            if key == "dep_missing":
                line = translate(
                    "ui.controllers.mod_actions.lifecycle.dialogs.dep_missing",
                    parent=parent,
                    req=required,
                )
            elif key == "dep_disabled":
                line = translate(
                    "ui.controllers.mod_actions.lifecycle.dialogs.dep_disabled",
                    parent=parent,
                    req=required,
                )
            else:
                line = translate(
                    "ui.controllers.mod_actions.lifecycle.dialogs.bethesda_dep_out_of_order",
                    parent=parent,
                    req=required,
                )
            lines.append(line)
        if total > 5:
            lines.append(translate_plural(prefix + "more_issues", total - 5))

        strict = self._policy == "strict"
        body = (
            translate(
                "ui.controllers.mod_actions.lifecycle.dialogs.bethesda_deps_strict_body",
                issues="\n".join(lines),
            )
            if strict
            else translate(
                "ui.controllers.mod_actions.lifecycle.dialogs.bethesda_deps_warn_body",
                issues="\n".join(lines),
            )
        )
        dialog = Adw.AlertDialog.new(
            translate("ui.controllers.mod_actions.lifecycle.dialogs.bethesda_deps_heading"),
            body,
        )
        dialog.set_body_use_markup(False)
        dialog.add_response(
            "cancel", translate("ui.common.close" if strict else "ui.common.cancel")
        )
        if not strict:
            dialog.add_response("proceed", translate(prefix + "buttons.deploy_anyway"))
            dialog.set_response_appearance("proceed", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        self._dialog = dialog
        self._response_id = dialog.connect("response", self._on_response)
        dialog.present(self._parent)

    def _on_response(self, _dialog: Adw.AlertDialog, response: str) -> None:
        allowed = (
            response == "proceed"
            and self._policy != "strict"
            and not self._cancel_token.is_set()
            and self._is_current()
        )
        if not allowed:
            self.cancel()
            return
        self._approved = self._approved.union(self._pending)
        proceed = self._proceed
        self._proceed = self._cancel = None
        self._close_dialog()
        if proceed is not None:
            proceed()

    def _close_dialog(self) -> None:
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            if self._response_id:
                dialog.disconnect(self._response_id)
                self._response_id = 0
            dialog.close()

    def dispose(self) -> None:
        """Release the completed operation without cancelling an accepted batch."""
        self._disposed = True
        self._proceed = self._cancel = None
        self._close_dialog()

    def cancel(self) -> None:
        """Cancel on the main loop when the dialog or its controller is closed."""
        self._cancel_token.set()
        cancel = self._cancel
        self.dispose()
        if cancel is not None:
            cancel()
