import logging

import discord
from discord.ext import commands

from cogs.moderation import modactions
from tools import i18n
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

    async def _find_memberships(self, user):
        """The guilds ``user`` is in, and whether the bot can ban them in one.

        Returns ``(guild_ids, bannable)``. Members are not chunked at startup,
        so a cache miss proves nothing in a guild that is not fully cached and
        costs one fetch there. A guild that cannot answer is not counted.
        """
        # Local import: events.py imports this module at its top.
        from cogs.system.events import _ban_can_succeed

        guild_ids = set()
        bannable = False
        for g in self.bot.guilds:
            member = g.get_member(user.id)
            if member is None and not g.chunked:
                try:
                    member = await g.fetch_member(user.id)
                except discord.NotFound:
                    pass
                except Exception:
                    log.warning(
                        "Could not check whether %s is in %s", user, g, exc_info=True
                    )
            if member is None:
                continue
            guild_ids.add(g.id)
            bannable = bannable or _ban_can_succeed(member)
        return guild_ids, bannable

    async def _send_notice(self, user):
        """DM ``user`` that they are blacklisted; the message, or None.

        Rendered in their own language: the command runs in the owner's. Never
        raises, the bans come next.
        """
        loc = i18n.DEFAULT_LOCALE
        try:
            loc = await i18n.resolve_locale(self.bot, user_id=user.id)
        except Exception:
            log.warning("Locale lookup failed for blacklisted user %s", user.id)
        with i18n.locale(loc):
            # Same text as the join path (cogs/system/events.py).
            text = _(
                "You are blacklisted from bot. You can ask to be "
                "unblacklisted by send a message to "
                "<@228895251576782858>"
            )
        try:
            return await user.send(text)
        except discord.Forbidden:
            pass  # closed DMs
        except Exception:
            log.warning("Failed to DM blacklisted user %s", user.id, exc_info=True)
        return None

    @commands.hybrid_group(name="blacklist", aliases=["bl"], hidden=True)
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
            already_blacklisted = user.id in self.bot.blacklist
            await self.bot.db_pool.execute(query, user.id)
            self.bot.blacklist.add(user.id)
        await ctx.send(_("{user} blacklisted.").format(user=user))

        # Once banned the user usually shares no guild with the bot, so Discord
        # refuses the DM: send it first, and take it back below if no ban landed
        # in a guild they are in.
        dm = None
        member_guild_ids = set()
        if not already_blacklisted and not user.bot:
            member_guild_ids, bannable = await self._find_memberships(user)
            if bannable:
                dm = await self._send_notice(user)

        banned_as_member = False
        for g in self.bot.guilds:
            try:
                await g.ban(user, reason=BLACKLIST_BAN_REASON)
            except Exception:
                log.exception("Failed to ban %s in %s", user, g)
                continue
            if g.id in member_guild_ids:
                banned_as_member = True
            # An already banned user is a no-op ban: an older tempban expiry
            # would otherwise still lift the blacklist ban.
            await modactions.cancel_tempban_timers(self.bot.db_pool, g.id, user.id)

        if dm is not None and not banned_as_member:
            try:
                await dm.delete()
            except Exception:
                log.warning(
                    "Failed to take back the blacklist DM of %s", user.id, exc_info=True
                )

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
