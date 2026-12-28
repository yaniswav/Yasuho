"""The "did you mean" suggestions offered for an unknown prefix command.

Matching (length-aware threshold, aliases, subcommands, dedupe), the can_run
filter and the cap run against REAL discord.py commands; the Run button is
driven with a stand-in bot that records what ``bot.invoke`` received.
"""

import logging
import types

import discord
import pytest
from discord.ext import commands

from tests.test_command_tree_capacity import _tree

from cogs.system import arg_completion, errors, suggestions
from tools import i18n
from tools.formats import fold

AUTHOR_ID = 4242


async def _noop(ctx, *args):  # pragma: no cover - never invoked
    return None


def _cmd(name, *, aliases=(), hidden=False, checks=()):
    command = commands.Command(_noop, name=name, aliases=list(aliases), hidden=hidden)
    for check in checks:
        command.checks.append(check)
    return command


def _group(name, children, *, hidden=False, checks=()):
    group = commands.Group(_noop, name=name, hidden=hidden)
    for check in checks:
        group.checks.append(check)
    for child in children:
        group.add_command(child)
    return group


def _names(matches):
    return [command.qualified_name for _d, command, _r in matches]


# ---------------------------------------------------------------------------
# The threshold
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "allowed"),
    [("4", 1), ("ban", 1), ("play", 1), ("plays", 2), ("shuffles", 2),
     ("blacklists", 3), ("reactionroles", 3)],
)
def test_max_distance_scales_with_the_typed_word(word, allowed):
    assert suggestions.max_distance(word) == allowed


def test_a_short_word_no_longer_matches_every_short_name():
    """The old flat ``< 4`` made "hug" a typo of "ban" (3 edits)."""
    matches = suggestions.match([_cmd("ban"), _cmd("hub")], "hug", "")
    assert _names(matches) == ["hub"]


def test_a_long_word_tolerates_more_slips():
    matches = suggestions.match([_cmd("reactionroles")], "raectionrols", "")
    assert _names(matches) == ["reactionroles"]


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [("plya", "play", 1), ("play", "play", 0), ("", "ban", 3), ("ban", "", 3),
     ("kitten", "sitting", 3), ("ab", "ba", 1), ("ca", "abc", 3)],
)
def test_edit_distance_counts_a_swap_as_one_edit(a, b, expected):
    assert suggestions.edit_distance(a, b) == expected


# ---------------------------------------------------------------------------
# Aliases, subcommands, dedupe
# ---------------------------------------------------------------------------


def test_a_huge_word_never_reaches_the_quadratic_distance(monkeypatch):
    calls = []
    real = suggestions.edit_distance

    def counting(a, b):
        calls.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr(suggestions, "edit_distance", counting)
    music = _group("music", [_cmd("seek")])
    huge = "x" * 2000
    assert suggestions.match([music, _cmd("ban")], huge, " " + huge) == []
    assert suggestions.match([music], "muisc", " " + huge)[0][1] is music
    assert all(a < 100 for a, _b in calls)


def test_split_word_keeps_the_rest_verbatim():
    assert suggestions.split_word('  seek  "1:30"\nnext') == ("seek", '  "1:30"\nnext')
    assert suggestions.split_word("") == ("", "")
    assert suggestions.split_word("solo") == ("solo", "")


def test_an_alias_is_matched_and_offered_under_its_command():
    matches = suggestions.match([_cmd("youtube", aliases=["yt"])], "yr", " add x")
    assert _names(matches) == ["youtube"]
    assert matches[0][2] == " add x"


def test_name_and_alias_matches_dedupe_by_qualified_name():
    matches = suggestions.match([_cmd("play", aliases=["plya"])], "plya", "")
    assert _names(matches) == ["play"]
    assert matches[0][0] == 0


