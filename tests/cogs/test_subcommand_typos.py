"""A mistyped subcommand under a correctly typed prefix group.

discord.py runs the group body when the word after a group names no
subcommand, so "?music sekk 1:30" used to print the music help. Detection
(``suggestions.mistyped_subcommand`` + ``unknown_subcommand``) runs against
REAL discord.py groups and a real StringView; ``Yasuho.invoke`` and the error
handler are driven with stand-ins. The census at the bottom walks every cog.
"""

import importlib
import inspect
import pkgutil
import types

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

import core

import cogs
from cogs.system import errors, suggestions

AUTHOR_ID = 4242


async def _noop(ctx, *args):  # pragma: no cover - never invoked
    return None


async def _body(ctx):  # pragma: no cover - a group without parameters
    return None


async def _with_question(ctx, *, question: str):  # pragma: no cover
    return None


def _cmd(name, *, aliases=(), checks=()):
    command = commands.Command(_noop, name=name, aliases=list(aliases))
    command.checks.extend(checks)
    return command


def _group(name, children, *, callback=_body, hidden=False, checks=(), iwc=True):
    group = commands.Group(
        callback, name=name, hidden=hidden, invoke_without_command=iwc
    )
    group.checks.extend(checks)
    for child in children:
        group.add_command(child)
    return group


def _music():
    return _group(
        "music",
        [_cmd("seek"), _cmd("shuffle"), _cmd("play", aliases=["p"])],
    )


def _levelconfig():
    xp = _group("xp", [_cmd("set"), _cmd("reset")])
    return _group("levelconfig", [xp, _cmd("show")])


# The commands of their own that the word after a group may name.
_TOP = {"play": _cmd("play"), "ban": _cmd("ban"), "secret": _cmd("secret"), "help": _cmd("help")}
_TOP["secret"].hidden = True


def _refuse(_ctx):
    return False


def _ctx(top, content, *, interaction=None):
    """A context positioned the way get_context leaves it: after the name."""
    view = StringView(content)
    view.skip_string("?")
    invoked = view.get_word()

    async def can_run(_ctx):
        return True

    return types.SimpleNamespace(
        bot=types.SimpleNamespace(can_run=can_run, get_command=_TOP.get),
        command=top,
        invoked_with=invoked,
        interaction=interaction,
        view=view,
        prefix="?",
        clean_prefix="?",
        author=types.SimpleNamespace(
            id=AUTHOR_ID,
            display_avatar=types.SimpleNamespace(url="https://example.com/a.png"),
        ),
        guild=None,
        message=types.SimpleNamespace(
            id=9001, content=content, created_at=discord.utils.utcnow()
        ),
    )


async def _typo(top, content):
    ctx = _ctx(top, content)
    found = suggestions.mistyped_subcommand(ctx)
    if found is None:
        return None
    return await suggestions.unknown_subcommand(ctx, *found)


def _picked(error):
    return [(c.qualified_name, r) for c, r in error.picked]


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    ["?music sekk 1:30", "?music seek 1:30", "?music", "?levelconfig xp sett 5"],
)
def test_the_peek_leaves_the_view_exactly_where_it_was(content):
    top = _levelconfig() if "levelconfig" in content else _music()
    ctx = _ctx(top, content)
    ctx.view.previous = 3  # whatever get_context left there
    before = (ctx.view.index, ctx.view.previous)
    suggestions.mistyped_subcommand(ctx)
    assert (ctx.view.index, ctx.view.previous) == before


async def test_a_mistyped_subcommand_offers_the_close_one_with_the_arguments():
    error = await _typo(_music(), "?music sekk 1:30")
    assert isinstance(error, suggestions.UnknownSubcommand)
    assert error.word == "sekk"
    assert error.group.qualified_name == "music"
    assert _picked(error) == [("music seek", " 1:30")]


@pytest.mark.parametrize(
    "content",
    ["?music seek 1:30", "?music p never", "?music", "?music   ",
     "?levelconfig xp set 5", "?levelconfig xp", "?levelconfig show"],
)
def test_an_exact_name_or_alias_is_never_a_typo(content):
    top = _levelconfig() if "levelconfig" in content else _music()
    assert suggestions.mistyped_subcommand(_ctx(top, content)) is None


