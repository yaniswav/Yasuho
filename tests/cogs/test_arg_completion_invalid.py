"""An invalid argument opens the completion form, prefilled and flagged.

``?ban @unknwn spam`` used to answer with an error embed and the member retyped
everything. The form now opens with the faulty field flagged and the rest of
the line kept. discord.py stops parsing at the bad argument, so the danger is
losing what was typed after it: the command would then run without its reason.

Everything here goes through the real library: a real ``commands.Bot`` parses
the message, the real error handler answers, and the rebuilt line is parsed
again, so a test sees the arguments the command body finally receives.
"""

import datetime
import enum
import itertools
import types
import typing

import discord
import pytest
from discord.ext import commands

from cogs.system import arg_completion as ac
from cogs.system import errors
from tools.time import ShortTime

AUTHOR_ID = 4242
NOW = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)
_MESSAGE_IDS = itertools.count(90_000)


# ---------------------------------------------------------------------------
# A server, a bot and a message
# ---------------------------------------------------------------------------


def _member(user_id, name):
    member = object.__new__(discord.Member)
    member._user = types.SimpleNamespace(id=user_id, name=name, mention=f"<@{user_id}>")
    member.nick = None
    return member


def _named(cls, object_id, name):
    thing = object.__new__(cls)
    thing.id, thing.name = object_id, name
    return thing


BOB = _member(111111111111111111, "Bob")
MOD = _named(discord.Role, 222222222222222222, "Mod")
GENERAL = _named(discord.TextChannel, 333333333333333333, "general")
THINGS = {thing.id: thing for thing in (BOB, MOD, GENERAL)}


class _Guild:
    id = 7
    shard_id = 0
    _state = types.SimpleNamespace(
        member_cache_flags=types.SimpleNamespace(joined=False)
    )
    me = types.SimpleNamespace(mention="<@1>", id=1, display_name="Yasuho")
    roles = [MOD]
    _roles = {MOD.id: MOD}
    text_channels = [GENERAL]

    def get_member(self, user_id):
        return BOB if user_id == BOB.id else None

    def get_member_named(self, name):
        return BOB if name == "Bob" else None

    async def query_members(self, *args, **kwargs):
        return []

    def get_role(self, role_id):
        return self._roles.get(role_id)

    def get_channel(self, channel_id):
        return GENERAL if channel_id == GENERAL.id else None

    def _resolve_channel(self, channel_id):
        return self.get_channel(channel_id)

    get_channel_or_thread = get_channel


class _Context(commands.Context):
    async def send(self, *args, **kwargs):
        self.bot.sent.append((args, kwargs))
        return _Prompt()


class _Prompt:
    def __init__(self):
        self.edits = []
        self.deleted = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)

    async def delete(self):
        self.deleted = True


class _Bot(commands.Bot):
    """The real parser and invoker; errors go straight to the real handler."""

    def __init__(self, *cmds):
        super().__init__(command_prefix="?", intents=discord.Intents.none())
        self._connection.user = types.SimpleNamespace(
            id=1, name="Yasuho", display_name="Yasuho", mention="<@1>"
        )
        self.reminder = None
        self.sent = []
        self.ran = []
        self.errors = []
        self.contexts = []
        self.handler = errors.Errors(self)
        for command in cmds:
            self.add_command(command)

    def _get_websocket(self, *args, **kwargs):  # looked up for an unknown member id
        return types.SimpleNamespace(is_ratelimited=lambda: False)

    async def fetch_user(self, user_id):
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "")

    def dispatch(self, event, *args, **kwargs):
        if event == "command_error":
            self.errors.append(args)

    async def get_context(self, message, *, cls=_Context):
        ctx = await super().get_context(message, cls=cls)
        self.contexts.append(ctx)
        return ctx

    async def invoke(self, ctx):
        await super().invoke(ctx)
        while self.errors:
            await self.handler._on_command_error(*self.errors.pop())

    async def say(self, content, guild=_Guild(), at=0):
        """Send ``content``; the last thing the bot answered, if anything."""
        message = types.SimpleNamespace(
            id=next(_MESSAGE_IDS),
            content=content,
            attachments=[],
            mentions=[],
            author=_Author(),
            guild=guild,
            channel=types.SimpleNamespace(id=9),
            created_at=NOW + datetime.timedelta(seconds=at),
            edited_at=None,
            _state=self._connection,
        )
        self.sent.clear()
        await self.invoke(await self.get_context(message))
        return self.sent[-1][1] if self.sent else {}