def test_a_valid_group_matches_the_next_word_among_its_subcommands():
    music = _group("music", [_cmd("play"), _cmd("seek")])
    matches = suggestions.match([music], "music", " plya never gonna")
    assert _names(matches) == ["music play"]
    assert matches[0][2] == " never gonna"


def test_a_mistyped_group_and_subcommand_both_match():
    music = _group("music", [_cmd("seek"), _cmd("shuffle")])
    matches = suggestions.match([music], "muisc", " sek 1:30")
    # The subcommand replaces the bare group, with only the arguments left.
    assert _names(matches) == ["music seek"]
    assert matches[0][2] == " 1:30"


def test_a_group_whose_next_word_matches_nothing_is_offered_with_the_rest():
    music = _group("music", [_cmd("seek")])
    matches = suggestions.match([music], "muisc", " zzzzzz")
    assert _names(matches) == ["music"]
    assert matches[0][2] == " zzzzzz"


def test_hidden_commands_and_subcommands_never_match():
    group = _group("music", [_cmd("seek", hidden=True)])
    matches = suggestions.match(
        [group, _cmd("musik", hidden=True)], "music", " seek"
    )
    assert _names(matches) == ["music"]


def test_matches_are_ranked_closest_first():
    matches = suggestions.match([_cmd("pay"), _cmd("play")], "plays", "")
    assert _names(matches) == ["play", "pay"]


# ---------------------------------------------------------------------------
# pick(): can_run filter + cap
# ---------------------------------------------------------------------------


def _known(bot_commands):
    """How the suggestion scan reads the bot's commands."""

    def walk():
        for command in bot_commands:
            yield command
            if isinstance(command, commands.Group):
                yield from command.walk_commands()

    names = {command.qualified_name: command for command in walk()}
    return {"commands": bot_commands, "walk_commands": walk, "get_command": names.get}


def _ctx(bot_commands, invoked, rest="", *, global_ok=True):
    async def can_run(_ctx):
        return global_ok

    bot = types.SimpleNamespace(can_run=can_run, **_known(bot_commands))
    buffer = f"?{invoked}{rest}"
    return types.SimpleNamespace(
        bot=bot,
        command=None,
        invoked_with=invoked,
        view=types.SimpleNamespace(buffer=buffer, index=1 + len(invoked)),
        prefix="?",
        clean_prefix="?",
        author=types.SimpleNamespace(id=AUTHOR_ID),
        message=types.SimpleNamespace(id=777, content=buffer),
    )


def _refuse(_ctx):
    return False


def _raise_check(_ctx):
    raise commands.MissingPermissions(["ban_members"])


def _raise_crash(_ctx):
    raise RuntimeError("secret-argument-text")


async def test_pick_keeps_only_commands_the_invoker_can_run(caplog):
    bot_commands = [
        _cmd("bad", checks=[_refuse]),
        _cmd("bag", checks=[_raise_check]),
        _cmd("bar", checks=[_raise_crash]),
        _cmd("ban"),
    ]
    ctx = _ctx(bot_commands, "bam")
    with caplog.at_level(logging.DEBUG, logger=suggestions.log.name):
        picked = await suggestions.pick(ctx)
    assert [c.qualified_name for c, _r in picked] == ["ban"]
    # can_run swaps ctx.command and must leave it as it found it.
    assert ctx.command is None
    assert "secret-argument-text" not in caplog.text


async def test_pick_runs_the_parent_group_checks_too():
    music = _group("music", [_cmd("seek")], checks=[_refuse])
    picked = await suggestions.pick(_ctx([music], "muisc", " sek 30"))
    assert picked == []


async def test_pick_honours_the_global_checks():
    picked = await suggestions.pick(_ctx([_cmd("ban")], "bam", global_ok=False))
    assert picked == []


async def test_pick_caps_at_three_closest():
    bot_commands = [_cmd(n) for n in ("cat", "car", "cap", "can", "cab")]
    picked = await suggestions.pick(_ctx(bot_commands, "caz"))
    assert [c.qualified_name for c, _r in picked] == ["cab", "can", "cap"]


