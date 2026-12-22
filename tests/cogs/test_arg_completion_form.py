"""The completion prompt's single modal form: fields, labels, pages, submit.

A missing argument used to produce an embed with message select menus plus a
"Fill in" modal for the rest and a "Run" button. It is now ONE form: the prompt
keeps a single primary button (Complete, then Continue on later pages) and
Cancel, the button opens a modal with one Label per parameter, and a command
with more than five parameters is collected over several modal pages.

The pure helpers are tested directly; the view flow runs on real discord.py ui
objects with a fake interaction and a fake bot that records what was invoked.
"""

import itertools
import types

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.system import arg_completion as ac
from tools.time import ShortTime

AUTHOR_ID = 4242
# Unique message ids: a completed run marks its message id in-flight for good.
_MESSAGE_IDS = itertools.count(10_000)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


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

    async def send_modal(self, modal):
        self.calls.append(("send_modal", modal))
        self._done = True

    async def defer(self, **kwargs):
        self.calls.append(("defer", kwargs))
        self._done = True


def _interaction():
    return types.SimpleNamespace(
        response=_Response(), user=types.SimpleNamespace(id=AUTHOR_ID)
    )


class _Bot:
    def __init__(self):
        self.invoked = []

    async def get_context(self, message):
        return types.SimpleNamespace(command=None, content=message.content)

    async def invoke(self, ctx):
        self.invoked.append(ctx.content)


def _ctx(command, guild=True):
    return types.SimpleNamespace(
        command=command,
        prefix="?",
        author=types.SimpleNamespace(id=AUTHOR_ID),
        guild=object() if guild else None,
        message=types.SimpleNamespace(id=next(_MESSAGE_IDS), content="?" + command.qualified_name),
        bot=_Bot(),
        args=[],
        kwargs={},
    )


def _labels(modal):
    return [child for child in modal.children if isinstance(child, discord.ui.Label)]


def _fill(modal, values):
    """Simulate the member typing ``values`` (by field name) into a modal page."""
    for field, component in modal.inputs:
        if field.name not in values:
            continue
        value = values[field.name]
        if isinstance(component, discord.ui.TextInput):
            component._value = value
        else:
            component._values = [] if value is None else [value]


# ---------------------------------------------------------------------------
# Commands used as fixtures
# ---------------------------------------------------------------------------


@commands.command(name="note")
async def _note(ctx, title: str, *, body: str):  # pragma: no cover - never run
    return None


@commands.command(name="wide")
async def _wide(
    ctx, a: str, b: str, c: str, d: str, e: str, f: str, g: str = None
):  # pragma: no cover - never run
    return None


@commands.hybrid_command(name="warnish")
@app_commands.describe(member="The member to warn.")
async def _warnish(
    ctx, member: discord.Member, *, reason: str
):  # pragma: no cover - never run
    return None


@commands.command(name="described")
async def _described(
    ctx, target: str = commands.parameter(description="What to look up.")
):  # pragma: no cover - never run
    return None


@commands.command(name="filterish")
async def _filterish(
    ctx, *, preset: str, save_as_default: bool = False
):  # pragma: no cover - never run
    return None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_display_name_reads_like_a_title():
    assert ac._display_name("save_as_default") == "Save as default"
    assert ac._display_name("member") == "Member"
    assert ac._display_name("_") == "_"


def test_label_text_marks_optional_fields_and_fits_discord():
    required = ac._Field("reason", "text", True, True, None)
    optional = ac._Field("reason", "text", False, True, None)
    long = ac._Field("x" * 80, "text", False, False, None)

    assert ac._label_text(required) == "Reason"
    assert ac._label_text(optional) == "Reason (optional)"
    assert len(ac._label_text(long)) <= 45


def test_label_description_is_translated_and_clipped(monkeypatch):
    monkeypatch.setattr(ac, "_", lambda text: "tr:" + text)
    field = ac._Field("member", "member", True, False, None, description="d" * 200)

    text = ac._label_description(field)

    assert text.startswith("tr:d")
    assert len(text) <= 100
    assert ac._label_description(ac._Field("x", "text", True, False, None)) is None


def test_a_hybrid_description_comes_from_its_slash_side():
    fields = {f.name: f for f in ac._build_fields(_warnish)}
    assert fields["member"].description == "The member to warn."
    # Undescribed: discord.py's "…" placeholder is not a description.
    assert fields["reason"].description is None


def test_a_prefix_parameter_description_is_used_too():
    (field,) = ac._build_fields(_described)
    assert field.description == "What to look up."


