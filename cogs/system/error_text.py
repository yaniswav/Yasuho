"""What to tell a member when a command refuses what they typed.

discord.py's own messages ("Converting to \"int\" failed for parameter \"count\".")
are English and written for developers. The sentences here say what was expected, in
the member's language. Shared by the error reply and the completion form.
"""

from __future__ import annotations

import datetime
import math
import re

from discord.ext import commands

from tools import permission_names
from tools.i18n import N_, _, ngettext
from tools.time import human_timedelta

_NOT_FOUND = (
    (commands.MemberNotFound, N_("I can't find the member {name} in this server.")),
    (commands.UserNotFound, N_("I can't find the user {name}.")),
    (commands.RoleNotFound, N_("I can't find the role {name}.")),
    (commands.ChannelNotFound, N_("I can't find the channel {name}.")),
    (commands.ThreadNotFound, N_("I can't find the thread {name}.")),
    (commands.MessageNotFound, N_("I can't find the message {name}.")),
    (commands.EmojiNotFound, N_("I can't find the emoji {name}.")),
    (commands.PartialEmojiConversionFailure, N_("{name} is not an emoji.")),
    (commands.BadColourArgument, N_("I don't know the colour {name}. Try `#5865F2`.")),
    (commands.BadBoolArgument, N_("Answer `yes` or `no`, not {name}.")),
)
_NUMBER = re.compile(r'Converting to "(int|float)" failed')
_UNREADABLE = re.compile(r"Failed to convert (.*) to\b", re.DOTALL)


def _quoted(text) -> str:
    text = " ".join(str(text).split()).replace("`", "'")
    return f"`{text if len(text) <= 40 else text[:37] + '...'}`"


def _range(error) -> str:
    low, high = error.minimum, error.maximum
    if isinstance(error.value, str):
        if low is None:
            return _("That text is too long: {max} characters at most.").format(max=high)
        if high is None:
            return _("That text is too short: {min} characters at least.").format(min=low)
        return _("That text must be {min} to {max} characters long.").format(
            min=low, max=high
        )
    if low is None:
        return _("Give me a number, {max} at most.").format(max=high)
    if high is None:
        return _("Give me a number, {min} at least.").format(min=low)
    return _("Give me a number from {min} to {max}.").format(min=low, max=high)


def refused_value(error) -> str:
    """One sentence about a value a command could not use."""
    if isinstance(error, commands.BadUnionArgument) and error.errors:
        # A command that also takes people who left must not ask for a member.
        found = [e for e in error.errors if isinstance(e, commands.UserNotFound)]
        return refused_value((found or error.errors)[0])
    if isinstance(error, commands.RangeError):
        return _range(error)
    if isinstance(error, commands.BadLiteralArgument):
        return _("Choose one of these: {choices}.").format(
            choices=", ".join(f"`{choice}`" for choice in error.literals)
        )
    for kind, sentence in _NOT_FOUND:
        if isinstance(error, kind):
            return _(sentence).format(name=_quoted(error.argument))
    text = " ".join(str(error).split())
    number = _NUMBER.match(text)
    if number:
        if number[1] == "int":
            return _("Give me a whole number, like `10`.")
        return _("Give me a number, like `1.5`.")
    unreadable = _UNREADABLE.match(text)
    if unreadable:
        return _("I can't use {value} here.").format(value=_quoted(unreadable[1]))
    # The bot's own converters already speak the member's language.
    if text and type(error) in (commands.BadArgument, commands.UserInputError):
        return text
    return _("That value isn't valid.")


def missing_permissions(error, command) -> str:
    """Which permissions are missing for ``command``: the member's, or the bot's."""
    missing = error.missing_permissions
    if isinstance(error, commands.BotMissingPermissions):
        text = ngettext(
            "I need the {permissions} permission for `{command}`. "
            "A server admin can give it to me.",
            "I need these permissions for `{command}`: {permissions}. "
            "A server admin can give them to me.",
            len(missing),
        )
    else:
        text = ngettext(
            "You need the {permissions} permission to use `{command}`.",
            "You need these permissions to use `{command}`: {permissions}.",
            len(missing),
        )
    return text.format(
        permissions=f"**{permission_names.listed(missing)}**", command=command
    )


def wait(seconds) -> str:
    """How long a cooldown lasts, in words and never "0 seconds"."""
    now = datetime.datetime.now(datetime.timezone.utc)
    until = now + datetime.timedelta(seconds=max(1, math.ceil(seconds)))
    return human_timedelta(until, source=now, accuracy=2, suffix=False)
