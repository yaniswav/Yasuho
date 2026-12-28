"""Interactive completion for commands used with missing or invalid arguments.

When a prefix command is invoked with a missing required argument, instead of
only printing a usage line we send a short prompt with a **Complete** button.
The button opens one modal form with a labelled field per parameter: member /
role / channel arguments become select menus, a user (who may not be in the
server, e.g. to ban by id) a member menu plus an id box, a yes/no or
fixed-choice argument (Literal, Enum, slash choices) a menu of its options,
and every other argument (free text, numbers, durations, ...) a text box
hinting at what it expects. A modal holds at most five components, so a longer
command is collected over several pages (the button then reads **Continue**).

Each typed value is checked with the command's own converter when its page is
submitted: a value that would not convert (a word for a number, an unknown
user id, a malformed duration) keeps the prompt open, flags that field with the
converter's short message and keeps everything typed so far. Once everything is
filled the original command is rebuilt as a normal command line and
re-invoked, so every existing converter and permission check runs exactly as
it would have.

An argument that does not convert (``?ban @unknwn spam``) opens the same form
straight on that flagged field, with the rest of the line kept. discord.py
stops parsing there, so what follows the bad argument is read from the live
``ctx.view`` with the library's own rules (:func:`_recover`). Whatever was
typed must show in the form, or the form does not open: a command can never run
without an argument its author wrote.

The flow is best-effort: :func:`start` returns False
whenever it cannot help (hidden owner commands, unknown parameter shapes, a DM
with no guild for the entity menus, ...) and the caller falls back to the
classic usage message. It can never make a command less usable than before.
"""

from __future__ import annotations

import datetime
import enum
import logging
import typing

import discord
from discord import app_commands
from discord.ext import commands
from discord.ext.commands.view import StringView

from .error_text import refused_value
from tools import interactions
from tools.formats import random_colour
from tools.i18n import _
from tools.views import AuthorView, LocaleModal

log = logging.getLogger(__name__)

# Select kinds that need a guild to populate, so they are skipped in DMs.
_GUILD_SELECT_KINDS = frozenset({"member", "role", "channel"})
# Discord caps a modal at five top-level components (one Label per field), so
# longer commands are split into pages of this size.
_PAGE_SIZE = 5
# One embed field per parameter, and an embed holds at most 25.
_MAX_FIELDS = 25
# A select menu offers at most 25 options; a longer choice list stays a text box.
_MAX_OPTIONS = 25

# The most text Discord accepts in one modal text box.
_MAX_TEXT = 4000

# What a converter raises for a value it refuses. BadLiteralArgument is not a
# BadArgument subclass.
_BAD_ARGUMENT = (
    commands.BadArgument,
    commands.BadUnionArgument,
    commands.BadLiteralArgument,
)

# Message ids whose completion is already running, so a rebuilt command that
# somehow still misses an argument cannot loop back into a brand new form.
_inflight: typing.Set[int] = set()


def _remember(message_id: int) -> None:
    """Track a message id, clearing the set if it grows unreasonably large."""
    if len(_inflight) > 500:
        _inflight.clear()
    _inflight.add(message_id)


class UsageCounter:
    """Named in-memory counters for the periodic LOAD line (cogs.system.health).

    Counts only: never a command name, an argument or anything typed. Lifetime
    of the process, reset on restart, like the health cog's gateway counters.
    """

    def __init__(self, *names):
        self._counts = dict.fromkeys(names, 0)

    def bump(self, name: str) -> None:
        self._counts[name] += 1

    def stats(self) -> dict:
        return dict(self._counts)


# opened: prompt sent; run: command re-invoked (fixed: of those, after a value
# was flagged by its converter and corrected); fallback: the member was left to
# type the command (form refused, or a value that cannot be typed back).
counters = UsageCounter("opened", "run", "cancelled", "timed_out", "fixed", "fallback")


class _UnrepresentableValue(Exception):
    """A collected value cannot be re-encoded as a safe command-line token."""

    def __init__(self, field):
        super().__init__(field.name)
        self.field = field


class _Field:
    """One command parameter we may need to collect interactively."""

    __slots__ = (
        "name", "kind", "required", "consume_rest", "channel_types",
        "optional_annotation", "description", "annotation", "choices", "forced",
    )

    def __init__(
        self, name, kind, required, consume_rest, channel_types,
        optional_annotation=False, description=None, annotation=None,
        choices=None,
    ):
        self.name = name
        self.kind = kind
        self.required = required
        self.consume_rest = consume_rest
        self.channel_types = channel_types
        self.optional_annotation = optional_annotation
        # The parameter's own description as an untranslated msgid (or None);
        # it is translated when the form is drawn, in the clicker's locale.
        self.description = description
        # The annotation with Optional unwrapped, for the text-box hints.
        self.annotation = annotation
        # (label msgid, value) pairs for a "choice" field.
        self.choices = choices
        # Optional to the command, required only so the line can be rebuilt.
        self.forced = False


# --- parameter inspection -------------------------------------------------


def _unwrap_optional(annotation):
    """Return X for Optional[X]/Union[X, None]; otherwise the annotation as-is."""
    origin = typing.get_origin(annotation)
    if origin is typing.Union:
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _is_optional_annotation(annotation) -> bool:
    """True for a typing.Optional[X] / Union[X, None] annotation.

    discord.py backtracks (view.undo) on a failed conversion for these, so an
    Optional positional argument is safe to omit from a rebuilt command line; a
    bare ``= None`` default is not.
    """
    return (
        typing.get_origin(annotation) is typing.Union
        and type(None) in typing.get_args(annotation)
    )


