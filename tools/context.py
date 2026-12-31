"""The context every command runs with."""

from discord.ext import commands


class Context(commands.Context):
    """discord.py's, which can write one more line under the embed of the answer."""

    last_line = None  # what to write
    last_line_claim = None  # says, just before, whether it may still be written
    ask_after = False  # whether to suggest a vote once the command is done

    async def send(self, content=None, **kwargs):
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
