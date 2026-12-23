"""``/language panel``, ``/modlog panel`` and ``/levelconfig panel``.

A hybrid group without a fallback has no slash form for its own body, so these
three opened by text only. Each case drives the real discord.py objects on both
paths: the panel must open for the same people, in the same places.
"""

import asyncio
import types
from unittest import mock

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

from cogs.community.language import Language, LanguageView
from cogs.community.leveling.level_config_ui import (
    LevelConfigOverviewView,
    LevelConfigUI,
)
from cogs.moderation.modlog import ModLog, ModLogPanel
from tools import settings

# group name -> (cog, the view it opens)
PANELS = {
    "language": (Language, LanguageView),
    "modlog": (ModLog, ModLogPanel),
    "levelconfig": (LevelConfigUI, LevelConfigOverviewView),
}
ADMIN_PANELS = ["modlog", "levelconfig"]


class _EmptyPool:
    async def fetch(self, *args):
        return []

    async def fetchrow(self, *args):
        return None

    async def fetchval(self, *args):
        return None


async def _run(monkeypatch, name, *, slash, manage=False, guild=True):
    """Invoke the group's own body; return ``(sent kwargs, errors)``."""
    sent, errors = [], []
    message = types.SimpleNamespace(id=9)

    async def text_send(_self, content=None, **kwargs):
        sent.append(kwargs)
        return message

    async def slash_send(content=None, **kwargs):
        sent.append(kwargs)
        return types.SimpleNamespace(resource=None)

    async def original_response():
        return message

    monkeypatch.setattr(discord.abc.Messageable, "send", text_send)

    bot = commands.Bot("?", intents=discord.Intents.none(), help_command=None)
    bot.db_pool = _EmptyPool()
    await bot.add_cog(PANELS[name][0](bot))
    bot.dispatch = lambda event, *args: (
        errors.append(args[1]) if event == "command_error" else None
    )
    group = bot.get_command(name)
    permissions = discord.Permissions(manage_guild=manage)
    server = (
        types.SimpleNamespace(id=1, name="guild", get_channel=lambda _id: None)
        if guild
        else None
    )
    origin = types.SimpleNamespace(
        guild=server,
        author=types.SimpleNamespace(id=2),
        channel=types.SimpleNamespace(
            id=3,
            type=discord.ChannelType.text if guild else discord.ChannelType.private,
            permissions_for=lambda _member: permissions,
        ),
        _state=None,
        attachments=[],
    )
    interaction = None
    if slash:
        interaction = types.SimpleNamespace(
            client=bot, command_failed=False, _state=None, guild=server,
            guild_id=server and server.id, permissions=permissions,
            is_expired=lambda: False, original_response=original_response,
            response=types.SimpleNamespace(
                is_done=lambda: False, send_message=slash_send
            ),
        )
        interaction.namespace = discord.app_commands.Namespace(interaction, {}, [])
    ctx = commands.Context(
        message=origin, bot=bot, view=StringView(""), prefix="?", command=group,
        invoked_with=name, interaction=interaction,
    )

    async def get_context(_origin):
        return ctx

    bot.get_context = get_context
    if slash:
        panel = group.app_command.get_command("panel")
        assert panel is not None, f"/{name} has no slash form for its panel"
        await panel._invoke_with_namespace(interaction, interaction.namespace)
    else:
        await bot.invoke(ctx)
    return sent, errors


@pytest.mark.parametrize("slash", [False, True])
@pytest.mark.parametrize("name", PANELS)
async def test_the_panel_opens(monkeypatch, name, slash):
    sent, errors = await _run(monkeypatch, name, slash=slash, manage=True)
    assert errors == []
    (kwargs,) = sent
    assert isinstance(kwargs["view"], PANELS[name][1])
    # The view edits this message when it times out.
    assert kwargs["view"].message.id == 9


@pytest.mark.parametrize("slash", [False, True])
@pytest.mark.parametrize("name", ADMIN_PANELS)
async def test_a_member_without_manage_server_is_refused(monkeypatch, name, slash):
    sent, errors = await _run(monkeypatch, name, slash=slash)
    assert sent == []
    (error,) = errors
    assert isinstance(error, commands.MissingPermissions)
    assert error.missing_permissions == ["manage_guild"]


@pytest.mark.parametrize("slash", [False, True])
@pytest.mark.parametrize("name", ADMIN_PANELS)
async def test_an_admin_panel_is_refused_in_a_dm(monkeypatch, name, slash):
    # manage=True: on slash only guild_only is left to refuse. A text DM never
    # reports manage_guild either, and discord.py flips the check order on each
    # copy of a command, so there both answers are right.
    sent, errors = await _run(monkeypatch, name, slash=slash, manage=True, guild=False)
    assert sent == []
    (error,) = errors
    allowed = [commands.NoPrivateMessage]
    if not slash:
        allowed.append(commands.MissingPermissions)
    assert isinstance(error, tuple(allowed))


@pytest.mark.parametrize("guild", [False, True])
@pytest.mark.parametrize("slash", [False, True])
async def test_anyone_picks_a_language_anywhere(monkeypatch, slash, guild):
    sent, errors = await _run(monkeypatch, "language", slash=slash, guild=guild)
    assert errors == []
    (kwargs,) = sent
    assert isinstance(kwargs["view"], LanguageView)
    # Private on slash; a text reply cannot be.
    assert bool(kwargs.get("ephemeral")) is slash


@pytest.mark.parametrize("name", ADMIN_PANELS)
async def test_the_admin_panels_stay_public_on_slash(monkeypatch, name):
    # Like /welcome panel and /config panel.
    sent, _errors = await _run(monkeypatch, name, slash=True, manage=True)
    assert not sent[0]["ephemeral"]


@pytest.mark.parametrize("name", PANELS)
def test_panel_is_not_a_text_subcommand(name):
    group = getattr(PANELS[name][0], name)
    assert "panel" not in group.all_commands


@pytest.mark.parametrize("saved", [True, False])
async def test_the_language_menu_ends_only_once_a_pick_is_saved(monkeypatch, saved):
    # A view left running would put its disabled menu back when it times out.
    save = mock.AsyncMock(side_effect=None if saved else RuntimeError("db down"))
    monkeypatch.setattr(settings, "set_user", save)
    view = LanguageView(2, "en")
    (select,) = view.children
    select._values = ["fr"]
    interaction = mock.MagicMock()
    interaction.response.edit_message = mock.AsyncMock()
    interaction.response.send_message = mock.AsyncMock()
    interaction.followup.send = mock.AsyncMock()
    # Its own task, like discord.py: the callback switches the task's locale.
    await asyncio.create_task(select.callback(interaction))
    assert view.is_finished() is saved
    assert interaction.response.edit_message.await_count == int(saved)
    view.stop()