class _Author:
    id = AUTHOR_ID
    bot = False
    display_avatar = types.SimpleNamespace(url="https://example.com/a.png")

    def __str__(self):
        return "author"


def _command(name, **attrs):
    """A command whose body records what it received."""

    def decorate(func):
        async def body(ctx, *args, **kwargs):
            ctx.bot.ran.append((args, kwargs))
            await func(ctx, *args, **kwargs)

        # Same signature as ``func``, so discord.py builds the same parameters.
        body.__wrapped__ = func
        return commands.Command(body, name=name, **attrs)

    return decorate


# ---------------------------------------------------------------------------
# Submitting the form the way Discord does
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self):
        self._done = False

    def is_done(self):
        return self._done

    async def defer(self, **kwargs):
        self._done = True

    async def send_message(self, *args, **kwargs):
        self._done = True


async def _submit(view, page=None, **changes):
    """Open the current page, apply ``changes`` over its prefill, submit it."""
    modal = ac._CompletionModal(view, view.page if page is None else page)
    for field, component in modal.inputs:
        parts = component if isinstance(component, tuple) else (component,)
        for part in parts:
            if isinstance(part, discord.ui.TextInput):
                part._value = part.default or ""
            elif isinstance(part, discord.ui.Select):
                part._values = [o.value for o in part.options if o.default]
            else:
                part._values = [THINGS[d.id] for d in part.default_values]
        if field.name in changes:
            value = changes.pop(field.name)
            if isinstance(value, str) and isinstance(parts[-1], discord.ui.TextInput):
                parts[-1]._value = value
            else:
                parts[0]._values = [value]
        for part in parts:
            # What Discord itself refuses to submit.
            if isinstance(part, discord.ui.TextInput):
                assert part._value.strip() or not part.required
                assert len(part._value) <= part.max_length
            else:
                assert len(part._values) >= part.min_values
    assert not changes
    await modal.on_submit(
        types.SimpleNamespace(response=_Response(), user=types.SimpleNamespace(id=AUTHOR_ID))
    )


def _form(reply):
    view = reply.get("view")
    assert isinstance(view, ac._CompletionView), reply
    return view


def _embed_fields(reply):
    return {f.name: f.value for f in reply["embed"].fields}


