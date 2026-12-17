"""Which modal component the completion form uses for each parameter type.

Fixed choices (Literal, Enum, slash choices) become a select of their options,
channel unions a ChannelSelect narrowed to every member's types, numbers and
durations a text box that says what it expects, a discord.User a text box for
an id (a UserSelect could only reach the server's members), and a command with
a discord.Attachment is left to the usage message because a file cannot ride
on a rebuilt text line.

Everything runs on real ``commands.Command`` objects so the annotations arrive
exactly as discord.py normalises them (``X | None`` included).
"""

import enum
import itertools
import types
import typing

import discord
from discord import app_commands
from discord.ext import commands

from cogs.system import arg_completion as ac
from tools.time import ShortTime

_MESSAGE_IDS = itertools.count(20_000)


def _fields(command):
    return {field.name: field for field in ac._build_fields(command)}


def _view(command):
    ctx = types.SimpleNamespace(
        command=command,
        prefix="?",
        author=types.SimpleNamespace(id=1),
        guild=object(),
        message=types.SimpleNamespace(id=next(_MESSAGE_IDS), content="?x"),
        bot=None,
        args=[],
        kwargs={},
    )
    return ac._CompletionView(ctx, ac._build_fields(command))


def _components(command):
    modal = ac._CompletionModal(_view(command), 0)
    return {field.name: component for field, component in modal.inputs}


class _Colour(enum.Enum):
    red = "r"
    blue = "b"


@commands.command(name="kinds")
async def _kinds(
    ctx,
    state: typing.Literal["on", "off"],
    colour: _Colour,
    where: typing.Union[discord.TextChannel, discord.Thread],
    count: int,
    period: typing.Literal["weekly", "monthly"] | None = None,
    *,
    note: str,
):  # pragma: no cover - never run
    return None


@commands.command(name="numbers")
async def _numbers(
    ctx,
    day: commands.Range[int, 1, 31],
    floor: commands.Range[int, 5, None],
    ratio: float,
    duration: ShortTime,
    target: discord.User,
):  # pragma: no cover - never run
    return None


@commands.hybrid_command(name="order")
@app_commands.describe(order="Play it shuffled or in order.")
@app_commands.choices(
    order=[
        app_commands.Choice(name="Shuffle", value="shuffle"),
        app_commands.Choice(name="In order", value="order"),
    ]
)
async def _order(ctx, order: str, *, playlist: str):  # pragma: no cover
    return None


@commands.command(name="upload")
async def _upload(ctx, name: str, file: discord.Attachment):  # pragma: no cover
    return None


# ---------------------------------------------------------------------------
# Field kinds
# ---------------------------------------------------------------------------


def test_fixed_choices_become_choice_fields():
    fields = _fields(_kinds)

    assert fields["state"].kind == "choice"
    assert fields["state"].choices == [("on", "on"), ("off", "off")]
    # ``X | None`` arrives as typing.Union and is unwrapped like Optional[X].
    assert fields["period"].kind == "choice"
    assert fields["colour"].choices == [("red", "r"), ("blue", "b")]


def test_slash_choices_of_a_hybrid_command_are_used():
    field = _fields(_order)["order"]
    assert field.kind == "choice"
    assert field.choices == [("Shuffle", "shuffle"), ("In order", "order")]


def test_more_choices_than_a_select_holds_stay_a_text_box():
    many = typing.Literal[tuple(str(n) for n in range(26))]

    @commands.command(name="many")
    async def many_cmd(ctx, pick: many):  # pragma: no cover
        return None

    field = _fields(many_cmd)["pick"]
    assert field.kind == "text"
    assert field.choices is None


def test_a_channel_union_is_a_channel_select_over_every_member():
    field = _fields(_kinds)["where"]
    assert field.kind == "channel"
    assert field.channel_types == [
        discord.ChannelType.text,
        discord.ChannelType.news,
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
    ]


def test_a_union_with_an_unnarrowed_channel_allows_any_channel():
    @commands.command(name="anych")
    async def anych(
        ctx, where: typing.Union[discord.TextChannel, discord.abc.GuildChannel]
    ):  # pragma: no cover
        return None

    field = _fields(anych)["where"]
    assert field.kind == "channel"
    assert field.channel_types is None