def _picker_types(annotation):
    """The channel types a Transformer shows in Discord's channel picker, or None.

    A converter that is also a Transformer of type ``channel`` (/move's room)
    gets a channel menu in the form too, not a text box.
    """
    if isinstance(annotation, type) and issubclass(annotation, app_commands.Transformer):
        annotation = annotation()
    if (
        isinstance(annotation, app_commands.Transformer)
        and annotation.type is discord.AppCommandOptionType.channel
    ):
        return list(annotation.channel_types)
    return None


def _categorize(param) -> str:
    """Map a command parameter to one of our field kinds."""
    ann = _unwrap_optional(param.annotation)

    # Cogs do not use 'from __future__ import annotations', but stay safe if a
    # string annotation ever shows up by matching on the trailing type name.
    if isinstance(ann, str):
        head = ann.split("[", 1)[0].strip()
        tail = head.rsplit(".", 1)[-1]
        if tail == "Member":
            return "member"
        if tail == "Role":
            return "role"
        if tail in (
            "TextChannel", "VoiceChannel", "CategoryChannel", "StageChannel",
            "ForumChannel", "GuildChannel", "Thread",
        ):
            return "channel"
        if tail == "bool":
            return "bool"
        return "text"

    if ann is discord.Member:
        return "member"
    if ann is discord.Role:
        return "role"
    if _union_args(ann) and all(_is_channel_type(a) for a in _union_args(ann)):
        return "channel"
    if _is_channel_type(ann) or _picker_types(ann) is not None:
        return "channel"
    if ann is bool:
        return "bool"
    if ann is discord.Attachment:
        # Read from the message's attachments, never from a text token.
        return "attachment"
    if ann is discord.User or discord.User in _union_args(ann):
        # A member picker plus a text box for an id: a UserSelect only lists
        # the server's members, and a ban or an unban by id must reach anybody.
        return "user"
    # str, int, float, custom converters (durations, Range, clean_content,
    # Message, ...) all round-trip through a text box.
    return "text"


def _union_args(annotation):
    """The non-None members of a typing.Union annotation, else an empty tuple."""
    if typing.get_origin(annotation) is typing.Union:
        return tuple(a for a in typing.get_args(annotation) if a is not type(None))
    return ()


def _is_channel_type(annotation) -> bool:
    try:
        return isinstance(annotation, type) and issubclass(
            annotation, (discord.abc.GuildChannel, discord.Thread)
        )
    except TypeError:
        return False


def _channel_types(param):
    """Channel types to filter a ChannelSelect, or None for "any channel"."""
    ann = _unwrap_optional(param.annotation)
    picker = _picker_types(ann)
    if picker is not None:
        return picker or None
    mapping = {
        discord.TextChannel: [discord.ChannelType.text, discord.ChannelType.news],
        discord.VoiceChannel: [discord.ChannelType.voice],
        discord.StageChannel: [discord.ChannelType.stage_voice],
        discord.CategoryChannel: [discord.ChannelType.category],
        discord.ForumChannel: [discord.ChannelType.forum],
        discord.Thread: [
            discord.ChannelType.public_thread,
            discord.ChannelType.private_thread,
        ],
    }
    if isinstance(ann, type):
        return mapping.get(ann)
    if _union_args(ann):
        # Union[TextChannel, Thread] and friends: offer every member's types,
        # or any channel at all if one of them is not narrowed (GuildChannel).
        merged = []
        for arg in _union_args(ann):
            kinds = mapping.get(arg)
            if kinds is None:
                return None
            merged.extend(k for k in kinds if k not in merged)
        return merged
    return None


def _slash_parameter(command, name):
    """The slash option called ``name``, or None.

    A slash group takes no option: those of a group that also runs by itself are on
    its fallback subcommand.
    """
    for side in ("_fallback_command", "app_command"):
        get_parameter = getattr(getattr(command, side, None), "get_parameter", None)
        if get_parameter is not None:
            return get_parameter(name)
    return None


def _choices(command, name, annotation):
    """(label, value) options for a fixed-choice parameter, or None.

    A hybrid command's slash side already lists them (app_commands.choices,
    or the ones discord.py derives from Literal / Enum); a prefix-only command
    is read from its Literal or Enum annotation. The value is what the prefix
    converter expects to read back.
    """
    app_param = _slash_parameter(command, name)
    if app_param is not None and app_param.choices:
        return [(choice.name, str(choice.value)) for choice in app_param.choices]
    if typing.get_origin(annotation) is typing.Literal:
        return [(str(v), str(v)) for v in typing.get_args(annotation)]
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return [(member.name, str(member.value)) for member in annotation]
    return None


def _is_duration(annotation) -> bool:
    """True for the time converters (ShortTime, FutureTime, UserFriendlyTime...)."""
    name = annotation.__name__ if isinstance(annotation, type) else type(annotation).__name__
    return "Time" in name


def _hint(field):
    """A short, translated description of what a text box expects, or None."""
    ann = field.annotation
    if isinstance(ann, commands.Range) and ann.annotation in (int, float):
        if ann.min is not None and ann.max is not None:
            return _("A number from {min} to {max}").format(min=ann.min, max=ann.max)
        if ann.min is not None:
            return _("A number, at least {min}").format(min=ann.min)
        return _("A number, at most {max}").format(max=ann.max)
    if ann is int:
        return _("A whole number")
    if ann is float:
        return _("A number")
    if ann is discord.User or discord.User in _union_args(ann):
        return _("A user ID or @mention")
    if _is_duration(ann):
        return _("A duration, e.g. 10m, 2h, 1d")
    return None


def _param_description(command, name, param):
    """The parameter's description as written in the code, or None.

    A hybrid command's slash side carries the ``app_commands.describe`` text
    (the same msgid the tree translator localises), a plain prefix command may
    carry ``commands.parameter(description=...)``. ``'\u2026'`` is discord.py's
    placeholder for "nothing described".
    """
    text = getattr(_slash_parameter(command, name), "description", None)
    if isinstance(text, str) and text.strip() and text != "\u2026":
        return text
    text = getattr(param, "description", None)
    if isinstance(text, str) and text.strip():
        return text
    return None


