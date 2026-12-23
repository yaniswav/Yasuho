"""``/anilistfeed panel`` and bare ``y!anilistfeed`` share one Manage Server gate.

The gate sits in the group's body, not in a check. These tests drive the real
discord.py objects (the hybrid group and its slash fallback), because the
question is whether the fallback path reaches that body.
"""

import types

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

from cogs.anilist.feed import AniListFeed


class _Feed(AniListFeed):
    """The real commands, without the cog's pollers and database."""

    def __init__(self):
        self.opened = []

    async def _open_panel(self, ctx):
        self.opened.append(ctx)


def _setup(*, manage, slash=False):
    bot = commands.Bot("?", intents=discord.Intents.none(), help_command=None)
    errors = []
    bot.dispatch = lambda event, *args: (
        errors.append(args[1]) if event == "command_error" else None
    )
    cog = _Feed()
    group = cog.anilistfeed
    group.cog = cog  # what bot.add_cog does
    message = types.SimpleNamespace(
        guild=types.SimpleNamespace(id=1),
        author=types.SimpleNamespace(
            id=2, guild_permissions=discord.Permissions(manage_guild=manage)
        ),
        channel=types.SimpleNamespace(id=3),
        _state=None,
        attachments=[],
    )
    interaction = None
    if slash:
        interaction = types.SimpleNamespace(
            client=bot, command_failed=False, _state=None, guild_id=1, guild=message.guild
        )
        interaction.namespace = discord.app_commands.Namespace(interaction, {}, [])
    ctx = commands.Context(
        message=message, bot=bot, view=StringView(""), prefix="?", command=group,
        invoked_with="anilistfeed", interaction=interaction,
    )

    async def get_context(_origin):
        return ctx

    bot.get_context = get_context
    return bot, cog, group, ctx, errors


async def _run(*, manage, slash):
    bot, cog, group, ctx, errors = _setup(manage=manage, slash=slash)
    if slash:
        panel = group.app_command.get_command("panel")
        assert panel is not None, "/anilistfeed has no slash form for its panel"
        await panel._invoke_with_namespace(ctx.interaction, ctx.interaction.namespace)
    else:
        await bot.invoke(ctx)
    return cog.opened, errors


@pytest.mark.parametrize("slash", [False, True])
async def test_a_manager_opens_the_panel(slash):
    opened, errors = await _run(manage=True, slash=slash)
    assert len(opened) == 1 and errors == []


@pytest.mark.parametrize("slash", [False, True])
async def test_everyone_else_is_refused(slash):
    opened, errors = await _run(manage=False, slash=slash)
    assert opened == []
    (error,) = errors
    assert isinstance(error, commands.MissingPermissions)
    assert error.missing_permissions == ["manage_guild"]


async def test_me_stays_open_to_everyone():
    _bot, cog, _group, ctx, _errors = _setup(manage=False)
    assert await cog.anilistfeed_me.can_run(ctx) is True
    # On slash this would apply to the whole group and hide "me" as well.
    assert cog.anilistfeed.app_command.default_permissions is None


def test_panel_is_not_a_prefix_subcommand():
    assert "panel" not in _Feed().anilistfeed.all_commands
