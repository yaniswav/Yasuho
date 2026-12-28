"""The help card of one command, as plain text blocks.

It needs only the command and the prefix to print, not the help menu.
"""

from __future__ import annotations

import types

import discord
from discord.ext import commands

from .arg_completion import _choices, _param_description, _unwrap_optional
from tools import permission_names
from tools.i18n import N_, _, ngettext

# A longer list of accepted words is left out of the card.
MAX_CHOICES = 12
# What discord.py puts where nothing was described.
_NOTHING = "\u2026"
# discord.py's own checks, whose refusal names the permissions they ask for.
_PERMISSION_CHECKS = ("has_permissions.", "has_guild_permissions.")

# The first lines of the commands that exist only as text. The others are collected
# from the slash tree (locales/command_strings.py). tests/cogs/test_help_card.py fails when
# a listed command is in neither.
_TEXT_ONLY = [
    N_("Ban many users at once by id, for raid cleanup."),
    N_("Show what a member is currently listening to on Spotify."),
    N_("Show how long the bot has been running."),
    N_("List the channel permissions a member currently has."),
    N_("List the channel permissions the bot currently has."),
    N_("Get an invite link to add the bot to your server."),
    N_("Give someone a hug."),
    N_("Send a random cat picture."),
    N_("Send a random dog picture."),
    N_("Send a random fox picture."),
    N_("Make Yasuho repeat your message."),
    N_("Make an emoji bigger."),
    N_("Convert text to ASCII art."),
    N_("Answer a yes/no question."),
    N_("Reverse your text."),
    N_("Rate anything you want, out of 100."),
    N_("Rate how hot a member is."),
    N_("Rate how gay a member is."),
    N_("Roll the slot machine."),
    N_("Play Rock Paper Scissors against Yasuho."),
    N_("Show unicode information about the given characters."),
    N_("Generate a random password and send it to you in DMs."),
]


def sentence(command) -> str:
    """The one sentence, in English, that says what the command does."""
    described = getattr(getattr(command, "app_command", None), "description", None)
    if isinstance(described, str) and described and described != _NOTHING:
        return described
    return command.short_doc


def summary(command) -> str:
    """:func:`sentence` in the current language."""
    text = sentence(command)
    # An empty text would translate to the header of the catalog.
    return _(text) if text else _("No description provided.")


def visible(cmds):
    """Non-hidden commands from ``cmds``, sorted by name."""
    return sorted((c for c in cmds if not c.hidden), key=lambda c: c.name)


def line(command, prefix) -> str:
    """The command in a list: how to type it, what it does, what it holds."""
    text = f"`{prefix}{command.qualified_name}` - {summary(command)}"
    count = len(visible(getattr(command, "commands", ())))
    if count:
        text += " ({})".format(
            ngettext("{n} subcommand", "{n} subcommands", count).format(n=count)
        )
    return text


def permissions(command) -> list[str]:
    """The permissions the checks of ``command`` ask the member for.

    With those of its groups that run first: a group with ``invoke_without_command``,
    as every hybrid one is, leaves its subcommands to their own checks.
    Each check is run for a member who has none: its refusal names them. The few
    limits checked inside a command (the DJ role, for example) are not seen.
    """
    nobody = types.SimpleNamespace(guild_permissions=discord.Permissions.none())
    ctx = types.SimpleNamespace(
        guild=True, author=nobody, permissions=nobody.guild_permissions
    )
    needed = []
    groups = [
        group for group in command.parents if not group.invoke_without_command
    ]
    for each in (*reversed(groups), command):
        for check in each.checks:
            if getattr(check, "__qualname__", "").startswith(_PERMISSION_CHECKS):
                try:
                    check(ctx)
                except commands.MissingPermissions as refusal:
                    needed += refusal.missing_permissions
    return list(dict.fromkeys(needed))


def _takes_several(param) -> bool:
    """True when the parameter reads as many words as it can."""
    return param.kind == param.VAR_POSITIONAL or isinstance(
        param.annotation, commands.Greedy
    )


def blocks(command, prefix) -> list[str]:
    """The card: title, sentence, how to type it, other names, needs, subcommands."""
    typed = f"{prefix}{command.qualified_name}"
    parts = [f"### `{typed}`", summary(command)]

    usage, arguments = [typed], []
    for name, param in command.clean_params.items():
        more = "..." if _takes_several(param) else ""
        usage.append(f"<{name}>{more}" if param.required else f"[{name}]{more}")
        described = _param_description(command, name, param)
        choices = _choices(command, name, _unwrap_optional(param.annotation))
        text = f"`{name}`"
        if described:
            text += f" - {_(described)}"
        if choices and len(choices) <= MAX_CHOICES:
            text += " ({})".format(", ".join(f"`{value}`" for _name, value in choices))
        if described or choices:
            arguments.append(text if param.required else f"{text} {_('(optional)')}")
        if param.kind == param.KEYWORD_ONLY:
            # It takes the rest of the line: what follows only exists on slash.
            break
    if len(usage) > 1:
        parts.append(
            "\n".join(
                [f"**{_('How to type it')}**", f"`{' '.join(usage)}`", *arguments]
            )
        )

    notes = []
    if command.aliases:
        parent = f"{command.full_parent_name} ".lstrip()
        names = ", ".join(f"`{prefix}{parent}{alias}`" for alias in command.aliases)
        notes.append(_("Also: {names}").format(names=names))
    needed = permissions(command)
    if needed:
        notes.append(
            _("Needs: {permissions}").format(permissions=permission_names.listed(needed))
        )
    if notes:
        parts.append("\n".join(notes))

    children = visible(getattr(command, "commands", ()))
    if children:
        parts.append(
            "\n".join([f"**{_('Subcommands')}**", *(line(c, prefix) for c in children)])
        )
    return parts