def _build_fields(command):
    """Build the ordered list of fields for a command's parameters."""
    fields = []
    for name, param in command.clean_params.items():
        kind = _categorize(param)
        ctypes = _channel_types(param) if kind == "channel" else None
        consume_rest = param.kind == param.KEYWORD_ONLY
        annotation = _unwrap_optional(param.annotation)
        choices = _choices(command, name, annotation) if kind == "text" else None
        if choices and len(choices) <= _MAX_OPTIONS:
            kind = "choice"
        else:
            choices = None
        fields.append(
            _Field(
                name=name,
                kind=kind,
                required=param.required,
                consume_rest=consume_rest,
                channel_types=ctypes,
                optional_annotation=_is_optional_annotation(param.annotation),
                description=_param_description(command, name, param),
                annotation=annotation,
                choices=choices,
            )
        )
        if consume_rest:
            # discord.py stops parsing at the first keyword-only ("rest")
            # parameter, so anything after it can never come from a prefix
            # line: a token rendered for it would just land inside the rest.
            break
    # A positional field with a bare (non-Optional) default that is followed by
    # another field cannot be safely skipped: discord.py will not backtrack on a
    # failed conversion, so its slot would swallow a later token and corrupt the
    # rebuilt line. Force it to be filled in the form. True typing.Optional
    # positionals DO backtrack, so they stay skippable.
    for index, field in enumerate(fields):
        if (
            not field.required
            and not field.consume_rest
            and not field.optional_annotation
            and index < len(fields) - 1
        ):
            field.required = field.forced = True
    return fields


def _plain_converter(converter):
    """The converter to pre-check a typed value with, or None to skip it.

    ``None`` is dropped from a Union: for Optional[X] discord.py backtracks on a
    failure (``ctx.view.undo()``) and hands the token to the next parameter,
    which is exactly the silent shift a filled-in field must not cause. Greedy
    reads several tokens from the live message view and a string annotation
    cannot run, so neither is pre-checked; the real invocation still converts
    them.
    """
    if isinstance(converter, (commands.Greedy, str)):
        return None
    args = _union_args(converter)
    if typing.get_origin(converter) is typing.Union and len(args) != len(
        typing.get_args(converter)
    ):
        return args[0] if len(args) == 1 else typing.Union[args]
    return converter


def _error_text(exc) -> str:
    """A converter error as one short line, safe to show back to the member."""
    return _clip(refused_value(exc), 150)


def _clip(text: str, limit: int) -> str:
    """Plain ASCII clip to a length limit (used for labels and previews)."""
    return text if len(text) <= limit else text[: max(0, limit - 3)] + "..."


def _display_name(name: str) -> str:
    """A readable title for a parameter name: ``save_as_default`` -> ``Save as default``."""
    text = name.replace("_", " ").strip() or name
    return text[:1].upper() + text[1:]


def _label_text(field) -> str:
    """The Label title above a field, saying clearly when it may be skipped."""
    title = _display_name(field.name)
    if not field.required:
        title = _("{name} (optional)").format(name=title)
    return _clip(title, 45)


def _label_description(field):
    """The Label's small print: the parameter's description, translated, else
    a hint at what the field expects."""
    if not field.description:
        hint = _hint(field)
        return _clip(hint, 100) if hint else None
    return _clip(_(field.description), 100)


def _placeholder(field):
    """A text box's placeholder: the hint, when the description is taken."""
    if not field.description:
        return None
    hint = _hint(field)
    return _clip(hint, 100) if hint else None


def _slots(field) -> int:
    """Modal components a field takes: a user is a picker plus an id box."""
    return 2 if field.kind == "user" else 1


def _paginate(fields):
    """Split the fields into modal-sized pages."""
    pages, page, used = [], [], 0
    for field in fields:
        if page and used + _slots(field) > _PAGE_SIZE:
            pages.append(page)
            page, used = [], 0
        page.append(field)
        used += _slots(field)
    if page:
        pages.append(page)
    return pages


# --- the cooldown the failed attempt already paid ------------------------


def _refund_one_token(ctx) -> bool:
    """Hand back the ONE cooldown token the missing-argument attempt charged.

    WHY ANYTHING IS OWED. discord.py bills a prefix command BEFORE it parses it
    (``Command.prepare`` runs ``_prepare_cooldowns`` and only then
    ``_parse_arguments``, unless the command sets ``cooldown_after_parsing``),
    so by the time ``MissingRequiredArgument`` reaches the error handler the
    token for that attempt is already gone. The rebuilt line is re-invoked
    through the full ``bot.invoke`` - which is the point: every check, converter
    and cooldown runs exactly as if the member had typed the whole thing - so it
    charges a SECOND token for the SAME command. Without a refund, using the
    form would cost double.

    WHY NOT ``reset_cooldown``, which is what this used to call. That clears the
    bucket outright, which does not merely repay one token, it returns the
    member to a FULL bucket - and it does so on a path any member can drive at
    will. On any command with ``rate >= 2`` that is an unlimited-use bypass:
    invoke with an argument missing (charge 1), let the form clear the bucket
    (back to ``rate``), let the rebuilt run charge 1 again, and the bucket never
    reaches zero no matter how many times the cycle repeats. (``rate == 1``
    happened to be safe: the second cycle's first attempt is refused by the
    cooldown before parsing, so no form is ever offered.)

    WHAT THIS DOES INSTEAD. It refunds exactly one token, and never more than
    the bucket's own ceiling, so the completion flow costs precisely what typing
    the command out in full would have: one token, once.

    Both the clock and the key are taken the way ``Command._prepare_cooldowns``
    takes them - the MESSAGE's timestamp (not wall time) and the CONTEXT (not
    the message) - because the re-invocation about to run will use exactly
    those. Reading either differently would credit a different bucket, or credit
    this one inside a different window.
    """
    command = ctx.command
    buckets = getattr(command, "_buckets", None)
    if buckets is None or not buckets.valid:
        return False
    dt = ctx.message.edited_at or ctx.message.created_at
    current = dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    bucket = buckets.get_bucket(ctx, current)
    if bucket is None:
        return False
    if bucket.get_tokens(current) >= bucket.rate:
        # The bucket is already full, so this attempt was never charged: either
        # the command parses before it bills (``cooldown_after_parsing``), or
        # the window rolled over while the form was open. Refunding here would
        # not repay a debt, it would mint a free token - which is the very hole
        # this function exists to close.
        return False
    # tokens=-1 is a credit. It is safe only behind the guard above: on a full
    # bucket the same call would push the count PAST the rate.
    bucket.update_rate_limit(current, tokens=-1)
    return True