def test_a_slash_invocation_is_never_intercepted():
    ctx = _ctx(_music(), "?music sekk", interaction=object())
    assert suggestions.mistyped_subcommand(ctx) is None


def test_a_plain_command_is_never_intercepted():
    assert suggestions.mistyped_subcommand(_ctx(_cmd("ban"), "?ban sekk")) is None


@pytest.mark.parametrize(
    "group",
    [
        # Its own parameter: "?poll Shall we go" is a question, not a typo.
        _group("poll", [_cmd("show")], callback=_with_question),
        # The body already ran before the subcommand lookup.
        _group("music", [_cmd("seek")], iwc=False),
        _group("music", [_cmd("seek")], hidden=True),
    ],
)
def test_excluded_groups_are_untouched(group):
    assert suggestions.mistyped_subcommand(_ctx(group, f"?{group.name} sekk")) is None
    assert suggestions.mistyped_subcommand(_ctx(group, f"?{group.name} shwo")) is None


async def test_no_close_subcommand_falls_through():
    ctx = _ctx(_music(), "?music zzzzzz")
    found = suggestions.mistyped_subcommand(ctx)
    assert found is not None
    assert await suggestions.unknown_subcommand(ctx, *found) is None


@pytest.mark.parametrize("word", ["help", "aide", "HELP me please"])
async def test_asking_a_group_for_help_runs_the_group(word):
    assert await _typo(_music(), f"?music {word}") is None


async def test_a_nested_group_is_walked_down_to_the_mistyped_word():
    error = await _typo(_levelconfig(), "?levelconfig xp sett 5")
    assert error.group.qualified_name == "levelconfig xp"
    assert _picked(error) == [("levelconfig xp set", " 5")]


async def test_a_case_only_miss_is_a_typo():
    error = await _typo(_music(), "?music SEEK 1:30")
    assert _picked(error) == [("music seek", " 1:30")]


async def test_only_subcommands_the_member_can_run_are_offered():
    music = _group("music", [_cmd("seek", checks=[_refuse]), _cmd("seen")])
    # "seet" is one edit from both; only the runnable one is offered.
    error = await _typo(music, "?music seet")
    assert _picked(error) == [("music seen", "")]
    music = _group("music", [_cmd("seek", checks=[_refuse])])
    assert await _typo(music, "?music sekk") is None
    # Refused the group itself: nothing.
    music = _group("music", [_cmd("seek")], checks=[_refuse])
    assert await _typo(music, "?music sekk") is None


async def test_the_run_button_rebuilds_the_full_qualified_line():
    error = await _typo(_music(), "?music sekk 1:30")
    view = suggestions.SuggestionView(_ctx(_music(), "?music sekk 1:30"), error.picked)
    assert [b.content for b in view.children] == ["?music seek 1:30"]

    error = await _typo(_levelconfig(), "?levelconfig xp sett 5")
    ctx = _ctx(_levelconfig(), "?levelconfig xp sett 5")
    view = suggestions.SuggestionView(ctx, error.picked)
    assert [b.content for b in view.children] == ["?levelconfig xp set 5"]
    # The rebuilt line names the subcommand exactly: not a typo again.
    for top, line in ((_music(), "?music seek 1:30"),
                      (_levelconfig(), "?levelconfig xp set 5")):
        assert suggestions.mistyped_subcommand(_ctx(top, line)) is None


class _RecordingBot:
    def __init__(self):
        self.invoked = []

    async def get_context(self, message):
        return types.SimpleNamespace(content=message.content)

    async def invoke(self, ctx):
        self.invoked.append(ctx.content)


def _click():
    async def done(**_kwargs):
        return None

    return types.SimpleNamespace(
        user=types.SimpleNamespace(id=AUTHOR_ID),
        response=types.SimpleNamespace(edit_message=done, is_done=lambda: True),
    )


