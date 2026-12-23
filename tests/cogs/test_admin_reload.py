"""``y!reload`` is an owner-only prefix command with no slash form."""

import types

from discord.ext import commands

from cogs.system import admin as admin_cog


class _Ctx:
    def __init__(self):
        self.sent, self.reactions = [], []
        self.message = types.SimpleNamespace(add_reaction=self._react)

    async def _react(self, emoji):
        self.reactions.append(emoji)

    async def send(self, content):
        self.sent.append(content)


def _cog(broken=()):
    async def reload_extension(name):
        if name in broken:
            raise commands.ExtensionNotLoaded(name)

    cog = object.__new__(admin_cog.Admin)
    cog.bot = types.SimpleNamespace(
        extensions={"cogs.a": None, "cogs.b": None}, reload_extension=reload_extension
    )
    return cog


def test_reload_is_prefix_only_owner_only_and_hidden():
    command = admin_cog.Admin.reload
    assert not isinstance(command, commands.HybridCommand)
    assert command.hidden and command.aliases == ["rl"]
    assert any("is_owner" in check.__qualname__ for check in command.checks)


async def test_reload_all_reports_the_counts():
    ctx, cog = _Ctx(), _cog(broken={"cogs.b"})
    await cog.reload.callback(cog, ctx)
    assert ctx.sent == ["Reloaded 1 extensions, 1 fail."]
    assert ctx.reactions == ["\u2705"]


async def test_reload_one_reacts_or_explains():
    ctx, cog = _Ctx(), _cog(broken={"cogs.b"})
    await cog.reload.callback(cog, ctx, "a")
    assert (ctx.sent, ctx.reactions) == ([], ["\u2705"])
    await cog.reload.callback(cog, ctx, "b")
    assert "Couldn't reload `b`" in ctx.sent[0] and len(ctx.reactions) == 1
