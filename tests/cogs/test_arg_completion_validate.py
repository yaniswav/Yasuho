"""Typed values are checked with the command's real converters on submit.

A value that would not convert used to close the prompt, re-invoke the rebuilt
line and dump a usage error. Now the prompt stays open, the faulty field is
flagged (in the embed and in the reopened modal's Label) and every value the
member typed is kept; a good line still runs exactly once.
"""

import datetime
import itertools
import types
import typing

import discord
from discord.ext import commands

from cogs.system import arg_completion as ac
from tools.time import ShortTime

AUTHOR_ID = 4242
_MESSAGE_IDS = itertools.count(50_000)
GOOD_ID = "123456789012345678"
UNKNOWN_ID = "876543210987654321"


class _Response:
    def __init__(self):
        self.calls = []
        self._done = False

    def is_done(self):
        return self._done

    async def edit_message(self, **kwargs):
        self.calls.append(("edit_message", kwargs))
        self._done = True

    async def send_message(self, *args, **kwargs):
        self.calls.append(("send_message", args, kwargs))
        self._done = True

    async def defer(self, **kwargs):
        self.calls.append(("defer", kwargs))
        self._done = True


class _Message:
    def __init__(self):
        self.edits = []
        self.deleted = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)

    async def delete(self):
        self.deleted = True


def _interaction():
    return types.SimpleNamespace(
        response=_Response(), user=types.SimpleNamespace(id=AUTHOR_ID)
    )


class _Bot:
    reminder = None

    def __init__(self):
        self.invoked = []

    def get_user(self, user_id):
        return None

    async def fetch_user(self, user_id):
        if str(user_id) == GOOD_ID:
            return types.SimpleNamespace(id=user_id, mention=f"<@{user_id}>")
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "")

    async def get_context(self, message):
        return types.SimpleNamespace(command=None, content=message.content)

    async def invoke(self, ctx):
        self.invoked.append(ctx.content)


def _ctx(command):
    return types.SimpleNamespace(
        command=command,
        prefix="?",
        author=types.SimpleNamespace(id=AUTHOR_ID),
        guild=object(),
        message=types.SimpleNamespace(
            id=next(_MESSAGE_IDS),
            content="?" + command.qualified_name,
            created_at=datetime.datetime.now(datetime.timezone.utc),
            mentions=[],
        ),
        bot=_Bot(),
        _state=types.SimpleNamespace(_users={}),
        args=[],
        kwargs={},
    )


def _fill(modal, values):
    for field, component in modal.inputs:
        if field.name not in values:
            continue
        if isinstance(component, tuple):
            component[1]._value = values[field.name]
        else:
            component._value = values[field.name]


def _labels(modal):
    return [child for child in modal.children if isinstance(child, discord.ui.Label)]


@commands.command(name="count")
async def _count(ctx, amount: int, *, note: str):  # pragma: no cover - never run
    return None


@commands.command(name="banish")
async def _banish(ctx, user: discord.User, *, reason: str):  # pragma: no cover
    return None


@commands.command(name="mute")
async def _mute(ctx, duration: ShortTime, *, reason: str):  # pragma: no cover
    return None


@commands.command(name="maybe")
async def _maybe(ctx, name: str, limit: typing.Optional[int] = None):  # pragma: no cover
    return None


async def _submit(view, values, page=0):
    modal = ac._CompletionModal(view, page)
    _fill(modal, values)
    interaction = _interaction()
    await modal.on_submit(interaction)
    return interaction