def _is_bad_argument_embed(reply):
    (field,) = reply["embed"].fields
    return (
        "view" not in reply
        and field.name == "**Seems like you gave me a bad argument:**"
        and field.value.startswith(":warning: ")
        and ":information_source: Command usage: `?" in field.value
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@_command("kick")
async def _kick(ctx, target: discord.Member, *, reason: str = None):
    return None


@_command("ban")
async def _ban(ctx, target: discord.User, *, reason: str = None):
    return None


@_command("tempban")
async def _tempban(ctx, target: discord.Member, duration: ShortTime, *, reason: str = None):
    return None


@_command("toggle")
async def _toggle(ctx, state: typing.Literal["on", "off"], *, note: str = None):
    return None


@_command("birthday")
async def _birthday(ctx, day: commands.Range[int, 1, 31], month: commands.Range[int, 1, 12]):
    return None


@_command("boost")
async def _boost(
    ctx,
    factor: float,
    channel: typing.Optional[discord.TextChannel] = None,
    role: typing.Optional[discord.Role] = None,
    *,
    note: str = None,
):
    return None


@_command("rename")
async def _rename(ctx, number: int, old: str, new: str = None):
    return None


@_command("where")
async def _where(ctx, place: typing.Union[discord.TextChannel, discord.Role]):
    return None


@_command("avatar")
async def _avatar(ctx, member: discord.Member = None):
    return None


# ---------------------------------------------------------------------------
# The form opens on the faulty field, with the rest of the line
# ---------------------------------------------------------------------------


async def test_a_bad_member_keeps_the_reason():
    bot = _Bot(_kick)

    reply = await bot.say("?kick @unknwn spam and  more")
    view = _form(reply)

    assert view.primary.label == "Fix"
    assert "Press **Fix**" in reply["embed"].description
    fields = _embed_fields(reply)
    # A menu cannot show the rejected text: the warning alone, no "Set: None".
    assert fields["Target"] == (
        ":warning: I can't find the member `@unknwn` in this server."
    )
    assert fields["Reason"] == "Set: spam and  more"
    assert bot.ran == []

    await _submit(view, target=BOB)

    assert bot.ran == [((BOB,), {"reason": "spam and  more"})]
    assert bot.contexts[-1].view.buffer == f"?kick {BOB.id} spam and  more"
    assert view.errors == {}


async def test_a_bad_user_keeps_the_typed_text_in_the_id_box():
    bot = _Bot(_ban)
    view = _form(await bot.say("?ban unknwn spam"))

    (_field, (pick, typed)), (_reason, reason) = ac._CompletionModal(view, 0).inputs
    assert pick.default_values == []
    assert typed.default == "unknwn"
    assert reason.default == "spam"

    # Picking a member is enough: the rejected text left in the box is not
    # an answer.
    await _submit(view, target=BOB)
    assert bot.contexts[-1].view.buffer == f"?ban {BOB.id} spam"


async def test_a_hybrid_command_of_a_cog_behaves_the_same():
    """ctx.args starts with the cog there, which shifts every index."""

    class Mods(commands.Cog):
        ran = []

        @commands.hybrid_command(name="slap")
        async def slap(self, ctx, target: discord.Member, times: int, *, why: str = None):
            self.ran.append((target, times, why))
            if why == "fail":
                raise commands.BadArgument("from the body")

    bot = _Bot()
    await bot.add_cog(Mods())
    view = _form(await bot.say("?slap Bob many for fun"))
    assert view.collected == {"target": BOB, "times": "many", "why": "for fun"}
    await _submit(view, times="3")
    assert Mods.ran == [(BOB, 3, "for fun")]

    assert _is_bad_argument_embed(await bot.say("?slap Bob 3 fail"))


async def test_text_typed_over_the_rejected_user_still_wins_over_the_picker():
    bot = _Bot(_ban)
    view = _form(await bot.say("?ban unknwn spam"))
    modal = ac._CompletionModal(view, 0)
    pick, typed = modal.inputs[0][1]
    pick._values = [BOB]
    # discord.py's own submit handling: the default must stay the prefill.
    typed._refresh_state(None, {"value": "123456789012345678"})
    assert ac._read_value(*modal.inputs[0]) == "123456789012345678"
    typed._refresh_state(None, {"value": "unknwn"})
    assert ac._read_value(*modal.inputs[0]) is BOB


async def test_a_user_parsed_before_the_bad_argument_stays_picked():
    @_command("tempban")
    async def tempban(ctx, member: discord.User, duration: ShortTime, *, reason: str = None):
        return None

    bot = _Bot(tempban)
    bot.get_user = lambda user_id: BOB if user_id == BOB.id else None
    view = _form(await bot.say(f"?tempban <@{BOB.id}> soonish spam"))
    pick, typed = ac._CompletionModal(view, 0).inputs[0][1]
    assert [d.id for d in pick.default_values] == [BOB.id]
    assert typed.default is None

    await _submit(view, duration="2d")

    assert bot.contexts[-1].view.buffer == f"?tempban {BOB.id} 2d spam"
    ((target, _duration), kwargs), = bot.ran
    assert target is BOB and kwargs == {"reason": "spam"}


@pytest.mark.parametrize(
    "command, line, faulty, fix, expected",
    [
        (_rename, "?rename two old new", "number", "2", ((2, "old", "new"), {})),
        (_birthday, "?birthday 45 6", "day", "4", ((4, 6), {})),
        (_birthday, "?birthday 4 june", "month", "6", ((4, 6), {})),
        (_toggle, "?toggle onn why not", "state", "on", (("on",), {"note": "why not"})),
        (_where, "?where nowhere", "place", str(MOD.id), ((MOD,), {})),
        (_avatar, "?avatar Bobb", "member", BOB, ((BOB,), {})),
    ],
)
async def test_a_bad_value_is_flagged_then_fixed(command, line, faulty, fix, expected):
    bot = _Bot(command)
    view = _form(await bot.say(line))
    assert list(view.errors) == [faulty]

    await _submit(view, **{faulty: fix})

    assert bot.ran == [expected]


async def test_a_bad_duration_keeps_both_sides_of_the_line():
    bot = _Bot(_tempban)
    view = _form(await bot.say("?tempban Bob soonish spam"))

    assert view.collected == {"target": BOB, "duration": "soonish", "reason": "spam"}
    await _submit(view, duration="2d")

    ((target, duration), kwargs), = bot.ran
    assert target is BOB
    assert duration.dt == NOW + datetime.timedelta(days=2)
    assert kwargs == {"reason": "spam"}


async def test_every_bad_value_of_the_line_is_flagged_at_once():
    bot = _Bot(_tempban)
    reply = await bot.say("?tempban Rob soonish spam")
    view = _form(reply)

    assert set(view.errors) == {"target", "duration"}
    assert _embed_fields(reply)["Duration"].startswith("Set: soonish\n:warning:")
    # One of the two corrected is not enough to run.
    await _submit(view, target=BOB)
    assert bot.ran == []
    assert list(view.errors) == ["duration"]
    await _submit(view, duration="2d")
    assert len(bot.ran) == 1


# ---------------------------------------------------------------------------
# The rest of the line follows discord.py's rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tail, channel, role, note",
    [
        ("general Mod hello you", GENERAL, MOD, "hello you"),
        ("Mod hello you", None, MOD, "hello you"),  # channel left the word
        ("hello you", None, None, "hello you"),  # so did role
        ("general", GENERAL, None, None),
        ('general "hello you', GENERAL, None, '"hello you'),  # a raw note
        ("", None, None, None),
    ],
)
async def test_an_optional_in_the_tail_is_read_as_discord_py_does(tail, channel, role, note):
    bot = _Bot(_boost)
    await bot.say(f"?boost 2 {tail}")
    ((_factor, *plain), plain_note), = bot.ran
    assert (plain, plain_note) == ([channel, role], {"note": note})
    bot.ran.clear()

    view = _form(await bot.say(f"?boost two {tail}"))
    await _submit(view, factor="2")

    assert bot.ran == [((2.0, channel, role), {"note": note})]