async def test_pick_reads_the_remainder_where_the_parser_stopped():
    """Against a real StringView positioned the way get_context leaves it."""
    from discord.ext.commands.view import StringView

    content = '?muisc  sek "1:30"\n  next'
    view = StringView(content)
    view.skip_string("?")
    invoked = view.get_word()
    ctx = _ctx([_group("music", [_cmd("seek")])], invoked)
    ctx.view = view
    picked = await suggestions.pick(ctx)
    assert [(c.qualified_name, r) for c, r in picked] == [
        ("music seek", ' "1:30"\n  next')
    ]


async def test_pick_returns_the_verbatim_remainder():
    music = _group("music", [_cmd("seek")])
    picked = await suggestions.pick(_ctx([music], "muisc", '  sek  "1:30"'))
    assert [(c.qualified_name, r) for c, r in picked] == [("music seek", '  "1:30"')]


# ---------------------------------------------------------------------------
# The Run button
# ---------------------------------------------------------------------------


class _Bot:
    def __init__(self):
        self.invoked = []

    async def get_context(self, message):
        return types.SimpleNamespace(content=message.content, command=object())

    async def invoke(self, ctx):
        self.invoked.append(ctx.content)


class _Response:
    def __init__(self):
        self.edits = []
        self.sent = []
        self.deferred = 0

    async def edit_message(self, **kwargs):
        self.edits.append(kwargs)

    async def send_message(self, *args, **kwargs):
        self.sent.append((args, kwargs))

    async def defer(self):
        self.deferred += 1

    def is_done(self):
        return False


def _interaction(user_id=AUTHOR_ID):
    return types.SimpleNamespace(
        user=types.SimpleNamespace(id=user_id),
        guild_id=None,
        client=None,
        response=_Response(),
    )


def _view_ctx(bot):
    return types.SimpleNamespace(
        bot=bot,
        prefix="?",
        author=types.SimpleNamespace(id=AUTHOR_ID),
        message=types.SimpleNamespace(id=31337, content="?muisc sek 1:30"),
    )


async def test_run_reinvokes_the_rebuilt_line_once_without_a_refund(monkeypatch):
    refunds = []
    monkeypatch.setattr(
        arg_completion, "_refund_one_token", lambda ctx: refunds.append(ctx)
    )
    bot = _Bot()
    ctx = _view_ctx(bot)
    music = _group("music", [_cmd("seek")])
    view = suggestions.SuggestionView(ctx, [(music.get_command("seek"), " 1:30")])
    (button,) = view.children
    assert button.label == "Run music seek"

    first = _interaction()
    await button.callback(first)
    second = _interaction()
    await button.callback(second)

    assert bot.invoked == ["?music seek 1:30"]
    assert ctx.message.content == "?muisc sek 1:30"  # restored
    assert ctx.message.id in suggestions._inflight
    assert all(child.disabled for child in view.children)
    assert first.response.edits == [{"view": view}]
    assert second.response.deferred == 1  # acked, nothing run
    assert refunds == []
    # Nothing on this path can call it: the module never touches cooldowns.
    import inspect

    source = inspect.getsource(suggestions)
    assert "_refund_one_token" not in source
    assert "reset_cooldown" not in source
    assert "update_rate_limit" not in source


async def test_only_the_author_may_press_run(monkeypatch):
    async def no_locale(_interaction):
        return None

    monkeypatch.setattr(i18n, "apply_interaction_locale", no_locale)
    view = suggestions.SuggestionView(_view_ctx(_Bot()), [(_cmd("ban"), "")])
    stranger = _interaction(user_id=1)
    assert await view.interaction_check(stranger) is False
    assert stranger.response.sent
    assert await view.interaction_check(_interaction()) is True