# --- the interactive view -------------------------------------------------


def _reads_as(token: str, text: str) -> bool:
    """True if discord.py reads ``token`` off a command line as ``text``."""
    line = StringView(token)
    try:
        return line.get_quoted_word() == text and line.eof
    except commands.ArgumentParsingError:
        return False


class _CompletionView(AuthorView):
    """Prompt that opens the completion form, page by page, then re-invokes."""

    def __init__(self, ctx, fields, timeout=180.0):
        super().__init__(
            ctx.author.id, timeout=timeout, deny_message="This prompt isn't for you."
        )
        self.ctx = ctx
        self.command = ctx.command
        self.prefix = ctx.prefix
        self.fields = fields
        self.pages = _paginate(fields)
        self.page = 0
        self.collected = {}
        self.provided = set()
        # field name -> converter message, for values that failed the check.
        self.errors = {}
        # Set once the converter check flags a value, for the "fixed" count.
        self.flagged = False
        self.finished = False

        self.primary = _ActionButton(self, _("Fill in"), discord.ButtonStyle.primary, "modal")
        self.add_item(self.primary)
        self.add_item(_ActionButton(self, _("Cancel"), discord.ButtonStyle.danger, "cancel"))

    # -- value handling ---------------------------------------------------

    def set_value(self, field, value):
        self.collected[field.name] = value
        self.provided.add(field.name)

    def clear_value(self, field):
        self.collected.pop(field.name, None)
        self.provided.discard(field.name)

    def keep(self, field, value) -> bool:
        """Store a value read from the member's own line, if it can be typed back.

        False when the rebuilt line would not say the same thing: a converted
        object whose str() is not what was typed (a duration, a message...), or
        a text that no single token spells (a line break in it, nothing at all).
        False too when the form could not show it: a choice the menu does not
        list, a text longer than a box holds.
        """
        if field.kind == "choice":
            value = str(getattr(value, "value", value))  # an Enum member
            options = {option.lower(): option for _label, option in field.choices}
            if value.lower() in options:
                value = options[value.lower()]
            elif field.annotation is str:
                # The command reads more words than its menu lists ("watching").
                field.kind, field.choices = "text", None
            else:
                return False
        if field.kind in ("text", "user") and not isinstance(
            value, (discord.abc.User, discord.Object)
        ):
            if not isinstance(value, (str, int, float)) or len(str(value)) > _MAX_TEXT:
                return False
            try:
                token = self._render_token(field, value)
            except _UnrepresentableValue:
                return False
            if not field.consume_rest and not _reads_as(token, str(value)):
                return False
        self.set_value(field, value)
        return True

    def reject(self, field, exc, raw) -> bool:
        """Flag a value its converter refused. A text box keeps it to be edited;
        a menu has nothing to show, only the converter's message. Returns False
        when the box could not hold it faithfully (see :meth:`keep`)."""
        self.errors[field.name] = _error_text(exc)
        self.flagged = True
        if field.kind not in ("text", "user") or not raw:
            return True
        return self.keep(field, raw)

    def _render_token(self, field, value) -> str:
        if field.kind in ("member", "role", "channel"):
            return str(value.id)
        if field.kind == "bool":
            return "true" if value else "false"
        # A prefilled discord object (e.g. a User parsed before the missing arg)
        # in a text field re-converts reliably by id, not by its str() name.
        if not isinstance(value, str) and hasattr(value, "id"):
            text = str(value.id)
        else:
            text = str(value)
        if field.consume_rest:
            return text
        text = text.replace("\n", " ").strip()
        if not text:
            return ""
        if _reads_as(text, text):
            return text
        # Not one plain word: spaces, or a quote character (to discord.py a
        # typographic apostrophe inside a word is one too, and would not
        # parse). Escape ONLY the quote we use, never the backslashes:
        # get_quoted_word drops a backslash that sits right before that quote
        # and passes every other one through literally.
        quoted = '"' + text.replace('"', '\\"') + '"'
        if not _reads_as(quoted, text):
            # A trailing backslash: unquoted it is dropped, quoted it would
            # escape our closing quote. Refuse rather than hand back a token
            # that corrupts or breaks re-parsing.
            raise _UnrepresentableValue(field)
        return quoted

    def _reconstruct(self) -> str:
        """Rebuild the command line, or raise :class:`_UnrepresentableValue`.

        Lets the caller fail the completion loudly instead of re-invoking a
        command line a value has silently corrupted.
        """
        parts = [f"{self.prefix}{self.command.qualified_name}"]
        for field in self.fields:
            if field.name not in self.provided:
                continue
            token = self._render_token(field, self.collected[field.name])
            if token == "" and not field.required:
                continue
            parts.append(token)
        return " ".join(parts)

    async def _check_page(self, page) -> None:
        """Run the real converters on the page's typed values.

        Only text typed into a box is checked: a select already yields a valid
        object, and a prefilled object was converted by the failed attempt. The
        converters run against the original context, as discord.py would run
        them on the rebuilt line. Only a user-input error (bad number, unknown
        member, bad duration...) blocks; any other failure - a converter that
        crashes or needs more than this context offers - is left to the real
        invocation, so the check can never make a command less usable.
        """
        for field in self.pages[page]:
            # An earlier flag stands until the new value has been checked.
            error = await self._value_error(field)
            if error is None:
                self.errors.pop(field.name, None)
            else:
                self.errors[field.name] = error

    async def _value_error(self, field):
        """The converter's message for a typed value it refuses, else None."""
        value = self.collected.get(field.name)
        if field.kind not in ("text", "user") or not isinstance(value, str):
            return None
        # What the converter will receive once the line is re-parsed.
        if field.consume_rest:
            argument = value.strip()
        else:
            argument = value.replace("\n", " ").strip()
        param = self.command.clean_params.get(field.name)
        converter = _plain_converter(param.converter) if param is not None else None
        if not argument or converter is None:
            return None
        # Range names the parameter being parsed in its message.
        self.ctx.current_parameter = param
        try:
            await commands.run_converters(self.ctx, converter, argument, param)
        except commands.UserInputError as exc:
            return _error_text(exc)
        except Exception as exc:
            # The type only: a converter's message may quote the value.
            log.debug(
                "arg completion: cannot pre-check %s of %s (%s)",
                field.name,
                self.command.qualified_name,
                type(exc).__name__,
            )
        return None

    def _first_error_page(self) -> int:
        """Index of the first page with a rejected value (there is one)."""
        return next(
            i for i, p in enumerate(self.pages) if any(f.name in self.errors for f in p)
        )

    def _first_missing_page(self):
        """Index of the first page still missing a required value, or None."""
        for index, page in enumerate(self.pages):
            if any(f.required and f.name not in self.provided for f in page):
                return index
        return None

    # -- embed ------------------------------------------------------------

    def _sync_button(self) -> None:
        if self.errors:
            self.primary.label = _("Fix")
        else:
            self.primary.label = _("Fill in") if self.page == 0 else _("Continue")

    def _instructions(self) -> str:
        if self.errors:
            return _("Some values were not accepted. Press **{button}** to correct them.").format(
                button=self.primary.label
            )
        if len(self.pages) > 1:
            return _("Press **{button}** to fill in part {page} of {pages}.").format(
                button=self.primary.label, page=self.page + 1, pages=len(self.pages)
            )
        return _("Press **{button}** to fill in the details.").format(
            button=self.primary.label
        )

    def _preview(self, field) -> str:
        value = self.collected.get(field.name)
        if field.kind in ("member", "role", "channel", "user"):
            # A "user" box can hold the member's own text, of any length.
            return _clip(getattr(value, "mention", str(value)), 60)
        if field.kind == "bool":
            return _("Yes") if value else _("No")
        return _clip(str(value), 60)

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=_("Let's finish that command"),
            description=_(
                "`{command}` needs a little more info.\n{instructions}"
            ).format(
                command=f"{self.prefix}{self.command.qualified_name}",
                instructions=self._instructions(),
            ),
            colour=random_colour(),
        )
        for field in self.fields:
            if field.name in self.errors:
                error = discord.utils.escape_mentions(self.errors[field.name])
                if field.name in self.provided:
                    value = _("Set: {preview}\n:warning: {error}").format(
                        preview=self._preview(field), error=error
                    )
                else:
                    value = f":warning: {error}"
            elif field.name in self.provided:
                value = _("Set: {preview}").format(preview=self._preview(field))
            elif field.required:
                value = _("Required")
            else:
                value = _("Optional - you can skip this")
            embed.add_field(name=_display_name(field.name), value=value, inline=False)
        embed.set_footer(text=_("Only you can use this - it times out in 3 minutes."))
        return embed

    # -- interaction plumbing --------------------------------------------

    async def interaction_check(self, interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if self.finished:
            await interaction.response.send_message(
                _("This prompt is no longer active. Please run the command again."),
                ephemeral=True,
            )
            return False
        return True

    async def _rerender(self, interaction):
        """Re-render the form in place, tolerating either interaction type."""
        # A submit that ran the converter check was deferred first (see
        # page_submitted); edit_message would then raise InteractionResponded.
        if not interaction.response.is_done():
            try:
                await interaction.response.edit_message(embed=self.build_embed(), view=self)
                return
            except discord.HTTPException:
                pass
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()
        except discord.HTTPException:
            pass
        if self.message is not None:
            try:
                await self.message.edit(embed=self.build_embed(), view=self)
            except discord.HTTPException:
                log.warning("arg completion: refresh edit failed", exc_info=True)

    async def _report(self, interaction):
        await interactions.notify_failure(
            interaction, _("Something went wrong with that prompt.")
        )

    async def _stale(self, interaction):
        # interactions.reply follows up when the submit was already deferred
        # (page_submitted defers before the converter check).
        try:
            await interactions.reply(
                interaction,
                _("This prompt is no longer active. Please run the command again."),
                ephemeral=True,
            )
        except discord.HTTPException:
            log.debug("arg completion: stale finish notice failed", exc_info=True)

    async def fall_back_to_usage(self, interaction):
        """Replace the prompt with the command's usage line and stop."""
        self.finished = True
        self.stop()
        counters.bump("fallback")
        usage = _("Type the full command instead: `{prefix}{command} {signature}`").format(
            prefix=self.prefix,
            command=self.command.qualified_name,
            signature=self.command.signature,
        )
        await interactions.reply(interaction, usage, ephemeral=True)
        if self.message is not None:
            try:
                await self.message.edit(content=usage, embed=None, view=None)
            except discord.HTTPException:
                log.debug("arg completion: usage fallback edit failed", exc_info=True)

    async def page_submitted(self, interaction, page):
        """Move on after a modal page: the next page, or run the command."""
        # A modal can be submitted after the view timed out; bail out cleanly.
        if self.finished:
            await self._stale(interaction)
            return
        # The converter check can hit the API (a member or user looked up by
        # id), so acknowledge the submit first instead of racing Discord's
        # 3-second deadline; the re-render then edits the message itself.
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()
        except discord.HTTPException:
            pass
        await self._check_page(page)
        if self.finished:
            # Cancelled, timed out or run by a racing submit while converting.
            await self._stale(interaction)
            return
        missing = self._first_missing_page()
        if self.errors:
            self.flagged = True
            # Stay on (or go back to) the first page with a rejected value.
            self.page = self._first_error_page()
        elif missing is not None and missing <= page:
            # A required user left with neither a pick nor an id (Discord
            # cannot enforce "one of the two"): back to that page.
            self.page = missing
        elif page + 1 < len(self.pages):
            self.page = page + 1
        elif missing is None:
            await self.finish(interaction)
            return
        else:
            self.page = missing
        self._sync_button()
        await self._rerender(interaction)

    async def finish(self, interaction):
        # Idempotency guard: two submits (a modal opened twice) can be
        # dispatched concurrently. There is no await before this set, so the
        # check-and-set is atomic on the event loop and the loser returns here
        # before re-invoking, preventing a destructive command from running twice.
        if self.finished:
            return
        self.finished = True
        for child in self.children:
            child.disabled = True
        try:
            content = self._reconstruct()
        except _UnrepresentableValue as exc:
            self.stop()
            counters.bump("fallback")
            log.info(
                "arg completion: %s for %s cannot be re-encoded safely",
                exc.field.name,
                self.command.qualified_name,
            )
            await interactions.notify_failure(
                interaction,
                _(
                    "That value for **{field}** ends with a backslash, which "
                    "I can't type back safely here. Please run `{prefix}"
                    "{command}` yourself with that value."
                ).format(
                    field=exc.field.name,
                    prefix=self.prefix,
                    command=self.command.qualified_name,
                ),
            )
            return
        running = _("Running `{command}`...").format(
            command=f"{self.prefix}{self.command.qualified_name}"
        )
        try:
            if interaction.response.is_done():
                raise discord.InteractionResponded(interaction)
            await interaction.response.edit_message(content=running, embed=None, view=None)
        except (discord.HTTPException, discord.InteractionResponded):
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer()
            except discord.HTTPException:
                pass
            if self.message is not None:
                try:
                    await self.message.edit(content=running, embed=None, view=None)
                except discord.HTTPException:
                    pass
        self.stop()
        counters.bump("run")
        if self.flagged:
            counters.bump("fixed")
        ran = await self._reinvoke(content)
        if self.message is None:
            return
        try:
            if ran:
                # The command has answered: "Running..." has nothing left to say.
                await self.message.delete()
            else:
                await self.message.edit(
                    content=_("Something went wrong, please try again.")
                )
        except discord.HTTPException:
            log.debug("arg completion: could not close the prompt", exc_info=True)

    async def _reinvoke(self, content) -> bool:
        """Run the completed line. False when nothing answered the member."""
        _remember(self.ctx.message.id)
        message = self.ctx.message
        original = message.content
        try:
            message.content = content
            new_ctx = await self.ctx.bot.get_context(message)
            # The failed (missing-argument) attempt already charged one cooldown
            # token, and the rebuilt run below charges another for the same
            # command. Give exactly that one token back - never the whole bucket,
            # which is a cooldown bypass any member can drive. See
            # :func:`_refund_one_token`.
            if new_ctx.command is not None:
                try:
                    _refund_one_token(new_ctx)
                except Exception:
                    # Degrade to "the member paid twice", never to "the bucket
                    # was cleared" and never to "the command did not run".
                    log.warning(
                        "arg completion: cooldown refund failed for %s",
                        self.command.qualified_name,
                        exc_info=True,
                    )
            await self.ctx.bot.invoke(new_ctx)
            return True
        except Exception:
            # THE COMMAND, NEVER THE COMMAND LINE. ``content`` is a rebuilt
            # message: it carries the arguments this member just typed into the
            # form - a reason for a ban, a reminder's text, a tag's body - and
            # PRIVACY.md states in as many words that the bot does not store
            # message content. A log file is storage: durable, greppable, and
            # reachable by no erasure path the bot offers. The name plus how
            # many arguments were filled is what a failure here is actually
            # diagnosed from, and it says nothing about anybody.
            log.exception(
                "arg completion: re-invoke failed for %s (%d argument(s))",
                self.command.qualified_name,
                len(self.provided),
            )
            return False
        finally:
            # Leave the shared cached Message object exactly as we found it.
            message.content = original

    async def cancel(self, interaction):
        self.finished = True
        self.stop()
        counters.bump("cancelled")
        try:
            await interaction.response.edit_message(
                content=_("Cancelled."), embed=None, view=None
            )
        except discord.HTTPException:
            log.debug("arg completion: cancel edit failed", exc_info=True)

    async def on_timeout(self):
        if self.finished:
            return
        # Record the timed-out state so a late modal submit short-circuits.
        self.finished = True
        counters.bump("timed_out")
        if self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(content=_("This prompt timed out."), view=self)
        except discord.HTTPException:
            log.debug("arg completion: timeout edit failed", exc_info=True)


# --- buttons + modal ------------------------------------------------------


class _ActionButton(discord.ui.Button):
    def __init__(self, parent, label, style, action):
        super().__init__(label=label, style=style)
        self._owner = parent
        self.action = action

    async def callback(self, interaction):
        try:
            if self.action == "modal":
                try:
                    await interaction.response.send_modal(
                        _CompletionModal(self._owner, self._owner.page)
                    )
                except discord.HTTPException as exc:
                    # Discord refused the form: never leave the member with a
                    # dead prompt, fall back to the plain usage line.
                    log.warning(
                        "arg completion: form rejected for %s (HTTP %s, code %s)",
                        self._owner.command.qualified_name,
                        getattr(exc, "status", None),
                        getattr(exc, "code", None),
                    )
                    await self._owner.fall_back_to_usage(interaction)
            else:
                await self._owner.cancel(interaction)
        except Exception:
            log.exception("arg completion: button %r failed", self.action)
            await self._owner._report(interaction)


def _prefill_default(value):
    """Render a prefilled value as a modal text-box default.

    A discord object parsed before the missing argument (e.g. a User) prefills as
    its id so it re-converts; plain strings pass through; None clears the box.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if hasattr(value, "id"):
        return str(value.id)
    return str(value)


def _box_length(limit, default) -> int:
    """A text box's max_length: Discord rejects a form whose default is longer,
    and a recovered value must not be clipped (:meth:`_CompletionView.keep`
    already refused one that no box can hold)."""
    return max(limit, len(default or ""))


def _make_component(field, current):
    """The modal component that collects ``field``, prefilled with ``current``."""
    # A modal select left empty must be allowed to submit when optional.
    picks = {"min_values": 1 if field.required else 0, "max_values": 1}
    if field.kind in _GUILD_SELECT_KINDS:
        defaults = [discord.Object(id=current.id)] if hasattr(current, "id") else []
        if field.kind == "member":
            return discord.ui.UserSelect(
                required=field.required, default_values=defaults, **picks
            )
        if field.kind == "role":
            return discord.ui.RoleSelect(
                required=field.required, default_values=defaults, **picks
            )
        kwargs = {"channel_types": field.channel_types} if field.channel_types else {}
        return discord.ui.ChannelSelect(
            required=field.required, default_values=defaults, **picks, **kwargs
        )
    if field.kind == "bool":
        return discord.ui.Select(
            required=field.required,
            options=[
                discord.SelectOption(label=_("Yes"), value="true", default=current is True),
                discord.SelectOption(label=_("No"), value="false", default=current is False),
            ],
            **picks,
        )
    if field.kind == "choice":
        chosen = None if current is None else str(getattr(current, "value", current))
        return discord.ui.Select(
            required=field.required,
            options=[
                discord.SelectOption(
                    label=_clip(_(label), 100), value=value, default=value == chosen
                )
                for label, value in field.choices
            ],
            **picks,
        )
    default = _prefill_default(current)
    return discord.ui.TextInput(
        required=field.required,
        placeholder=_placeholder(field),
        style=(
            discord.TextStyle.paragraph if field.consume_rest else discord.TextStyle.short
        ),
        max_length=_box_length(2000 if field.consume_rest else 400, default),
        default=default,
    )


def _make_user_components(field, current):
    """The member picker and the id box of a "user" field, both optional to
    Discord: "one of the two" is checked on submit instead."""
    member = current if isinstance(current, discord.Member) else None
    pick = discord.ui.UserSelect(
        required=False,
        min_values=0,
        max_values=1,
        default_values=[discord.Object(id=member.id)] if member is not None else [],
    )
    default = None if member is not None else _prefill_default(current)
    typed = discord.ui.TextInput(
        required=False,
        placeholder=_clip(_hint(field) or "", 100) or None,
        max_length=_box_length(400, default),
        default=default,
    )
    return pick, typed


def _read_value(field, component):
    """The value a submitted component holds for ``field``, or None if left empty."""
    if isinstance(component, tuple):
        # A "user" field: a typed id wins over the picker, unless it is only
        # the prefill (a refused name) left behind by a member who picked.
        pick, typed = component
        raw = str(typed.value or "").strip()
        if raw and not (pick.values and raw == (typed.default or "").strip()):
            return raw
        return pick.values[0] if pick.values else None
    if isinstance(component, discord.ui.TextInput):
        raw = str(component.value or "")
        return raw if raw.strip() else None
    values = component.values
    if not values:
        return None
    if field.kind == "bool":
        return values[0] == "true"
    return values[0]


def _flagged(view, field):
    """The Label description that flags a rejected value, or None."""
    error = view.errors.get(field.name)
    if error is None:
        return None
    return _clip(_("Not accepted: {error}").format(error=error), 100)


class _CompletionModal(LocaleModal):
    """One page of the completion form: a Label per field."""

    def __init__(self, parent, page):
        title = _("Complete {command}").format(
            command=f"{parent.prefix}{parent.command.qualified_name}"
        )
        if len(parent.pages) > 1:
            suffix = f" ({page + 1}/{len(parent.pages)})"
            title = _clip(title, 45 - len(suffix)) + suffix
        super().__init__(title=_clip(title, 45))
        self._owner = parent
        self.page = page
        self.inputs = []
        for field in parent.pages[page]:
            current = parent.collected.get(field.name)
            if field.kind == "user":
                pick, typed = _make_user_components(field, current)
                self.add_item(
                    discord.ui.Label(
                        text=_label_text(field),
                        description=(
                            _clip(_(field.description), 100) if field.description else None
                        ),
                        component=pick,
                    )
                )
                self.add_item(
                    discord.ui.Label(
                        text=_("Or a user ID"),
                        description=_flagged(parent, field),
                        component=typed,
                    )
                )
                self.inputs.append((field, (pick, typed)))
                continue
            component = _make_component(field, current)
            self.add_item(
                discord.ui.Label(
                    text=_label_text(field),
                    description=_flagged(parent, field) or _label_description(field),
                    component=component,
                )
            )
            self.inputs.append((field, component))

    async def on_submit(self, interaction):
        try:
            # The whole page is resubmitted every time, so a field cleared here
            # is cleared in the form too (an optional prefill can be dropped).
            for field, component in self.inputs:
                value = _read_value(field, component)
                if value is None:
                    self._owner.clear_value(field)
                else:
                    self._owner.set_value(field, value)
            await self._owner.page_submitted(interaction, self.page)
        except Exception:
            log.exception("arg completion: modal submit failed")
            await self._owner._report(interaction)


# --- entry point ----------------------------------------------------------


def _args_offset(ctx) -> int:
    """ctx.args == [cog, ctx, *positionals] for a cog command, else [ctx, ...]."""
    return 2 if ctx.command.cog is not None else 1


def _stopped_converting(ctx) -> bool:
    """True if a prefix line stopped parsing on ``ctx.current_parameter``.

    A check, a before-invoke hook or the command body can raise BadArgument too
    (tools.time does), possibly after side effects, and must not offer a second
    run. discord.py gives a parameter its value once converted, so only the one
    that failed to convert is current and has none yet.
    """
    param = ctx.current_parameter
    if ctx.interaction is not None or param is None or param.kind == param.VAR_POSITIONAL:
        return False
    params = ctx.command.params
    if params.get(param.name) is not param:
        return False  # left by a parent group
    parsed = len(ctx.args) - _args_offset(ctx)
    return parsed == list(params).index(param.name) and param.name not in ctx.kwargs


def _prefill(view, ctx) -> bool:
    """Seed the form with the arguments discord.py already parsed.

    When parsing stops, ctx.args/ctx.kwargs already hold the successfully
    converted leading arguments, so the user is not asked again for what they
    already typed. Returns False when one of them cannot be typed back
    (see :meth:`_CompletionView.keep`): the form must not lose or alter it.
    """
    parsed = list(zip(view.fields, ctx.args[_args_offset(ctx):]))
    parsed += [(f, ctx.kwargs[f.name]) for f in view.fields if f.name in ctx.kwargs]
    return all(view.keep(field, value) for field, value in parsed if value is not None)


async def _recover(view, ctx, error) -> bool:
    """Flag the argument that did not convert and read the rest of the line.

    ``ctx.view`` stands right after the bad argument. The parameters after it
    are read by discord.py's own ``Command.transform`` (quotes, consume-rest,
    Optional backtracking), a value that does not convert being flagged like
    the first one. Text keeps what was typed, a menu the converted object.
    Returns False when something typed would not show in the form.
    """
    command, line = ctx.command, ctx.view
    before = line.index, line.previous, ctx.current_parameter, ctx.current_argument
    at = list(command.params).index(ctx.current_parameter.name)
    if not view.reject(view.fields[at], error, ctx.current_argument):
        return False
    try:
        for field in view.fields[at + 1:]:
            line.skip_ws()
            if line.eof:
                break
            param = command.params[field.name]
            if param.kind == param.VAR_POSITIONAL or isinstance(
                param.converter, commands.Greedy
            ):
                return False  # several values, one field
            ctx.current_parameter = param
            start_index = line.index
            try:
                value = await command.transform(ctx, param, None)
            except _BAD_ARGUMENT as exc:
                kept = view.reject(field, exc, ctx.current_argument)
            except commands.CommandError:
                return False  # an unbalanced quote, a converter that crashed
            else:
                if line.index == start_index:
                    continue  # an Optional left the word to the next parameter
                if field.kind in ("text", "user"):
                    value = ctx.current_argument
                kept = view.keep(field, value)
            if not kept:
                return False
        line.skip_ws()
        if not line.eof:
            return False  # words no parameter takes
    finally:
        line.index, line.previous, ctx.current_parameter, ctx.current_argument = before
    if any(
        f.forced and f.name not in view.provided and f.name not in view.errors
        for f in view.fields
    ):
        # The form would demand an option the member left out, to overwrite a
        # setting they never meant to touch.
        return False
    view.page = view._first_error_page()
    view._sync_button()
    return True


async def start(ctx, error) -> bool:
    """Try to launch an interactive completion for a missing argument, or for
    one that did not convert. Returns True if a prompt was sent (the caller
    should not show the usage message), False otherwise."""
    invalid = isinstance(error, _BAD_ARGUMENT)
    if invalid and not _stopped_converting(ctx):
        return False
    command = ctx.command
    if command is None or command.hidden:
        return False
    if ctx.message.id in _inflight:
        return False

    try:
        fields = _build_fields(command)
    except Exception:
        log.exception("arg completion: failed to inspect %s", command)
        return False
    if not fields:
        return False

    if ctx.guild is None:
        # No member to pick outside a server: a user is typed as an id.
        for field in fields:
            if field.kind == "user":
                field.kind = "text"
        if any(f.kind in _GUILD_SELECT_KINDS for f in fields):
            return False
    if any(f.kind == "attachment" for f in fields):
        # A file cannot travel in a rebuilt text line (a modal FileUpload
        # would never reach the re-invoked message), so leave it to usage.
        return False
    if len(fields) > _MAX_FIELDS:
        return False

    view = _CompletionView(ctx, fields)
    if not _prefill(view, ctx):
        return False
    if invalid and not await _recover(view, ctx, error):
        return False
    try:
        view.message = await ctx.send(embed=view.build_embed(), view=view)
    except discord.HTTPException:
        log.exception("arg completion: failed to send prompt")
        return False
    counters.bump("opened")
    return True
