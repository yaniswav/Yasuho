"""Replies that used to claim a success, or a cause, that was not true."""

import inspect
import re
import types

import discord
import pytest

import core

from cogs.anilist import airing_roles, watchalong
from cogs.config import reactionroles
from cogs.fun import fun
from cogs.system import help as help_mod
from cogs.system import suggestions
from cogs.utility import extras, meta
from tools.formats import unquoted


class _Ctx:
    def __init__(self, **attributes):
        self.sends = []
        self.__dict__.update(attributes)

    async def send(self, *args, **kwargs):
        self.sends.append((args, kwargs))
        return "sent-message"

    def typing(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.parametrize("status, removed", [("DELETE 0", False), ("DELETE 1", True)])
async def test_reactionrole_remove_only_claims_a_real_removal(status, removed):
    async def execute(*_args):
        return status

    async def fetch(*_args):
        return []

    pool = types.SimpleNamespace(execute=execute, fetch=fetch)
    cog = reactionroles.ReactionRoles(types.SimpleNamespace(db_pool=pool))
    cog.cache = {(5, "x"): 1}
    ctx = _Ctx(guild=types.SimpleNamespace(id=1))
    await reactionroles.ReactionRoles.reactionrole_remove.callback(cog, ctx, "5", "x")
    ((args, kwargs),) = ctx.sends
    assert ("embed" in kwargs) is removed
    assert bool(args) is not removed
    assert ((5, "x") in cog.cache) is not removed


async def test_password_never_breaks_its_own_code_span(monkeypatch):
    seen = []

    def choice(alphabet):
        seen.append(alphabet)
        return alphabet[0]

    monkeypatch.setattr(extras.secrets, "choice", choice)
    author = _Ctx()
    cog = extras.Extras(types.SimpleNamespace())
    await cog.password.callback(cog, _Ctx(author=author, interaction=None), 16)
    assert not set("`|") & set(seen[0])
    assert len(seen[0]) == 92


@pytest.mark.parametrize(
    "code, expected",
    [("404", "City not found."), (401, "Could not fetch the weather right now.")],
)
async def test_weather_never_repeats_the_services_own_error(monkeypatch, code, expected):
    class _Reply(_Ctx):
        async def json(self):
            return {"cod": code, "message": "raw service text"}

    session = types.SimpleNamespace(get=lambda *_a, **_k: _Reply())
    monkeypatch.setattr(meta, "get_session", lambda _bot: session)
    ctx = _Ctx()
    await meta.Meta.cmd_weather(types.SimpleNamespace(bot=None), ctx, "Paris")
    assert ctx.sends == [((expected,), {})]


async def test_a_help_card_answers_a_slash_command_privately():
    channel = _Ctx()
    ctx = _Ctx(interaction=object(), channel=channel)
    command = help_mod.YasuhoHelp()
    command.context = ctx
    view = discord.ui.LayoutView()
    assert await command._send(view=view) == "sent-message"
    ((_args, kwargs),) = ctx.sends
    assert kwargs["view"] is view and kwargs["ephemeral"] is True
    assert channel.sends == []

    ctx.interaction = None
    await command._send(view=view)
    ((_args, kwargs),) = channel.sends
    assert kwargs["view"] is view and "ephemeral" not in kwargs


@pytest.mark.parametrize(
    "typed, name",
    [
        ('"One Piece"', "One Piece"),
        ("\u201cOne Piece\u201d", "One Piece"),
        ("\u00ab One Piece \u00bb", "One Piece"),
        (" One Piece ", "One Piece"),
        ("'Tis a name", "'Tis a name"),
        ('"', '"'),
        ("", ""),
    ],
)
def test_unquoted(typed, name):
    assert unquoted(typed) == name


@pytest.mark.parametrize(
    "module, name",
    [(airing_roles, "anilist_pingrole_remove"), (watchalong, "anilist_watchalong_stop")],
)
async def test_a_title_takes_the_whole_line_quoted_or_not(module, name):
    (command,) = [
        getattr(owner, name) for owner in vars(module).values() if hasattr(owner, name)
    ]
    assert command.clean_params["title"].kind is inspect.Parameter.KEYWORD_ONLY
    asked = []

    async def execute(_query, *args):
        asked.append(args[-1])
        return "DELETE 1"

    pool = types.SimpleNamespace(execute=execute)
    cog = types.SimpleNamespace(bot=types.SimpleNamespace(db_pool=pool))
    ctx = _Ctx(guild=types.SimpleNamespace(id=1))
    for typed in ("One Piece", '"One Piece"'):
        await command.callback(cog, ctx, title=typed)
    assert asked == ["One Piece", "One Piece"]


async def test_bigmoji_refuses_plain_text():
    ctx = _Ctx()
    await fun.Fun.bigmoji.callback(types.SimpleNamespace(), ctx, emoji="hello")
    assert ctx.sends == [(("That doesn't look like an emoji I can enlarge.",), {})]


def test_ascii_keeps_what_its_font_can_draw():
    assert fun.drawable("\u00c9t\u00e9 \u00dcber stra\u00dfe \u00bd") == "Ete \u00dcber stra\u00dfe 1/2"


def test_command_names_are_read_in_any_case():
    assert re.search(r"case_insensitive=True", inspect.getsource(core.Yasuho.__init__))


def test_no_command_that_acts_at_once_is_listed_under_one_of_its_two_names():
    for name in suggestions.NO_RUN_BUTTON:
        group, _, short = name.partition(" ")
        assert group != "music" or short in suggestions.NO_RUN_BUTTON