async def test_timeout_disables_the_buttons_and_keeps_the_message():
    edits = []

    class _Message:
        async def edit(self, **kwargs):
            edits.append(kwargs)

    view = suggestions.SuggestionView(_view_ctx(_Bot()), [(_cmd("ban"), "")])
    view.message = _Message()
    await view.on_timeout()
    assert all(child.disabled for child in view.children)
    assert edits == [{"view": view}]


# ---------------------------------------------------------------------------
# The handler wiring
# ---------------------------------------------------------------------------


def _handler(bot_commands, invoked, rest=""):
    sent = []

    async def can_run(_ctx):
        return True

    bot = types.SimpleNamespace(
        user=types.SimpleNamespace(name="Yasuho"),
        on_command_error=None,
        **_known(bot_commands),
        can_run=can_run,
        get_cog=lambda _name: None,
    )
    cog = errors.Errors(bot)

    async def send(*args, **kwargs):
        sent.append((args, kwargs))
        return "sent-message"

    buffer = f"?{invoked}{rest}"
    ctx = types.SimpleNamespace(
        command=None,
        author=types.SimpleNamespace(
            id=AUTHOR_ID,
            display_avatar=types.SimpleNamespace(url="https://example.com/a.png"),
        ),
        guild=None,
        message=types.SimpleNamespace(
            id=555, content=buffer, created_at=discord.utils.utcnow()
        ),
        prefix="?",
        clean_prefix="?",
        bot=bot,
        send=send,
        invoked_with=invoked,
        view=types.SimpleNamespace(buffer=buffer, index=1 + len(invoked)),
    )
    return cog, ctx, sent


async def test_handler_sends_a_lasting_reply_with_one_run_button_per_suggestion():
    cog, ctx, sent = _handler([_cmd("ban"), _cmd("bad"), _cmd("zzz")], "bam", " @x")
    await cog._on_command_error(ctx, commands.CommandNotFound())

    ((_args, kwargs),) = sent
    assert "delete_after" not in kwargs
    assert kwargs["embed"].fields[0].value.split("\n") == [
        "`?bad` - No description provided.",
        "`?ban` - No description provided.",
    ]
    view = kwargs["view"]
    assert [b.label for b in view.children] == ["Run bad", "Run ban"]
    assert [b.content for b in view.children] == ["?bad @x", "?ban @x"]
    assert view.message == "sent-message"
    assert view.timeout == 60.0


async def test_a_command_that_acts_at_once_is_named_without_a_run_button():
    # "?nick @bob Bobby" is meant for another bot: one click must not kick bob.
    cog, ctx, sent = _handler([_cmd("kick"), _cmd("pick")], "nick", " @bob Bobby")
    await cog._on_command_error(ctx, commands.CommandNotFound())
    ((_args, kwargs),) = sent
    assert [
        line.split(" - ")[0] for line in kwargs["embed"].fields[0].value.split("\n")
    ] == ["`?kick`", "`?pick`"]
    assert [b.label for b in kwargs["view"].children] == ["Run pick"]

    cog, ctx, sent = _handler([_cmd("kick")], "nick", " @bob Bobby")
    await cog._on_command_error(ctx, commands.CommandNotFound())
    ((_args, kwargs),) = sent
    assert "view" not in kwargs


async def test_a_reinvoked_line_gets_no_second_button():
    cog, ctx, sent = _handler([_cmd("ban")], "bam")
    suggestions._remember(ctx.message.id)
    try:
        await cog._on_command_error(ctx, commands.CommandNotFound())
    finally:
        suggestions._inflight.discard(ctx.message.id)

    ((_args, kwargs),) = sent
    assert "view" not in kwargs
    assert "Invalid command entered" in kwargs["embed"].fields[0].name


def test_a_one_letter_word_skips_other_one_letter_aliases():
    ban = _cmd("ban", aliases=["b"])
    kick = _cmd("kick", aliases=["k"])
    answer = _cmd("42")
    # "x" is one edit from "b" and "k" but means neither; "4" -> "42" stays.
    assert suggestions.match([ban, kick], "x", "") == []
    assert _names(suggestions.match([ban, kick, answer], "4", "")) == ["42"]