def test_a_user_is_a_picker_plus_an_id_box_and_takes_two_slots():
    fields = ac._build_fields(_numbers)
    assert fields[-1].kind == "user"
    # day, floor, ratio, duration fill four slots; the user needs two more.
    assert [[f.name for f in page] for page in ac._paginate(fields)] == [
        ["day", "floor", "ratio", "duration"],
        ["target"],
    ]


# ---------------------------------------------------------------------------
# Hints
# ---------------------------------------------------------------------------


def test_text_boxes_say_what_they_expect():
    fields = _fields(_numbers)
    assert ac._hint(fields["day"]) == "A number from 1 to 31"
    assert ac._hint(fields["floor"]) == "A number, at least 5"
    assert ac._hint(fields["ratio"]) == "A number"
    assert ac._hint(fields["duration"]) == "A duration, e.g. 10m, 2h, 1d"
    assert ac._hint(fields["target"]) == "A user ID or @mention"
    assert ac._hint(_fields(_kinds)["count"]) == "A whole number"
    assert ac._hint(_fields(_kinds)["note"]) is None


def test_a_member_or_user_union_hints_at_an_id():
    @commands.command(name="cases")
    async def cases(ctx, member: discord.Member | discord.User = None):  # pragma: no cover
        return None

    assert ac._hint(_fields(cases)["member"]) == "A user ID or @mention"


async def test_the_hint_is_the_description_when_nothing_is_described():
    modal = ac._CompletionModal(_view(_numbers), 0)
    day = modal.children[0]

    assert day.text == "Day"
    assert day.description == "A number from 1 to 31"
    # The description already carries the hint, so no placeholder repeats it.
    assert day.component.placeholder is None


async def test_the_hint_moves_to_the_placeholder_under_a_real_description():
    @commands.hybrid_command(name="remindish")
    @app_commands.describe(duration="When to remind you.")
    async def remindish(ctx, duration: ShortTime, *, text: str):  # pragma: no cover
        return None

    modal = ac._CompletionModal(_view(remindish), 0)
    duration_label = modal.children[0]

    assert duration_label.description == "When to remind you."
    assert duration_label.component.placeholder == "A duration, e.g. 10m, 2h, 1d"


# ---------------------------------------------------------------------------
# Components and values
# ---------------------------------------------------------------------------


async def test_each_kind_gets_its_component():
    components = _components(_kinds)

    assert isinstance(components["state"], discord.ui.Select)
    assert [o.value for o in components["state"].options] == ["on", "off"]
    assert components["state"].min_values == 1
    assert isinstance(components["period"], discord.ui.Select)
    assert components["period"].min_values == 0  # optional: may stay empty
    assert isinstance(components["where"], discord.ui.ChannelSelect)
    assert discord.ChannelType.public_thread in components["where"].channel_types
    assert isinstance(components["count"], discord.ui.TextInput)


async def test_a_choice_prefill_is_preselected():
    view = _view(_kinds)
    view.set_value(view.fields[0], "off")
    modal = ac._CompletionModal(view, 0)
    select = modal.inputs[0][1]

    assert [o.default for o in select.options] == [False, True]


async def test_a_chosen_option_is_rebuilt_as_its_value():
    invoked = []

    class _Bot:
        async def get_context(self, message):
            return types.SimpleNamespace(command=None, content=message.content)

        async def invoke(self, ctx):
            invoked.append(ctx.content)

    view = _view(_order)
    view.ctx.bot = _Bot()
    modal = ac._CompletionModal(view, 0)
    order, playlist = (component for _field, component in modal.inputs)
    order._values = ["order"]
    playlist._value = "chill mix"

    await modal.on_submit(
        types.SimpleNamespace(
            response=types.SimpleNamespace(
                edit_message=_noop, is_done=lambda: True, defer=_noop
            )
        )
    )

    assert invoked == ["?order order chill mix"]


async def _noop(*args, **kwargs):
    return None