async def test_a_quoted_tail_keeps_its_words_together():
    bot = _Bot(_rename)
    view = _form(await bot.say('?rename two "my old list" "say \\"hi\\""'))
    assert view.collected["old"] == "my old list"

    await _submit(view, number="2")

    assert bot.ran == [((2, "my old list", 'say "hi"'), {})]


async def test_a_name_in_two_words_is_shown_in_the_reason_not_run():
    """A known limit: the member sees "Doe spam" in the reason and edits it."""
    bot = _Bot(_kick)
    view = _form(await bot.say("?kick John Doe spam"))
    assert view.collected == {"reason": "Doe spam"}
    assert bot.ran == []


async def test_the_live_context_is_left_as_it_was():
    bot = _Bot(_boost)
    await bot.say("?boost two general Mod hello")
    (ctx,) = bot.contexts
    assert ctx.view.buffer[ctx.view.index:] == " general Mod hello"
    assert ctx.view.previous == len("?boost ")
    assert ctx.current_parameter.name == "factor"
    assert ctx.current_argument == "two"


async def test_a_long_reason_is_kept_whole():
    """Discord refuses a form whose default is longer than its max_length."""
    bot = _Bot(_kick, _rename, _ban)
    reason = "r" * 3000
    view = _form(await bot.say(f"?kick nobody {reason}"))
    box = ac._CompletionModal(view, 0).inputs[1][1]
    assert box.default == reason and box.max_length == 3000
    await _submit(view, target=BOB)
    assert bot.ran == [((BOB,), {"reason": reason})]

    # The short boxes too: a plain one and the user-id one.
    view = _form(await bot.say(f"?rename {'n' * 900} {'o' * 500}"))
    number, old, new = (c for _f, c in ac._CompletionModal(view, 0).inputs)
    assert (number.max_length, old.max_length, new.max_length) == (900, 500, 400)
    view = _form(await bot.say(f"?ban {'n' * 3000}"))
    assert ac._CompletionModal(view, 0).inputs[0][1][1].max_length == 3000
    # The prompt only previews it: an embed field holds 1024 characters.
    assert all(len(field.value) < 300 for field in view.build_embed().fields)


