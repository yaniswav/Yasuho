"""Discord's permissions, named the way its own settings pages name them."""

from __future__ import annotations

from tools.i18n import N_, _

_NAMES = {
    "ban_members": N_("Ban Members"),
    "create_private_threads": N_("Create Private Threads"),
    "embed_links": N_("Embed Links"),
    "kick_members": N_("Kick Members"),
    "manage_channels": N_("Manage Channels"),
    "manage_guild": N_("Manage Server"),
    "manage_messages": N_("Manage Messages"),
    "manage_roles": N_("Manage Roles"),
    "manage_threads": N_("Manage Threads"),
    "moderate_members": N_("Timeout Members"),
    "move_members": N_("Move Members"),
    "read_message_history": N_("Read Message History"),
    "send_messages": N_("Send Messages"),
    "send_messages_in_threads": N_("Send Messages in Threads"),
    "view_channel": N_("View Channel"),
}


def name(permission: str) -> str:
    """``Manage Server`` for "manage_guild", in the current language."""
    known = _NAMES.get(permission)
    return _(known) if known else permission.replace("_", " ").title()


def listed(permissions) -> str:
    """The names of ``permissions``, comma separated."""
    return ", ".join(name(permission) for permission in permissions)
