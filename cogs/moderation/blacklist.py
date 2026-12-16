import logging

import discord
from discord.ext import commands

from cogs.moderation import modactions
from tools.formats import random_colour
from tools.i18n import _
from tools.paginator import Paginator, paginate_lines

log = logging.getLogger(__name__)

# The bot bans a blacklisted user on two paths, each with its own fixed reason
# that Discord stores verbatim on the ban entry: blacklist_add bans everywhere
# at once, and on_member_join (cogs/system/events.py) bans one who joins later.
# blacklist_remove lifts a ban only when its reason is one of these, so both
# strings must stay exactly as they are or existing bans stop matching.
BLACKLIST_BAN_REASON = "Blacklisted"
BLACKLIST_JOIN_BAN_REASON = "Blacklisted from bot"
BLACKLIST_BAN_REASONS = frozenset({BLACKLIST_BAN_REASON, BLACKLIST_JOIN_BAN_REASON})


class Blacklist(commands.Cog):
    """Owner-only bot-wide blacklist management."""

    def __init__(self, bot):
        self.bot = bot

    async def cog_check(self, ctx):
        return await self.bot.is_owner(ctx.author)

    @commands.hybrid_group(name="blacklist", aliases=["bl"])
    async def blacklist(self, ctx):
        """Manage the bot-wide blacklist: add, remove, list."""

        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @blacklist.command(name="add")
    @discord.app_commands.describe(user="The user to blacklist.")
    async def blacklist_add(self, ctx, user: discord.User):
        """Add a user to the bot-wide blacklist."""

        query = """
            INSERT INTO blbot (member_id)
            VALUES ($1)
            ON CONFLICT (member_id) DO NOTHING;
            """

        # Under eager_cache_lock: bot.blacklist is mutated IN PLACE here while
        # core.load_eager_caches REBINDS it (the dashboard resync re-runs that at
        # runtime), so an unsynchronised add landing inside a reload would go to
        # the set the rebind discards - and this one un-bans nobody, it just
        # stops refusing them.
        async with self.bot.eager_cache_lock:
            await self.bot.db_pool.execute(query, user.id)
            self.bot.blacklist.add(user.id)
        await ctx.send(_("{user} blacklisted.").format(user=user))

        for g in self.bot.guilds:
            try:
                await g.ban(user, reason=BLACKLIST_BAN_REASON)
            except Exception:
                log.exception("Failed to ban %s in %s", user, g)
                continue
            # An already banned user is a no-op ban: an older tempban expiry
            # would otherwise still lift the blacklist ban.
            await modactions.cancel_tempban_timers(self.bot.db_pool, g.id, user.id)

    @blacklist.command(name="remove")
    @discord.app_commands.describe(user="The user to remove from the blacklist.")
    async def blacklist_remove(self, ctx, user: discord.User):
        """Remove a user from the bot-wide blacklist."""

        query = """DELETE FROM blbot WHERE member_id = $1;"""

        # Under eager_cache_lock, same reason as blacklist_add above.
        async with self.bot.eager_cache_lock:
            await self.bot.db_pool.execute(query, user.id)
            self.bot.blacklist.discard(user.id)
        await ctx.send(_("{user} removed from the blacklist.").format(user=user))

        # Only lift bans the blacklist itself issued: a ban carrying any other
        # reason was set by that server's own moderators and must stay.
        unbanned = kept = 0
        for g in self.bot.guilds:
            try:
                ban = await g.fetch_ban(user)
                if ban.reason not in BLACKLIST_BAN_REASONS:
                    kept += 1
                    continue
                await g.unban(user, reason="Unblacklisted")
                unbanned += 1
            except discord.NotFound:
                pass
            except Exception:
                log.exception("Failed to unban %s in %s", user, g)
        log.info(
            "Unblacklisted %s: unbanned in %d guild(s), kept %d foreign ban(s)",
            user, unbanned, kept,
        )

    @blacklist.command(name="list")
    async def blacklist_list(self, ctx):
        """List every blacklisted user."""

        if not self.bot.blacklist:
            embed = discord.Embed(
                title=_("Blacklist"),
                description=_("The blacklist is empty."),
                colour=random_colour(),
            )
            await ctx.send(embed=embed)
            return

        lines = []
        for member_id in self.bot.blacklist:
            user = self.bot.get_user(member_id)
            if user is not None:
                lines.append(f"{user} (`{member_id}`)")
            else:
                lines.append(f"`{member_id}`")

        await Paginator(
            paginate_lines(lines, title=_("Blacklist")), author_id=ctx.author.id
        ).start(ctx)


async def setup(bot):
    await bot.add_cog(Blacklist(bot))