@pytest.mark.parametrize(
    ("top", "line", "expected"),
    [(_music, "?music sekk 1:30", "?music seek 1:30"),
     (_levelconfig, "?levelconfig xp sett 5", "?levelconfig xp set 5")],
)
async def test_run_reinvokes_the_subcommand_with_the_arguments(top, line, expected):
    error = await _typo(top(), line)
    ctx = _ctx(top(), line)
    ctx.bot = _RecordingBot()
    view = suggestions.SuggestionView(ctx, error.picked)
    try:
        await view.children[0].callback(_click())
    finally:
        suggestions._inflight.discard(ctx.message.id)
    assert ctx.bot.invoked == [expected]
    assert ctx.message.content == line  # restored


# ---------------------------------------------------------------------------
# Yasuho.invoke
# ---------------------------------------------------------------------------


def _bot(monkeypatch, *, once_ok=True):
    bot = core.Yasuho.__new__(core.Yasuho)
    calls = {"super": [], "dispatch": [], "once": 0}

    async def can_run(ctx, *, call_once=False):
        assert call_once
        calls["once"] += 1
        return once_ok

    async def super_invoke(self, ctx, /):
        calls["super"].append(ctx)

    bot.can_run = can_run
    bot.dispatch = lambda *args: calls["dispatch"].append(args)
    monkeypatch.setattr(commands.Bot, "invoke", super_invoke)
    return bot, calls


async def test_invoke_dispatches_a_typo_and_skips_the_group_body(monkeypatch):
    bot, calls = _bot(monkeypatch)
    ctx = _ctx(_music(), "?music sekk 1:30")
    await bot.invoke(ctx)
    assert calls["super"] == []
    ((event, got_ctx, error),) = calls["dispatch"]
    assert (event, got_ctx) == ("command_error", ctx)
    assert _picked(error) == [("music seek", " 1:30")]
    assert calls["once"] == 1


@pytest.mark.parametrize(
    "content", ["?music seek 1:30", "?music zzzzzz", "?music"]
)
async def test_invoke_runs_normally_without_a_close_typo(monkeypatch, content):
    bot, calls = _bot(monkeypatch)
    ctx = _ctx(_music(), content)
    index = ctx.view.index
    await bot.invoke(ctx)
    assert calls["super"] == [ctx]
    assert calls["dispatch"] == []
    assert ctx.view.index == index
    # The once-checks are left to super() unless a typo was found.
    assert calls["once"] == (1 if content == "?music zzzzzz" else 0)


async def test_invoke_shows_nothing_to_a_member_refused_by_the_once_checks(monkeypatch):
    bot, calls = _bot(monkeypatch, once_ok=False)
    ctx = _ctx(_music(), "?music sekk 1:30")
    await bot.invoke(ctx)
    assert calls["dispatch"] == []
    assert calls["super"] == [ctx]  # which refuses as usual


async def test_invoke_falls_through_when_detection_breaks(monkeypatch, caplog):
    bot, calls = _bot(monkeypatch)

    def boom(_ctx):
        raise RuntimeError("bug")

    monkeypatch.setattr(suggestions, "mistyped_subcommand", boom)
    ctx = _ctx(_music(), "?music sekk")
    await bot.invoke(ctx)
    assert calls["super"] == [ctx]


# ---------------------------------------------------------------------------
# The error handler
# ---------------------------------------------------------------------------


def _handler(top, content):
    sent = []
    bot = types.SimpleNamespace(
        user=types.SimpleNamespace(name="Yasuho"), on_command_error=None
    )
    cog = errors.Errors(bot)
    ctx = _ctx(top, content)

    async def send(*args, **kwargs):
        sent.append((args, kwargs))
        return "sent-message"

    ctx.send = send
    return cog, ctx, sent


async def test_handler_offers_the_subcommand_with_a_run_button(monkeypatch):
    usage = suggestions.UsageCounter("shown", "run")
    monkeypatch.setattr(suggestions, "counters", usage)
    music = _music()
    # A group-level error handler must not silence the suggestion.
    music.on_error = _noop
    cog, ctx, sent = _handler(music, "?music sekk 1:30")
    error = await _typo(music, "?music sekk 1:30")
    await cog._on_command_error(ctx, error)

    ((_args, kwargs),) = sent
    assert "Invalid command entered" in kwargs["embed"].fields[0].name
    assert kwargs["embed"].fields[0].value.startswith("`?music seek` - ")
    view = kwargs["view"]
    assert [b.content for b in view.children] == ["?music seek 1:30"]
    assert view.message == "sent-message"
    assert view.timeout == 60.0
    assert usage.stats() == {"shown": 1, "run": 0}