async def _assert_kept_open(command, values, bad_field):
    ctx = _ctx(command)
    view = ac._CompletionView(ctx, ac._build_fields(command))
    view.message = _Message()

    interaction = await _submit(view, values)

    # Nothing ran, the prompt is still live and every value is kept.
    assert ctx.bot.invoked == []
    assert view.finished is False
    assert {name: view.collected[name] for name in values} == values
    assert bad_field in view.errors
    assert view.primary.label == "Fix"
    # The submit is acknowledged before the converter check (which may hit the
    # API), then the prompt is re-rendered in place with the field flagged.
    ((kind, _kwargs),) = interaction.response.calls
    assert kind == "defer"
    embed = view.message.edits[-1]["embed"]
    flagged = [f for f in embed.fields if ":warning:" in f.value]
    assert [f.name for f in flagged] == [ac._display_name(bad_field)]

    # Reopening shows the previous values and flags the faulty field.
    modal = ac._CompletionModal(view, view.page)
    for field, component in modal.inputs:
        box = component[1] if isinstance(component, tuple) else component
        assert box.default == values[field.name]
    descriptions = [label.description or "" for label in _labels(modal)]
    assert sum(d.startswith("Not accepted:") for d in descriptions) == 1
    assert all(len(d) <= 100 for d in descriptions)
    return ctx, view


async def test_a_bad_int_keeps_the_prompt_open():
    await _assert_kept_open(_count, {"amount": "lots", "note": "hi"}, "amount")


async def test_an_unknown_user_id_keeps_the_prompt_open():
    await _assert_kept_open(_banish, {"user": UNKNOWN_ID, "reason": "spam"}, "user")


async def test_a_bad_duration_keeps_the_prompt_open():
    await _assert_kept_open(_mute, {"duration": "soonish", "reason": "spam"}, "duration")


async def test_a_bad_optional_value_is_flagged_not_silently_shifted():
    await _assert_kept_open(_maybe, {"name": "n", "limit": "ten"}, "limit")


async def test_fixing_the_value_runs_the_command_once():
    ctx, view = await _assert_kept_open(
        _count, {"amount": "lots", "note": "hi"}, "amount"
    )

    await _submit(view, {"amount": "3", "note": "hi"})

    assert ctx.bot.invoked == ["?count 3 hi"]
    assert view.errors == {}
    assert view.finished is True


async def test_good_values_run_once():
    for command, values, line in (
        (_count, {"amount": "3", "note": "hi"}, "?count 3 hi"),
        (_banish, {"user": GOOD_ID, "reason": "spam"}, f"?banish {GOOD_ID} spam"),
        (_mute, {"duration": "10m", "reason": "spam"}, "?mute 10m spam"),
    ):
        ctx = _ctx(command)
        view = ac._CompletionView(ctx, ac._build_fields(command))
        await _submit(view, values)
        assert ctx.bot.invoked == [line]


async def test_a_converter_that_crashes_is_left_to_the_real_run():
    class Exploding(commands.Converter):
        async def convert(self, ctx, argument):
            raise RuntimeError(argument)

    @commands.command(name="boom")
    async def boom(ctx, thing: Exploding, *, rest: str):  # pragma: no cover
        return None

    ctx = _ctx(boom)
    view = ac._CompletionView(ctx, ac._build_fields(boom))
    await _submit(view, {"thing": "x", "rest": "y"})

    assert ctx.bot.invoked == ["?boom x y"]


async def test_a_range_error_names_its_own_parameter():
    @commands.command(name="birthday")
    async def birthday(
        ctx, day: commands.Range[int, 1, 31], month: commands.Range[int, 1, 12]
    ):  # pragma: no cover - never run
        return None

    ctx = _ctx(birthday)
    # Where the failed attempt stopped parsing.
    ctx.current_parameter = birthday.clean_params["day"]
    view = ac._CompletionView(ctx, ac._build_fields(birthday))

    await _submit(view, {"day": "3", "month": "may"})

    assert list(view.errors) == ["month"]
    assert view.errors["month"] == "Give me a whole number, like `10`."


def test_the_error_line_is_one_short_line():
    text = ac._error_text(commands.BadArgument("bad\n\n" + "x" * 300))
    assert "\n" not in text and len(text) <= 150
    assert ac._error_text(commands.BadArgument("")) == "That value isn't valid."


def test_greedy_and_optional_converters_are_reduced_or_skipped():
    assert ac._plain_converter(commands.Greedy[discord.Object]) is None
    assert ac._plain_converter(typing.Optional[int]) is int
    union = ac._plain_converter(typing.Optional[typing.Union[discord.Member, discord.User]])
    assert typing.get_args(union) == (discord.Member, discord.User)
    assert ac._plain_converter(int) is int