def test_nothing_after_the_rest_parameter_is_offered():
    """discord.py stops at the first keyword-only parameter, so a token for a
    later one would be swallowed into the rest text."""
    assert [f.name for f in ac._build_fields(_filterish)] == ["preset"]


def test_paginate_splits_into_modal_sized_pages():
    fields = ac._build_fields(_wide)
    pages = ac._paginate(fields)
    assert [len(page) for page in pages] == [5, 2]
    assert [f for page in pages for f in page] == fields


# ---------------------------------------------------------------------------
# The modal
# ---------------------------------------------------------------------------


async def test_the_modal_puts_one_label_per_field_with_the_right_component():
    view = ac._CompletionView(_ctx(_warnish), ac._build_fields(_warnish))
    modal = ac._CompletionModal(view, 0)

    labels = _labels(modal)
    assert [label.text for label in labels] == ["Member", "Reason"]
    assert labels[0].description == "The member to warn."
    assert isinstance(labels[0].component, discord.ui.UserSelect)
    assert labels[0].component.required is True
    assert isinstance(labels[1].component, discord.ui.TextInput)
    assert labels[1].component.style is discord.TextStyle.paragraph

    payload = modal.to_dict()
    assert len(payload["title"]) <= 45
    assert len(payload["components"]) <= 5
    for component in payload["components"]:
        assert component["type"] == discord.ComponentType.label.value
        assert len(component["label"]) <= 45
        assert len(component.get("description", "")) <= 100


async def test_a_bool_becomes_a_yes_no_select_and_an_optional_select_may_stay_empty():
    @commands.command(name="flag")
    async def flag(ctx, name: str, on: bool = None):  # pragma: no cover
        return None

    view = ac._CompletionView(_ctx(flag), ac._build_fields(flag))
    view.set_value(view.fields[1], True)
    select = _labels(ac._CompletionModal(view, 0))[1].component

    assert isinstance(select, discord.ui.Select)
    assert [o.value for o in select.options] == ["true", "false"]
    assert [o.default for o in select.options] == [True, False]
    assert select.min_values == 0


async def test_prefilled_values_show_up_as_defaults():
    view = ac._CompletionView(_ctx(_warnish), ac._build_fields(_warnish))
    member = types.SimpleNamespace(id=55, mention="<@55>")
    view.set_value(view.fields[0], member)
    view.set_value(view.fields[1], "spam")

    select, text = (label.component for label in _labels(ac._CompletionModal(view, 0)))

    assert [d.id for d in select.default_values] == [55]
    assert text.default == "spam"


async def test_a_long_command_pages_and_the_title_shows_where_you_are():
    view = ac._CompletionView(_ctx(_wide), ac._build_fields(_wide))

    first = ac._CompletionModal(view, 0)
    second = ac._CompletionModal(view, 1)

    assert len(_labels(first)) == 5
    assert [label.text for label in _labels(second)] == ["F", "G (optional)"]
    assert first.title.endswith("(1/2)")
    assert second.title.endswith("(2/2)")


# ---------------------------------------------------------------------------
# The flow
# ---------------------------------------------------------------------------


async def test_the_prompt_has_one_primary_button_and_cancel():
    view = ac._CompletionView(_ctx(_warnish), ac._build_fields(_warnish))
    labels = [child.label for child in view.children]
    assert labels == ["Complete", "Cancel"]


async def test_pressing_the_button_opens_the_current_page():
    view = ac._CompletionView(_ctx(_wide), ac._build_fields(_wide))
    view.page = 1
    interaction = _interaction()

    await view.primary.callback(interaction)

    ((kind, modal),) = interaction.response.calls
    assert kind == "send_modal"
    assert isinstance(modal, ac._CompletionModal)
    assert modal.page == 1


async def test_two_pages_are_collected_then_the_rebuilt_line_is_invoked():
    ctx = _ctx(_wide)
    view = ac._CompletionView(ctx, ac._build_fields(_wide))

    first = ac._CompletionModal(view, 0)
    _fill(first, {"a": "1", "b": "2", "c": "three words", "d": "4", "e": "5"})
    await first.on_submit(_interaction())

    assert view.page == 1
    assert view.primary.label == "Continue"
    assert not ctx.bot.invoked

    second = ac._CompletionModal(view, 1)
    _fill(second, {"f": "6", "g": ""})
    await second.on_submit(_interaction())

    assert ctx.bot.invoked == ['?wide 1 2 "three words" 4 5 6']
    assert view.finished is True
    assert ctx.message.content == "?wide"  # the shared message is restored