async def test_a_command_with_an_attachment_falls_back_to_usage():
    ctx = types.SimpleNamespace(
        command=_upload,
        prefix="?",
        author=types.SimpleNamespace(id=1),
        guild=object(),
        message=types.SimpleNamespace(id=next(_MESSAGE_IDS), content="?upload"),
    )

    async def send(**kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("no prompt for an attachment command")

    ctx.send = send

    assert await ac.start(ctx, None) is False


# ---------------------------------------------------------------------------
# discord.User: a member picker plus an id box
# ---------------------------------------------------------------------------


@commands.command(name="banish")
async def _banish(ctx, target: discord.User, *, reason: str = None):  # pragma: no cover
    return None


class _RecordingBot:
    def __init__(self):
        self.invoked = []

    async def get_context(self, message):
        return types.SimpleNamespace(command=None, content=message.content)

    async def invoke(self, ctx):
        self.invoked.append(ctx.content)


def _interaction():
    calls = []

    async def record(*args, **kwargs):
        calls.append((args, kwargs))

    return types.SimpleNamespace(
        calls=calls,
        response=types.SimpleNamespace(
            edit_message=record, send_message=record, defer=record, is_done=lambda: True
        ),
    )


def _member(user_id):
    member = object.__new__(discord.Member)
    member._user = types.SimpleNamespace(id=user_id)
    return member


async def test_the_user_field_draws_a_picker_and_an_id_box():
    modal = ac._CompletionModal(_view(_banish), 0)
    pick_label, id_label, _reason = modal.children

    assert pick_label.text == "Target"
    assert isinstance(pick_label.component, discord.ui.UserSelect)
    assert pick_label.component.min_values == 0
    assert pick_label.component.required is False
    assert id_label.text == "Or a user ID"
    assert isinstance(id_label.component, discord.ui.TextInput)
    assert id_label.component.required is False
    assert id_label.component.placeholder == "A user ID or @mention"
    assert len(modal.to_dict()["components"]) == 3


async def test_a_typed_id_wins_over_the_picker():
    view = _view(_banish)
    view.ctx.bot = _RecordingBot()
    modal = ac._CompletionModal(view, 0)
    (_f, (pick, typed)), (_g, reason) = modal.inputs
    pick._values = [_member(1)]
    typed._value = " 80351110224678912 "
    reason._value = "spam"

    await modal.on_submit(_interaction())

    assert view.ctx.bot.invoked == ["?banish 80351110224678912 spam"]


async def test_the_picked_member_is_used_when_no_id_is_typed():
    view = _view(_banish)
    view.ctx.bot = _RecordingBot()
    modal = ac._CompletionModal(view, 0)
    (_f, (pick, typed)), _reason = modal.inputs
    pick._values = [_member(42)]
    typed._value = ""

    await modal.on_submit(_interaction())

    assert view.ctx.bot.invoked == ["?banish 42"]


async def test_a_required_user_with_neither_stays_on_its_page():
    view = _view(_banish)
    view.ctx.bot = _RecordingBot()
    modal = ac._CompletionModal(view, 0)
    (_f, (pick, typed)), _reason = modal.inputs
    pick._values = []
    typed._value = ""

    await modal.on_submit(_interaction())

    assert view.ctx.bot.invoked == []
    assert view.finished is False
    assert view.page == 0


async def test_a_prefilled_member_goes_to_the_picker_and_an_id_to_the_box():
    view = _view(_banish)
    view.set_value(view.fields[0], _member(42))
    pick, typed = ac._CompletionModal(view, 0).inputs[0][1]
    assert [d.id for d in pick.default_values] == [42]
    assert typed.default is None

    view.set_value(view.fields[0], "123")
    pick, typed = ac._CompletionModal(view, 0).inputs[0][1]
    assert pick.default_values == []
    assert typed.default == "123"


async def test_in_dms_a_user_is_just_a_text_box():
    ctx = types.SimpleNamespace(
        command=_banish,
        prefix="?",
        author=types.SimpleNamespace(id=1),
        guild=None,
        message=types.SimpleNamespace(id=next(_MESSAGE_IDS), content="?banish"),
        args=[],
        kwargs={},
    )
    sent = {}

    async def send(**kwargs):
        sent.update(kwargs)
        return object()

    ctx.send = send

    assert await ac.start(ctx, None) is True
    modal = ac._CompletionModal(sent["view"], 0)
    assert isinstance(modal.inputs[0][1], discord.ui.TextInput)
    assert modal.children[0].description == "A user ID or @mention"
