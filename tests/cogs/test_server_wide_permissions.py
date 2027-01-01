"""What acts on the whole server asks for the permission on the whole server.

``has_permissions`` reads the current channel. The owner of a voice room holds Manage
Channels there, and a channel helper Manage Permissions or Manage Messages.
"""

import ast
import pathlib
import types

import discord
import pytest
from discord.ext import commands

from cogs.config import rooms_config
from cogs.config.rooms import TemporaryRooms
from tools import i18n
from tools.views import AuthorLayoutView, AuthorView, LocaleModal, LocaleView

ROOT = pathlib.Path(__file__).resolve().parents[2]
BY_CHANNEL = {"manage_channels", "manage_roles", "manage_messages"}
# These act on the current channel only.
CHANNEL_COMMANDS = {"purge", "clean", "snipe"}


def _checks():
    """(function, check, permissions) of each command that asks for one of BY_CHANNEL."""
    for path in sorted((ROOT / "cogs").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for call in node.decorator_list:
                name = getattr(getattr(call, "func", None), "attr", "")
                if name in ("has_permissions", "has_guild_permissions"):
                    asked = BY_CHANNEL & {each.arg for each in call.keywords}
                    if asked:
                        yield node.name, name, asked


def test_only_channel_commands_read_the_current_channel():
    found = list(_checks())
    assert len(found) >= 25
    by_channel = {name.strip("_") for name, check, _ in found if check == "has_permissions"}
    assert by_channel == CHANNEL_COMMANDS


class _Pool:
    async def fetch(self, *_args):
        return []


def _room_owner(bot):
    """Somebody in the chat of their own room, with no permission on the server."""
    return types.SimpleNamespace(
        bot=bot, guild=types.SimpleNamespace(id=1), command=None, interaction=None,
        permissions=discord.Permissions(manage_channels=True),
        bot_permissions=discord.Permissions.all(),
        author=types.SimpleNamespace(id=2, guild_permissions=discord.Permissions.none()),
    )


@pytest.mark.parametrize("name", ["autoroom", "autoroom list"])
async def test_the_owner_of_a_room_does_not_open_the_hub_setup(name):
    bot = commands.Bot(command_prefix="?", intents=discord.Intents.none())
    bot.db_pool = _Pool()
    await bot.add_cog(TemporaryRooms(bot))
    command, ctx = bot.get_command(name), _room_owner(bot)
    with pytest.raises(commands.MissingPermissions):
        await command.can_run(ctx)
    slash = getattr(command, "app_command", None)
    if name == "autoroom":  # on slash, the group is its own subcommand
        slash = slash.get_command("panel")
    with pytest.raises(commands.MissingPermissions):
        await slash._check_can_run(types.SimpleNamespace(client=bot, _baton=ctx))


class _Press:
    """A press by somebody who holds ``perms`` on the server."""

    client = None

    def __init__(self, user_id=1, **perms):
        self.user = types.SimpleNamespace(
            id=user_id, guild_permissions=discord.Permissions(**perms)
        )
        self.permissions = discord.Permissions.all()  # what the channel says
        self.said = []
        self.response = types.SimpleNamespace(send_message=self._say)

    async def _say(self, text, *, ephemeral):
        assert ephemeral
        self.said.append(text)


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    async def apply(_interaction):
        return None

    monkeypatch.setattr(i18n, "apply_interaction_locale", apply)


REFUSED = "You need the Manage Channels permission on this server to do that."


def _roots(needed):
    """One of each shared base, asking for ``needed``."""
    made = []
    for base, args in (
        (LocaleView, ()), (AuthorView, (1,)), (AuthorLayoutView, (1,)),
        (LocaleModal, ()),
    ):
        cls = type("Root", (base,), {"needs": needed})
        made.append(cls(*args, **({"title": "x"} if base is LocaleModal else {})))
    return made


async def test_a_panel_asks_again_at_every_press():
    for root in _roots("manage_channels"):
        press = _Press()
        assert await root.interaction_check(press) is False
        assert press.said == [REFUSED]
        assert await root.interaction_check(_Press(manage_channels=True)) is True


async def test_a_panel_that_needs_nothing_asks_nothing():
    for root in _roots(None):
        press = _Press()
        assert await root.interaction_check(press) is True and press.said == []


async def test_somebody_else_is_only_told_that_it_is_not_theirs():
    for root in _roots("manage_channels")[1:3]:
        press = _Press(user_id=9)
        assert await root.interaction_check(press) is False
        assert len(press.said) == 1 and "isn't for you" in press.said[0]


def test_every_step_of_the_hub_setup_asks():
    for name in (
        "AutoroomPanel", "_HubManageView", "AddHubModal", "EditHubModal", "_RenameChannelsModal",
    ):
        assert getattr(rooms_config, name).needs == "manage_channels", name
