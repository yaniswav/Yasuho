"""The context every command runs with."""

import contextlib
import types

import discord
from discord.ext import commands


def cannot_answer(ctx) -> bool:
    """A text command in a channel where the bot may not write."""
    if ctx.guild is None or ctx.interaction is not None:
        return False
    allowed = ctx.channel.permissions_for(ctx.guild.me)
    if isinstance(ctx.channel, discord.Thread):
        return not allowed.send_messages_in_threads
    return not allowed.send_messages


class NotAllowed(discord.Forbidden):
    """What Discord would answer, without asking: it cuts off a bot it keeps refusing."""

    def __init__(self, why="The bot may not do this"):
        super().__init__(types.SimpleNamespace(status=403, reason="Forbidden"), why)


class CannotAnswer(NotAllowed):
    def __init__(self):
        super().__init__("The bot may not write in this channel")


class Context(commands.Context):
    """discord.py's, which can write one more line under the embed of the answer."""

    last_line = None  # what to write
    last_line_claim = None  # says, just before, whether it may still be written
    ask_after = False  # whether to suggest a vote once the command is done

    def typing(self, **kwargs):
        if cannot_answer(self):
            return contextlib.nullcontext()
        return super().typing(**kwargs)

    async def send(self, content=None, **kwargs):
        if cannot_answer(self):
            raise CannotAnswer()
        if kwargs.get("ephemeral"):  # a refusal, or something for them alone
            self.last_line, self.ask_after = None, False
        line, embed = self.last_line, kwargs.get("embed")
        # Not under the refusal of a command that went wrong.
        if line is None or embed is None or self.command_failed:
            return await super().send(content, **kwargs)
        self.last_line = None
        under = embed.footer.text
        text = f"{under}\n{line}" if under else line
        if len(text) > 2048 or len(embed) + len(line) + 1 > 6000:
            return await super().send(content, **kwargs)
        if self.last_line_claim():
            kwargs["embed"] = embed.copy().set_footer(
                text=text, icon_url=embed.footer.icon_url
            )
        return await super().send(content, **kwargs)
