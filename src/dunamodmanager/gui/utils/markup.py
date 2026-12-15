"""Utilities for safely building Pango markup strings and plain Libadwaita rows."""

from typing import TYPE_CHECKING, Any

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib

if TYPE_CHECKING:
    import gi

    gi.require_version("Adw", "1")
    from gi.repository import Adw

from dunamodmanager.core.i18n.markup import sanitize_display_text


def safe_markup_escape(val: Any) -> str:
    """Safely converts any value to string and escapes Pango/XML markup entities."""
    if val is None:
        return ""
    return GLib.markup_escape_text(sanitize_display_text(val))


def safe_markup(template: str, **kwargs: Any) -> str:
    """Safely interpolates keyword arguments into a Pango markup template string
    by escaping each keyword argument with GLib.markup_escape_text.

    Defensively replaces HTML <code> and </code> tags with Pango <tt> and </tt>
    tags to prevent Pango markup parsing errors and blank rendered labels.

    Example:
        safe_markup("<small>↳ Resolved: <tt>{path}</tt> ({status})</small>",
                    path="/home/user/Games & Mods", status="Found")
        # Output: "<small>↳ Resolved: <tt>/home/user/Games &amp; Mods</tt> (Found)</small>"
    """
    sanitized_template = template.replace("<code>", "<tt>").replace("</code>", "</tt>")
    escaped = {k: safe_markup_escape(v) for k, v in kwargs.items()}
    return sanitized_template.format(**escaped)


def make_plain_preferences_group(
    title: str = "",
    description: str = "",
) -> "Adw.PreferencesGroup":
    """Creates an Adw.PreferencesGroup with escaped plain-text title and description.

    Libadwaita parses Pango markup on PreferencesGroup titles and descriptions
    without exposing a plain-text toggle, so plain text containing `&`, `<`, or
    `>` must be escaped before assignment.
    """
    import gi

    gi.require_version("Adw", "1")
    from gi.repository import Adw

    group = Adw.PreferencesGroup()
    if title:
        group.set_title(safe_markup_escape(title))
    if description:
        group.set_description(safe_markup_escape(description))
    return group


def make_plain_action_row(
    title: str = "",
    subtitle: str = "",
    *,
    icon_name: str | None = None,
) -> "Adw.ActionRow":
    """Creates an Adw.ActionRow with markup parsing disabled (`use_markup=False`).

    Allows raw dynamic strings containing `&`, `<`, and `>` (e.g. mod titles,
    user search queries, filesystem paths) to render safely and naturally
    without XML entity escapes or Pango parsing crashes.
    """
    import gi

    gi.require_version("Adw", "1")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Adw, Gtk

    row = Adw.ActionRow()
    row.set_use_markup(False)
    if title:
        row.set_title(sanitize_display_text(title))
    if subtitle:
        row.set_subtitle(sanitize_display_text(subtitle))
    if icon_name:
        row.add_prefix(Gtk.Image.new_from_icon_name(icon_name))
    return row


def make_plain_toast(title: Any, *, timeout: int | None = None) -> "Adw.Toast":
    """Creates an Adw.Toast with Pango markup parsing disabled (`use_markup=False`)."""
    import gi

    gi.require_version("Adw", "1")
    from gi.repository import Adw

    toast = Adw.Toast.new(sanitize_display_text(title))
    toast.set_use_markup(False)
    if timeout is not None:
        toast.set_timeout(timeout)
    return toast


__all__ = [
    "make_plain_action_row",
    "make_plain_preferences_group",
    "make_plain_toast",
    "safe_markup",
    "safe_markup_escape",
    "sanitize_display_text",
]