def test_a_one_letter_word_still_matches_its_own_alias_in_another_case():
    play = _cmd("play", aliases=["p"])
    assert _names(suggestions.match([play, _cmd("ban", aliases=["b"])], "P", "")) == ["play"]


async def test_usage_counts_shown_replies_and_runs(monkeypatch):
    usage = arg_completion.UsageCounter("shown", "run")
    monkeypatch.setattr(suggestions, "counters", usage)
    cog, ctx, sent = _handler([_cmd("ban")], "bam")
    await cog._on_command_error(ctx, commands.CommandNotFound())
    assert usage.stats() == {"shown": 1, "run": 0}

    # Nothing close enough: no reply, nothing counted.
    cog, ctx, sent = _handler([_cmd("ban")], "zzzzzz")
    await cog._on_command_error(ctx, commands.CommandNotFound())
    assert sent == []
    assert usage.stats() == {"shown": 1, "run": 0}

    view = suggestions.SuggestionView(_view_ctx(_Bot()), [(_cmd("ban"), "")])
    (button,) = view.children
    await button.callback(_interaction())
    await button.callback(_interaction())  # second click runs nothing
    assert usage.stats() == {"shown": 1, "run": 1}


# -- words that are no typo ------------------------------------------------------


@pytest.mark.parametrize(
    "typed, rest, expected",
    [
        ("aide", "", ("help", "")),
        ("Ayuda", " ban", ("help", " ban")),
        ("jouer", " daft punk", ("play", " daft punk")),
        ("meteo", " Paris", ("weather", " Paris")),
        ("météo", " Paris", ("weather", " Paris")),
        ("ヘルプ", "", ("help", "")),
        ("247", " on", ("music alwayson", " on")),
    ],
)
async def test_a_word_of_another_language_finds_its_command(typed, rest, expected):
    known = [_cmd("help"), _cmd("play"), _cmd("weather"), _group("music", [_cmd("alwayson")])]
    ((command, remainder),) = await suggestions.pick(_ctx(known, typed, rest))
    assert (command.qualified_name, remainder) == expected


async def test_a_subcommand_typed_alone_is_found():
    known = [
        _group("language", [_cmd("timezone"), _cmd("list")]),
        *(_group(name, [_cmd("list")]) for name in ("temprole", "twitch", "youtube")),
    ]
    ((command, rest),) = await suggestions.pick(_ctx(known, "timezone", " Paris"))
    assert (command.qualified_name, rest) == ("language timezone", " Paris")
    # Found by that name alone, it is one guess among others: no button.
    named = _ctx(known, "timezone", " Paris")
    assert suggestions.with_button(named, await suggestions.pick(named)) == []
    typo = _ctx(known, "langage", " timezone Paris")
    assert len(suggestions.with_button(typo, await suggestions.pick(typo))) == 1
    # "list" says nothing of which one is meant.
    assert await suggestions.pick(_ctx(known, "list")) == []


def test_ties_prefer_the_real_name_then_the_same_first_letter():
    tied = [_cmd("aaa", aliases=["rang"]), _cmd("sank"), _cmd("rand")]
    assert _names(suggestions.match(tied, "rank", "")) == ["rand", "sank", "aaa"]


def test_every_word_leads_to_a_real_command():
    tree = _tree()
    assert set(suggestions._WORDS) - {"help"} <= set(tree["help"])
    # A word that is already a command or an alias would never be looked up.
    taken = {fold(name) for name in tree["typed"]}
    assert sorted(taken & set(suggestions._TARGETS)) == []
    words = [word for words in suggestions._WORDS.values() for word in words.split()]
    assert len(words) == len(suggestions._TARGETS), "a word is listed twice"