# ---------------------------------------------------------------------------
# Shapes the form would lose something of: today's embed, unchanged
# ---------------------------------------------------------------------------


@_command("massban")
async def _massban(ctx, count: int, users: commands.Greedy[discord.Member], *, reason: str = None):
    return None


@_command("settings")
async def _settings(ctx, count: int = None, message: str = None, reset: bool = False):
    return None


async def test_options_left_out_are_never_demanded():
    """``?settings x`` left ``message`` out: discord.py cannot skip it in the
    rebuilt line, so a form would force the member to overwrite it."""
    bot = _Bot(_settings)
    assert _is_bad_argument_embed(await bot.say("?settings x"))
    # Typed in full, nothing is demanded that was not already there.
    view = _form(await bot.say("?settings x hello"))
    assert view.collected == {"count": "x", "message": "hello"}


@_command("total")
async def _total(ctx, *numbers: int):
    return None


@_command("mixed")
async def _mixed(ctx, count: int, *words: str):
    return None


@_command("strict")
async def _strict(ctx, count: int, duration: typing.Optional[int] = None, *, size: int = 1):
    return None


@_command("later")
async def _later(ctx, duration: ShortTime, member: discord.Member):
    return None


@_command("upload")
async def _upload(ctx, count: int, file: discord.Attachment = None):
    return None


@_command("secret", hidden=True)
async def _secret(ctx, count: int):
    return None


@pytest.mark.parametrize(
    "command, line",
    [
        (_massban, "?massban x Bob spam"),  # Greedy after the bad argument
        (_total, "?total 1 x 3"),  # var-positional
        (_mixed, "?mixed x some words"),
        (_rename, '?rename x "unclosed quote'),
        (_rename, "?rename x l\u2019ami"),  # a quote inside a word
        (_rename, '?rename x ""'),  # an empty text no field can show
        (_rename, '?rename x "two\nlines"'),
        (_rename, "?rename x a b c"),  # one word too many
        (_avatar, "?avatar John Doe"),
        (_later, "?later 10m nobody"),  # a duration object cannot be typed back
        (_rename, "?rename " + "n" * 4001),  # longer than any box
        (_upload, "?upload x"),
        (_secret, "?secret x"),
    ],
)
async def test_an_unrecoverable_line_gets_the_usual_embed(command, line):
    bot = _Bot(command)
    assert _is_bad_argument_embed(await bot.say(line))
    assert len(bot.sent) == 1
    assert bot.ran == []


async def test_a_bad_literal_names_the_choices_when_the_form_cannot_help():
    bot = _Bot(_toggle_strict)
    reply = await bot.say("?strict-toggle onn extra")
    (field,) = reply["embed"].fields
    assert "view" not in reply
    assert field.name == "**Seems like you gave me a bad argument:**"
    assert "Choose one of these: `on`, `off`." in field.value


@_command("strict-toggle")
async def _toggle_strict(ctx, state: typing.Literal["on", "off"]):
    return None


async def test_a_server_menu_is_still_declined_in_dms():
    bot = _Bot(_boost, _ban)
    assert _is_bad_argument_embed(await bot.say("?boost two", guild=None))
    # A user is typed as an id there, so that form still opens.
    view = _form(await bot.say("?ban unknwn spam", guild=None))
    assert view.collected == {"target": "unknwn", "reason": "spam"}


async def test_an_unbalanced_quote_is_not_a_bad_argument():
    bot = _Bot(_rename)
    reply = await bot.say('?rename "2 old')
    assert "view" not in reply
    assert reply["embed"].fields[0].name == "**Seems like you did something wrong:**"