async def test_a_single_page_runs_straight_from_the_modal():
    ctx = _ctx(_note)
    view = ac._CompletionView(ctx, ac._build_fields(_note))
    modal = ac._CompletionModal(view, 0)
    _fill(modal, {"title": "Groceries", "body": "milk, eggs"})

    await modal.on_submit(_interaction())

    assert ctx.bot.invoked == ["?note Groceries milk, eggs"]


async def test_clearing_an_optional_prefill_drops_it_from_the_line():
    @commands.command(name="opt")
    async def opt(ctx, name: str, extra: str = None):  # pragma: no cover
        return None

    ctx = _ctx(opt)
    view = ac._CompletionView(ctx, ac._build_fields(opt))
    view.set_value(view.fields[1], "old")
    modal = ac._CompletionModal(view, 0)
    _fill(modal, {"name": "n", "extra": "   "})

    await modal.on_submit(_interaction())

    assert ctx.bot.invoked == ["?opt n"]


async def test_a_submit_after_the_prompt_ended_runs_nothing():
    ctx = _ctx(_note)
    view = ac._CompletionView(ctx, ac._build_fields(_note))
    modal = ac._CompletionModal(view, 0)
    view.finished = True  # timed out or cancelled while the modal was open
    _fill(modal, {"title": "t", "body": "b"})
    interaction = _interaction()

    await modal.on_submit(interaction)

    assert ctx.bot.invoked == []
    ((kind, _args, kwargs),) = interaction.response.calls
    assert kind == "send_message" and kwargs["ephemeral"] is True


async def test_a_racing_second_submit_cannot_run_the_command_twice():
    ctx = _ctx(_note)
    view = ac._CompletionView(ctx, ac._build_fields(_note))
    first, second = ac._CompletionModal(view, 0), ac._CompletionModal(view, 0)
    _fill(first, {"title": "t", "body": "b"})
    _fill(second, {"title": "t", "body": "b"})

    await first.on_submit(_interaction())
    await second.on_submit(_interaction())

    assert ctx.bot.invoked == ["?note t b"]


async def test_a_missing_required_value_sends_the_member_back_to_its_page():
    ctx = _ctx(_wide)
    view = ac._CompletionView(ctx, ac._build_fields(_wide))
    view.page = 1
    second = ac._CompletionModal(view, 1)
    _fill(second, {"f": "6"})  # page one was never filled

    await second.on_submit(_interaction())

    assert ctx.bot.invoked == []
    assert view.page == 0
    assert view.primary.label == "Complete"


async def test_only_the_author_may_use_the_prompt():
    view = ac._CompletionView(_ctx(_note), ac._build_fields(_note))
    stranger = _interaction()
    stranger.user = types.SimpleNamespace(id=1)
    stranger.client = None
    stranger.guild_id = None
    stranger.locale = None
    stranger.guild_locale = None

    assert await view.interaction_check(stranger) is False


# ---------------------------------------------------------------------------
# start()
# ---------------------------------------------------------------------------


async def test_start_still_declines_entity_menus_in_dms():
    assert await ac.start(_ctx(_warnish, guild=False), None) is False


async def test_start_sends_a_single_prompt_for_a_long_command():
    ctx = _ctx(_wide)
    sent = {}

    async def send(**kwargs):
        sent.update(kwargs)
        return object()

    ctx.send = send

    assert await ac.start(ctx, None) is True
    assert isinstance(sent["view"], ac._CompletionView)
    assert len(sent["view"].pages) == 2
    assert len(sent["embed"].fields) == 7


@pytest.mark.parametrize("prefilled", [True, False])
async def test_start_prefills_what_was_already_typed(prefilled):
    ctx = _ctx(_note)
    ctx.args = [ctx, "Groceries"] if prefilled else [ctx]
    sent = {}

    async def send(**kwargs):
        sent.update(kwargs)
        return object()

    ctx.send = send
    await ac.start(ctx, None)

    assert ("title" in sent["view"].provided) is prefilled


async def test_start_declines_a_parsed_value_it_cannot_type_back():
    """A duration parsed before the gap is an object whose str() is its repr:
    the rebuilt line would carry "<tools.time.ShortTime object at ...>"."""

    @commands.command(name="mute")
    async def mute(ctx, duration: ShortTime, *, reason: str):  # pragma: no cover
        return None

    ctx = _ctx(mute)
    ctx.args = [ctx, ShortTime("10m")]

    assert await ac.start(ctx, None) is False


@pytest.mark.parametrize("typed", ["two\nlines", ""])
async def test_start_declines_a_parsed_text_no_token_spells(typed):
    ctx = _ctx(_note)
    ctx.args = [ctx, typed]

    assert await ac.start(ctx, None) is False
