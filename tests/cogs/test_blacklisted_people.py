"""Somebody on the bot-wide blacklist gets no answer anywhere, even in their own server."""

import types
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

import core

from cogs.community import usersettings
from cogs.system import dashboard_actions
from tools import modchecks, views

BAD, OWNER, OTHER = 5, 6, 7


def _bot():
    return types.SimpleNamespace(
        blacklist={BAD, OWNER}, is_owner=AsyncMock(side_effect=lambda user: user.id == OWNER)
    )


PEOPLE = pytest.mark.parametrize("who, answered", [(BAD, False), (OWNER, True), (OTHER, True)])


@PEOPLE
async def test_who_is_ignored(who, answered):
    bot = _bot()
    assert await modchecks.is_ignored(bot, discord.Object(who)) is not answered
    assert bot.is_owner.await_count == (who != OTHER)  # nothing more for everybody else


@PEOPLE
async def test_commands(monkeypatch, who, answered):
    ran = AsyncMock()
    monkeypatch.setattr(commands.Bot, "invoke", ran)
    bot = object.__new__(core.Yasuho)
    bot.blacklist = {BAD, OWNER}
    for name, value in (
        ("is_owner", AsyncMock(side_effect=lambda user: user.id == OWNER)),
        ("_must_stay_silent", lambda _ctx: False),
        ("_refused_too_often", lambda _ctx: False),
    ):
        setattr(bot, name, value)
    monkeypatch.setattr(core.suggestions, "mistyped_subcommand", lambda _ctx: None)
    for command, runs in ((None, answered), ("play", answered), ("mydata", True)):
        ran.reset_mock()
        command = command and types.SimpleNamespace(name=command)
        await bot.invoke(types.SimpleNamespace(author=discord.Object(who), command=command))
        assert ran.await_count == runs

    tree = object.__new__(core._Tree)
    tree.client = bot
    for command, runs in (("play", answered), ("mydata", True)):
        asked = types.SimpleNamespace(user=discord.Object(who), data={"name": command})
        assert await tree.interaction_check(asked) is runs


class _OwnGate(views.LocaleView):
    async def interaction_check(self, _interaction):
        return True


class _Item(views.LocaleDynamicItem[discord.ui.Button], template="x"):
    async def interaction_check(self, _interaction):
        return True


@PEOPLE
async def test_buttons_and_forms(make_interaction, who, answered):
    for each in (
        views.LocaleView(),
        views.LocaleLayoutView(),
        views.AuthorView(who),
        _OwnGate(),
        views.LocaleModal(title="t"),
        _Item(discord.ui.Button(custom_id="x")),
    ):
        click = make_interaction(user_id=who)
        click.client = _bot()
        assert await each.interaction_check(click) is answered, type(each).__name__
        assert answered or not click.sent


async def test_they_may_still_erase_their_own_data(make_interaction):
    for panel in (usersettings.ProfileDeletionView, usersettings.AvatarDeletionView):
        click = make_interaction(user_id=BAD)
        click.client = _bot()
        assert await panel(None, BAD).interaction_check(click) is True


@PEOPLE
@pytest.mark.parametrize("kind", ["verify_button_post", "mydata_export"])
async def test_actions_of_the_website(monkeypatch, who, answered, kind):
    ends = AsyncMock()
    executor = AsyncMock(return_value={"ok": True})
    row = {"kind": kind, "payload": {}, "guild_id": 1, "user_id": who, "requested_by": who}
    monkeypatch.setattr(dashboard_actions, "_claim", AsyncMock(return_value=row))
    monkeypatch.setattr(dashboard_actions, "_finalise", ends)
    monkeypatch.setattr(dashboard_actions, "_missing_permission", lambda *_a: None)
    monkeypatch.setitem(dashboard_actions._EXECUTORS, kind, executor)
    bot = _bot()
    guild = types.SimpleNamespace(id=1, get_member=discord.Object)
    bot.db_pool, bot.get_guild = None, lambda _gid: guild
    await dashboard_actions._handle_action(bot, 1)
    # Their own data stays theirs.
    allowed = answered or kind == "mydata_export"
    assert executor.await_count == allowed
    assert (ends.await_args.args[2].get("error") == "actor_blacklisted") is not allowed