class _Followup:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


class _RejectingResponse(_Response):
    async def send_modal(self, modal):
        raise discord.HTTPException(
            types.SimpleNamespace(status=400, reason="Bad Request"), "Invalid Form Body"
        )

    async def send_message(self, *args, **kwargs):
        await super().send_message(*args, **kwargs)


async def test_a_rejected_form_falls_back_to_the_usage_line():
    ctx = _ctx(_count)
    view = ac._CompletionView(ctx, ac._build_fields(_count))
    view.message = _Message()
    interaction = types.SimpleNamespace(
        response=_RejectingResponse(),
        followup=_Followup(),
        user=types.SimpleNamespace(id=AUTHOR_ID),
    )

    await view.primary.callback(interaction)

    assert view.finished is True
    assert ctx.bot.invoked == []
    (edit,) = view.message.edits
    assert edit["view"] is None and "?count" in edit["content"]


async def test_a_stale_submit_after_the_defer_follows_up():
    ctx = _ctx(_count)
    view = ac._CompletionView(ctx, ac._build_fields(_count))
    interaction = types.SimpleNamespace(
        response=_Response(),
        followup=_Followup(),
        user=types.SimpleNamespace(id=AUTHOR_ID),
    )
    await interaction.response.defer()

    await view._stale(interaction)

    assert len(interaction.followup.sent) == 1


# --- usage counters ---------------------------------------------------------


def _fresh_usage(monkeypatch):
    usage = ac.UsageCounter("opened", "run", "cancelled", "timed_out", "fixed", "fallback")
    monkeypatch.setattr(ac, "counters", usage)
    return usage


async def test_usage_counts_an_opened_prompt(monkeypatch):
    usage = _fresh_usage(monkeypatch)
    ctx = _ctx(_count)

    async def send(**kwargs):
        return _Message()

    ctx.send = send
    assert await ac.start(ctx, None) is True
    assert usage.stats()["opened"] == 1


async def test_usage_counts_a_run_and_a_fixed_run(monkeypatch):
    usage = _fresh_usage(monkeypatch)
    ctx = _ctx(_count)
    view = ac._CompletionView(ctx, ac._build_fields(_count))
    await _submit(view, {"amount": "3", "note": "hi"})
    assert usage.stats() == {
        "opened": 0, "run": 1, "cancelled": 0, "timed_out": 0, "fixed": 0, "fallback": 0,
    }

    ctx = _ctx(_count)
    view = ac._CompletionView(ctx, ac._build_fields(_count))
    await _submit(view, {"amount": "lots", "note": "hi"})
    assert usage.stats()["run"] == 1  # flagged, not run yet
    await _submit(view, {"amount": "3", "note": "hi"})
    assert ctx.bot.invoked == ["?count 3 hi"]
    assert usage.stats()["run"] == 2
    assert usage.stats()["fixed"] == 1


async def test_usage_counts_cancel_and_timeout_once(monkeypatch):
    usage = _fresh_usage(monkeypatch)
    view = ac._CompletionView(_ctx(_count), ac._build_fields(_count))
    await view.cancel(_interaction())
    await view.on_timeout()  # already finished: not a timeout
    assert usage.stats()["cancelled"] == 1
    assert usage.stats()["timed_out"] == 0

    view = ac._CompletionView(_ctx(_count), ac._build_fields(_count))
    view.message = _Message()
    await view.on_timeout()
    await view.on_timeout()
    assert usage.stats()["timed_out"] == 1


async def test_usage_counts_a_refused_form_as_a_fallback(monkeypatch):
    usage = _fresh_usage(monkeypatch)
    view = ac._CompletionView(_ctx(_count), ac._build_fields(_count))
    view.message = _Message()
    interaction = types.SimpleNamespace(
        response=_RejectingResponse(),
        followup=_Followup(),
        user=types.SimpleNamespace(id=AUTHOR_ID),
    )
    await view.primary.callback(interaction)
    assert usage.stats()["fallback"] == 1
    assert usage.stats()["run"] == 0