# ---------------------------------------------------------------------------
# Only a conversion of the member's own line
# ---------------------------------------------------------------------------


async def test_a_bad_argument_raised_by_the_body_keeps_the_embed():
    """tools.time raises BadArgument and some commands call it from their body,
    where the command may already have done half its work."""

    @_command("announce")
    async def announce(ctx, when: str, *, text: str = None):
        ShortTime(when)

    @_command("bare")
    async def bare(ctx):
        ShortTime("nope")

    bot = _Bot(announce, bare)
    for line in ("?announce soonish", "?announce soonish hello", "?bare"):
        assert _is_bad_argument_embed(await bot.say(line)), line
        assert len(bot.sent) == 1
    assert len(bot.ran) == 3  # once each, never re-run


async def test_a_bad_argument_raised_by_a_check_or_a_hook_keeps_the_embed():
    @_command("guarded")
    async def guarded(ctx, count: int):
        return None

    async def refuse(ctx):
        raise commands.BadArgument("no")

    guarded.before_invoke(refuse)
    bot = _Bot(guarded)
    assert _is_bad_argument_embed(await bot.say("?guarded 2"))

    @_command("checked")
    async def checked(ctx, count: int):
        return None

    checked.add_check(refuse)
    bot = _Bot(checked)
    assert _is_bad_argument_embed(await bot.say("?checked two"))
    assert bot.ran == []


async def test_a_slash_call_never_opens_the_form():
    bot = _Bot(_rename)
    await bot.say("?rename two old")
    (ctx,) = bot.contexts
    error = commands.BadArgument("nope")
    ctx.interaction = object()
    assert await ac.start(ctx, error) is False
    ctx.interaction = None
    assert await ac.start(ctx, error) is True


# ---------------------------------------------------------------------------
# Correcting it: errors clear, nothing runs early, no loop, one token
# ---------------------------------------------------------------------------


@_command("wide")
async def _wide(
    ctx, a: str, b: str, c: str, d: str, e: str, f: int, g: discord.Member, *, h: str = None
):
    return None


async def test_the_prompt_opens_on_the_page_of_the_faulty_field():
    bot = _Bot(_wide)
    view = _form(await bot.say("?wide 1 2 3 4 5 six Bob the end"))
    assert view.page == 1

    await _submit(view, f="6")

    assert bot.ran == [(("1", "2", "3", "4", "5", 6, BOB), {"h": "the end"})]


async def test_an_error_on_another_page_blocks_the_run():
    bot = _Bot(_wide)
    view = _form(await bot.say("?wide 1 2 3 4 5 six Bob"))

    await _submit(view, page=0)  # an older modal of the first page

    assert bot.ran == []
    assert view.page == 1 and view.primary.label == "Fix"


async def test_a_flag_stands_while_its_new_value_is_being_checked(monkeypatch):
    """Two submits can race: the check may await Discord."""
    bot = _Bot(_wide)
    view = _form(await bot.say("?wide 1 2 3 4 5 six Bob"))
    seen = []

    async def slow(ctx, converter, argument, param):
        seen.append(dict(view.errors))
        return 6

    monkeypatch.setattr(ac.commands, "run_converters", slow)
    await view._check_page(1)

    assert seen and all("f" in flags for flags in seen)
    assert view.errors == {}


async def test_a_required_menu_left_empty_cannot_run():
    bot = _Bot(_kick)
    view = _form(await bot.say("?kick nobody spam"))
    menu = ac._CompletionModal(view, 0).inputs[0][1]
    assert menu.required and menu.min_values == 1  # Discord blocks it...

    modal = ac._CompletionModal(view, 0)
    modal.inputs[0][1]._values = []
    modal.inputs[1][1]._value = "spam"
    await modal.on_submit(
        types.SimpleNamespace(response=_Response(), user=types.SimpleNamespace(id=AUTHOR_ID))
    )
    assert bot.ran == [] and view.finished is False  # ...and so do we


