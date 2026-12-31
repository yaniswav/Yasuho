"""Suggest a vote after a command, at most once a day.

Three forms, one at random: a line under an embed, a small message that goes away, or
the same message for the member's eyes only after a slash command. A member turns it off
for themselves with its button or /preferences, a server for everybody with /config.
"""

import asyncio
import logging
import random
import time

import discord

from tools import settings
from tools.i18n import _
from tools.lru_cache import BoundedLRU
from tools.views import LocaleDynamicItem, LocaleView

log = logging.getLogger(__name__)

# The same key for the member (user_settings) and the server (guild_settings).
PREF_KEY = "vote_ask"
ASKED_KEY = "vote_asked_at"  # when, in seconds, so that a restart does not ask again
DAY = 86_400

# Never on somebody's first steps, nor always after the same command.
COMMANDS_BEFORE = 3
CHANCE = 1 / 3
SHOWN_SECONDS = 60
CHECK_SECONDS = 0.5  # the command waits for the answer

# After these only: they are for fun, and nobody is in the middle of something.
_MODULES = ("cogs.fun.", "cogs.music.", "cogs.anilist.", "cogs.community.", "cogs.utility.")
# About votes, personal data or a setting of the server; a game that goes on; words that
# can be refused.
_NOT_AFTER = frozenset({
    "vote", "preferences", "mydata", "language", "levelconfig", "announce", "suggestions",
    "rps", "tictactoe", "say",
})


def vote_url(bot_id):
    """The member-facing top.gg vote link for this bot."""
    return "https://top.gg/bot/{bot_id}/vote".format(bot_id=bot_id)


def _is_for_members(command) -> bool:
    """Whether ``command`` is one anybody uses, not one that manages the server."""
    root = command.root_parent or command
    return (
        command.module.startswith(_MODULES)
        and root.name not in _NOT_AFTER
        and not any(
            # discord.py's has_permissions and has_guild_permissions
            "_permissions." in getattr(check, "__qualname__", "")
            for each in (command, *command.parents)
            for check in each.checks
        )
    )


class StopAsking(
    LocaleDynamicItem[discord.ui.Button], template=r"vote:stop:(?P<uid>[0-9]{15,20})"
):
    """"Don't ask me again", for whoever presses it."""

    def __init__(self, user_id):
        self.user_id = user_id
        super().__init__(
            discord.ui.Button(
                label=_("Don't ask me again"), custom_id=f"vote:stop:{user_id}"
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["uid"]))

    async def callback(self, interaction):
        await settings.set_user(
            interaction.client.db_pool, interaction.user.id, PREF_KEY, False
        )
        done = _("Done, I won't ask you again. To change your mind: `/preferences`.")
        if interaction.user.id == self.user_id:
            await interaction.response.edit_message(content=done, view=None)
        else:  # somebody else's message
            await interaction.response.send_message(done, ephemeral=True)


def card(bot_id, user_id) -> dict:
    """The small message: what to send."""
    view = LocaleView(timeout=None)
    view.add_item(discord.ui.Button(label=_("Vote on top.gg"), url=vote_url(bot_id)))
    view.add_item(StopAsking(user_id))
    return {
        "content": _(
            "Do you like Yasuho? A vote helps other people find it, and gives you "
            "x1.5 XP for 12 hours."
        ),
        "view": view,
    }


class Asker:
    """Decides when to ask, and asks."""

    def __init__(self, bot, *, roll=random.random, clock=time.time):
        self.bot = bot
        self._roll, self._clock = roll, clock
        self._used = BoundedLRU(5_000)  # member -> commands since the bot started
        self._asked = BoundedLRU(5_000)  # member -> when, for two commands at once
        self._saves = set()

    async def before(self, ctx) -> None:
        """Choose whether, and how, this command will ask. Never raises."""
        try:
            if (
                not _is_for_members(ctx.command)
                or self._used.get(ctx.author.id, 0) < COMMANDS_BEFORE
                or self._roll() >= CHANCE
            ):
                return
            async with asyncio.timeout(CHECK_SECONDS):
                if not await self._may_ask(ctx):
                    return
            if self._roll() < 0.5:
                ctx.ask_after = True
            else:
                ctx.last_line = _(
                    "Do you like Yasuho? Vote for it with /vote. "
                    "To hide this line: /preferences"
                )
                ctx.last_line_claim = lambda: self._claim(ctx.author.id)
        except TimeoutError:
            log.warning("The database is slow: no vote suggestion")
        except Exception:
            log.exception("The vote suggestion could not be prepared")

    async def after(self, ctx) -> None:
        """A command succeeded: count it, and send the message chosen before it."""
        try:
            member = ctx.author.id
            self._used[member] = self._used.get(member, 0) + 1
            if not ctx.ask_after or (
                ctx.interaction is not None
                and (
                    ctx.interaction.is_expired()
                    # The answer is a form: they are filling it in.
                    or ctx.interaction.response.type is discord.InteractionResponseType.modal
                )
            ):
                return
            if not self._claim(member):
                return
            shown = card(self.bot.user.id, member)
            if ctx.interaction is not None:
                await ctx.send(**shown, ephemeral=True)
            else:
                await ctx.send(**shown, delete_after=SHOWN_SECONDS)
        except discord.HTTPException:
            log.debug("The vote suggestion could not be sent", exc_info=True)
        except Exception:
            log.exception("The vote suggestion failed")

    def _asked_today(self, member) -> bool:
        return self._clock() - self._asked.get(member, 0) < DAY

    def _claim(self, member) -> bool:
        """Take the suggestion of the day; False if it is taken, or no longer wanted."""
        if self._asked_today(member):
            return False
        self._asked[member] = self._clock()
        save = asyncio.ensure_future(self._save(member, int(self._clock())))
        self._saves.add(save)
        save.add_done_callback(self._saves.discard)
        return True

    async def _save(self, member, when) -> None:
        try:
            await settings.set_user(self.bot.db_pool, member, ASKED_KEY, when)
        except Exception:
            log.exception("The time of a vote suggestion could not be saved")

    async def _may_ask(self, ctx) -> bool:
        pool, member = self.bot.db_pool, ctx.author.id
        if self._asked_today(member):
            return False
        if not await settings.get_user(pool, member, PREF_KEY, True):
            return False
        if self._clock() - await settings.get_user(pool, member, ASKED_KEY, 0) < DAY:
            return False
        if ctx.guild and not await settings.get_guild(pool, ctx.guild.id, PREF_KEY, True):
            return False
        return not await pool.fetchval(
            "SELECT last_vote_at > now() - INTERVAL '1 day' FROM topgg_votes "
            "WHERE user_id = $1",
            member,
        )