async def test_a_reinvoked_line_that_still_mistypes_gets_no_button():
    music = _music()
    cog, ctx, sent = _handler(music, "?music sekk")
    suggestions._remember(ctx.message.id)
    try:
        await cog._on_command_error(ctx, await _typo(music, "?music sekk"))
    finally:
        suggestions._inflight.discard(ctx.message.id)
    ((_args, kwargs),) = sent
    assert "view" not in kwargs


# ---------------------------------------------------------------------------
# Census: every real group with subcommand typos enabled
# ---------------------------------------------------------------------------


def _groups():
    found = {}
    for info in pkgutil.walk_packages(cogs.__path__, "cogs."):
        try:
            module = importlib.import_module(info.name)
        except Exception:
            continue
        for _name, obj in inspect.getmembers(module, inspect.isclass):
            if not (issubclass(obj, commands.Cog) and obj.__module__ == module.__name__):
                continue
            stack = list(getattr(obj, "__cog_commands__", []))
            while stack:
                command = stack.pop()
                if isinstance(command, commands.Group):
                    found[command.qualified_name] = command
                    stack.extend(command.commands)
    return [g for g in found.values() if suggestions.takes_subcommand_typos(g)]


GROUPS = _groups()


def _swap_typo(name):
    """The first adjacent swap that changes the name, or None."""
    for i in range(len(name) - 1):
        if name[i] != name[i + 1]:
            return name[:i] + name[i + 1] + name[i] + name[i + 2:]
    return None


def test_the_census_found_the_groups():
    names = {g.qualified_name for g in GROUPS}
    assert len(names) > 20
    assert {"music", "config"} <= names
    assert "poll" not in names  # it takes a question


CASES = [
    (group, child)
    for group in GROUPS
    for child in group.commands
    if not child.hidden and len(child.name) >= 3
]


@pytest.mark.parametrize(
    ("group", "child"), CASES, ids=[c.qualified_name for _g, c in CASES]
)
def test_a_swapped_letter_in_a_subcommand_ranks_that_subcommand(group, child):
    typo = _swap_typo(child.name)
    if typo is None or typo in group.all_commands:
        pytest.skip("the swap is a no-op or another real name")
    matches = suggestions.match(group.commands, typo, "")
    names = [c.qualified_name for _d, c, _r in matches]
    assert child.qualified_name in names[: suggestions.MAX_SUGGESTIONS]


@pytest.mark.parametrize(
    "group", GROUPS, ids=[g.qualified_name for g in GROUPS]
)
def test_an_exact_subcommand_name_or_alias_is_never_a_typo(group):
    for word, child in group.all_commands.items():
        # A subgroup's own next word would be ITS subcommand: no argument.
        args = "" if isinstance(child, commands.Group) else " x"
        line = f"?{group.qualified_name} {word}{args}"
        top = group.root_parent or group
        assert suggestions.mistyped_subcommand(_ctx(top, line)) is None, line


@pytest.mark.parametrize(
    "group, line, expected",
    [
        # A command of its own, typed after a group.
        ("filters", "?filters play daft punk", ("play", " daft punk")),
        ("filters", "?filters jouer daft punk", ("play", " daft punk")),
        # The argument of the group's usual subcommand.
        ("profile", "?profile <@5>", ("profile view", " <@5>")),
        ("prefix", "?prefix !", ("prefix set", " !")),
        # A hidden command is never offered, and other groups open as before.
        ("filters", "?filters secret", None),
        ("filters", "?filters naruto", None),
    ],
)
async def test_the_words_after_a_group_are_understood(group, line, expected):
    top = _group(group, [_cmd("view"), _cmd("set")])
    error = await _typo(top, line)
    assert (error and _picked(error)) == (expected and [expected])