async def test_a_fixed_run_is_counted(monkeypatch):
    usage = ac.UsageCounter("opened", "run", "cancelled", "timed_out", "fixed", "fallback")
    monkeypatch.setattr(ac, "counters", usage)
    bot = _Bot(_kick)
    await bot.say("?kick nobody")  # opened, never submitted
    view = _form(await bot.say("?kick nobody spam"))
    await _submit(view, target=BOB)
    stats = usage.stats()
    assert (stats["opened"], stats["run"], stats["fixed"]) == (2, 1, 1)


async def test_a_rebuilt_line_that_still_fails_gets_the_embed_not_a_second_form():
    bot = _Bot(_kick)
    view = _form(await bot.say("?kick nobody spam"))
    bot.sent.clear()

    await _submit(view, target=_member(444444444444444444, "Left"))

    assert bot.ran == []
    assert len(bot.sent) == 1
    assert _is_bad_argument_embed(bot.sent[0][1])


async def test_correcting_an_argument_costs_one_token_and_never_more_uses():
    """Rate 2: the failed attempt is refunded once, so two uses, not three."""

    @_command("limited")
    async def limited(ctx, count: int):
        return None

    limited._buckets = commands.CooldownMapping.from_cooldown(
        2, 3600.0, commands.BucketType.user
    )
    bot = _Bot(limited)
    for at in (0, 5):
        view = _form(await bot.say("?limited two", at=at))
        await _submit(view, count="2")
    assert len(bot.ran) == 2

    reply = await bot.say("?limited two", at=10)
    assert "view" not in reply
    assert reply["embed"].fields[0].name == "**Seems like you are on cooldown:**"
    assert len(bot.ran) == 2


# ---------------------------------------------------------------------------
# What a parsed value is kept as
# ---------------------------------------------------------------------------


class _Shade(enum.Enum):
    dark = "d"
    light = "l"


@_command("paint")
async def _paint(ctx, a: str, b: str, c: str, d: str, shade: _Shade, size: int):
    return None


async def test_a_parsed_enum_is_typed_back_by_value():
    """Its page is not shown again when the fault is on a later one."""
    bot = _Bot(_paint)
    view = _form(await bot.say("?paint 1 2 3 4 l big"))
    assert view.page == 1 and view.collected["shade"] == "l"

    await _submit(view, size="3")

    assert bot.ran == [(("1", "2", "3", "4", _Shade.light, 3), {})]


async def test_a_choice_the_menu_does_not_list_is_not_kept():
    view = ac._CompletionView(
        types.SimpleNamespace(command=_toggle, prefix="?", author=_Author()),
        ac._build_fields(_toggle),
    )
    assert view.keep(view.fields[0], "maybe") is False
    assert view.provided == set()
    assert view.keep(view.fields[0], "On") is True
    assert list(view.collected.values()) == ["on"]


@pytest.mark.parametrize("fails", [False, True])
async def test_the_prompt_goes_only_when_the_command_answered(fails):
    @_command("repeat")
    async def repeat(ctx, times: int):
        pass

    bot = _Bot(repeat)
    view = (await bot.say("?repeat many"))["view"]
    view.message = _Prompt()
    if fails:

        async def broken(_ctx):
            raise RuntimeError("no answer")

        bot.invoke = broken
    await _submit(view, times="3")
    assert view.message.deleted is not fails
    if fails:
        assert "Something went wrong" in view.message.edits[-1]["content"]


@_command("status")
async def _status(ctx, status: str, *, title: str):
    pass


@pytest.mark.parametrize("typed, kept", [("completed", "COMPLETED"), ("watching", "watching")])
async def test_a_word_the_menu_does_not_list_still_opens_the_form(typed, kept, monkeypatch):
    listed = [("Done", "COMPLETED"), ("Soon", "PLANNING")]
    monkeypatch.setattr(ac, "_choices", lambda _c, name, _a: listed if name == "status" else None)
    bot = _Bot(_status)
    view = (await bot.say(f"?status {typed}"))["view"]
    assert view.collected == {"status": kept}
    view.message = _Prompt()
    await _submit(view, title="Frieren")
    assert bot.ran[-1] == ((kept,), {"title": "Frieren"})
