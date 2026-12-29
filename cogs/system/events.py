import logging
from itertools import cycle

import discord
from discord.ext import commands, tasks

from cogs.moderation import mute_perms
from cogs.moderation.blacklist import BLACKLIST_JOIN_BAN_REASON
from tools import (
    autoroles,
    botstats_growth,
    i18n,
    modchecks,
    premium,
    retention,
    role_audit,
    settings,
)
from tools.i18n import _

log = logging.getLogger(__name__)

status = cycle(["@Yasuho help", "https://yasuho.xyz"])

# Discord's error code for a member who is not in the server any more.
UNKNOWN_MEMBER = 10007

# guild_settings key, written by the web dashboard: true = the auto-roles are for
# people only. Absent, or anything but true, means bots receive it too.
AUTOROLE_SKIP_BOTS_KEY = "autorole_skip_bots"


async def autorole_skips_bots(pool, guild_id) -> bool:
    """Whether this server keeps its auto-roles from bots."""
    return await settings.get_guild(pool, guild_id, AUTOROLE_SKIP_BOTS_KEY) is True


def _ban_can_succeed(member) -> bool:
    """Whether the bot can ban ``member`` here, from its cached permissions.

    Without this, a guild where the bot lacks Ban Members (or sits below the
    member) would DM the blacklist notice on every join for a ban that never
    happens. Only gates the DM: the ban itself is still attempted.
    """
    guild = member.guild
    me = guild.me
    if me is None or not me.guild_permissions.ban_members:
        return False
    if member.id == guild.owner_id:
        return False
    return member.top_role < me.top_role


def can_give_autorole(role, guild) -> bool:
    """Whether Discord lets the bot give ``role`` in ``guild``.

    A grant Discord would refuse is not tried: every refusal counts towards its
    limit on invalid requests, which is for the whole bot.
    """
    return (
        modchecks.bot_can_assign_role(role, guild)
        and guild.me.guild_permissions.manage_roles
    )


class Events(commands.Cog):
    """Global event listeners (status loop, guild joins/leaves, member events)."""

    def __init__(self, bot):
        self.bot = bot
        self.status = status
        self.change_status.start()

    def cog_unload(self):
        self.change_status.cancel()

    @tasks.loop(seconds=20)
    async def change_status(self):
        try:
            await self.bot.change_presence(
                status=discord.Status.online,
                activity=discord.CustomActivity(
                    type=discord.ActivityType.custom,
                    emoji=discord.PartialEmoji(name="🌺"),
                    name=next(self.status),
                ),
            )
        except (discord.ConnectionClosed, ConnectionError):
            # The tick landed while the gateway was mid-reconnect, so the write
            # hit a closing socket. This is transient and self-heals (the next
            # tick retries on the resumed connection), so it is not worth an
            # ERROR + traceback - just note it at debug.
            log.debug("status rotation skipped: gateway reconnecting")
        except Exception:
            # Never let a one-off failure permanently stop the rotation;
            # the next iteration will try again.
            log.exception("status rotation failed")

    @change_status.before_loop
    async def before_change_status(self):
        log.info("Waiting for bot to be ready to set custom status.")
        await self.bot.wait_until_ready()

    @change_status.error
    async def change_status_error(self, error):
        log.exception("status rotation loop crashed; restarting", exc_info=error)
        self.change_status.restart()

    @commands.Cog.listener()
    async def on_guild_join(self, guild):
        # A rejoin inside the grace period restores the existing configuration.
        # Cancel its scheduled purge and refill the startup caches evicted when
        # the bot left.
        try:
            cancelled = await retention.cancel_guild_purge(
                self.bot.db_pool, guild.id
            )
            row = await self.bot.db_pool.fetchrow(
                "SELECT "
                "(SELECT prefix FROM prefixes WHERE guild_id = $1) AS prefix, "
                "(SELECT role_id FROM muterole WHERE guild_id = $1) AS muterole",
                guild.id,
            )
            for attr, value in (
                ("prefixes", row["prefix"]),
                ("autoroles", await autoroles.load_one(self.bot.db_pool, guild.id)),
                ("muteroles", row["muterole"]),
            ):
                cache = getattr(self.bot, attr)
                if value is None:
                    cache.pop(guild.id, None)
                else:
                    cache[guild.id] = value

            leveling = self.bot.get_cog("Leveling")
            if leveling is not None:
                await leveling.refresh_guild_config(guild.id)

            rooms = self.bot.get_cog("TemporaryRooms")
            if rooms is not None:
                rooms._index_guild(
                    guild.id, await rooms._load_hubs(guild.id)
                )
            if cancelled:
                log.info(
                    "Cancelled scheduled data purge after guild %s rejoined",
                    guild.id,
                )
        except Exception:
            # Joining must remain usable during a retention DB outage; the
            # maintenance worker also refuses to purge active cached guilds.
            log.exception(
                "Failed to cancel/restore retention state for guild %s",
                guild.id,
            )
        # The departure dropped these two maps too, and nothing reads them again
        # before the next complete reconciliation (up to 6 hours).
        try:
            for refresh in (
                self.bot.premium.refresh_entitlement_scope,
                self.bot.premium.refresh_grant_scope,
            ):
                await refresh(self.bot.db_pool, "guild", guild_id=guild.id)
        except Exception:
            log.exception("Yasuho+ of guild %s not read again on join", guild.id)
        # Last, so the statistic can never delay or break the restore above;
        # record_guild_event swallows and logs its own failures.
        await botstats_growth.record_guild_event(self.bot.db_pool, guild, "join")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        # Discord re-announces some long-gone guilds on each new session, while
        # they are still READY stubs: their deadline holds and it is not a leave.
        already_gone = guild.unavailable
        try:
            purge_after = await retention.schedule_guild_purge(
                self.bot.db_pool, guild.id, keep_existing=already_gone
            )
            if not already_gone:
                log.info(
                    "Guild %s data scheduled for purge at %s",
                    guild.id,
                    purge_after.isoformat(),
                )
        except Exception:
            # Never turn a transient outage into immediate data loss.
            log.exception(
                "Failed to schedule data purge for departed guild %s", guild.id
            )
        finally:
            retention.invalidate_guild_caches(self.bot, guild.id)
        if already_gone:
            return
        await botstats_growth.record_guild_event(self.bot.db_pool, guild, "leave")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        # Verify if the member is blacklisted (cached in memory at startup).
        if member.id in self.bot.blacklist:
            # Once banned the user usually shares no guild with the bot, so
            # Discord refuses the DM: send it first, and take it back if the
            # ban then fails.
            dm = None
            if _ban_can_succeed(member):
                with i18n.locale(await i18n.resolve_guild_locale(self.bot, member.guild)):
                    text = _(
                        "You are blacklisted from bot. You can ask to be "
                        "unblacklisted by send a message to "
                        "<@228895251576782858>"
                    )
                try:
                    dm = await member.send(text)
                except discord.DiscordException:
                    # Broader than HTTPException on purpose: a RateLimited
                    # raised from the DM must never skip the ban below.
                    pass
            try:
                await member.guild.ban(member, reason=BLACKLIST_JOIN_BAN_REASON)
            except discord.HTTPException:
                if dm is not None:
                    try:
                        await dm.delete()
                    except discord.HTTPException:
                        pass
            return

        # The mute first: giving several roles takes a moment, and a muted member
        # who left to escape it must not talk meanwhile.
        try:
            await self._remute(member)
        except Exception:
            # Must not cost the member the auto-roles below.
            log.exception("Failed to check for a mute on rejoin")
        await self._give_autoroles(member)

    async def _remute(self, member):
        """Re-apply the mute role to evaders who left while muted and rejoined.

        The eager cache is consulted FIRST, exactly like the auto-roles: a guild
        with no mute role can never re-mute anyone, so its joins have no reason
        to pay a round trip to mutedmembers. Most guilds never configure one, and
        joins arrive in bursts (a raid, a bot re-invite), so this is the
        difference between a query per join and none at all.
        """
        guild_id = member.guild.id
        mute_role_id = self.bot.muteroles.get(guild_id)
        if not mute_role_id:
            return
        mute_role = member.guild.get_role(mute_role_id)
        if mute_role is None:
            return
        if role_audit.refuse_dangerous_role(
            mute_role, surface=role_audit.SURFACE_MUTEROLE, guild_id=guild_id
        ):
            return

        muted = await self.bot.db_pool.fetchval(
            "SELECT member_id FROM mutedmembers WHERE mguild_id = $1 AND member_id = $2;",
            guild_id,
            member.id,
        )
        if muted:
            try:
                await member.add_roles(
                    mute_role, reason="Re-muted on rejoin (mute evasion)"
                )
            except discord.HTTPException:
                log.exception("Failed to re-apply mute")
                return
            await self._log_remute(member)

    async def _log_remute(self, member):
        """Without this line, staff see a member who cannot talk and no reason."""
        modlog = self.bot.get_cog("ModLog")
        if modlog is None:
            return
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, member.guild)):
            embed = discord.Embed(
                title=_("Muted again on return"),
                description=_(
                    "{member} left while muted and came back. Use `unmute` to end it."
                ).format(member=f"{member.mention} ({member})"),
                colour=discord.Colour.orange(),
                timestamp=discord.utils.utcnow(),
            )
            embed.set_footer(text=_("ID: {id}").format(id=member.id))
        await modlog.post_action(member.guild, embed)

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        """The mute role taken off by hand ends the mute, like /unmute."""
        role_id = self.bot.muteroles.get(after.guild.id)
        if role_id and before.get_role(role_id) and not after.get_role(role_id):
            await self._forget_mute(after.guild, after.id, role_id)

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry):
        """The same for a member the bot has not cached: no member update then."""
        if entry.action is not discord.AuditLogAction.member_role_update:
            return
        role_id = self.bot.muteroles.get(entry.guild.id)
        removed = getattr(entry.changes.before, "roles", None) or ()
        if role_id and entry.target and any(r.id == role_id for r in removed):
            await self._forget_mute(entry.guild, entry.target.id, role_id)

    async def _forget_mute(self, guild, user_id, role_id):
        if guild.get_role(role_id) is None:
            return  # the role itself was deleted: nobody unmuted this member
        try:
            await self.bot.db_pool.execute(
                "DELETE FROM mutedmembers WHERE mguild_id = $1 AND member_id = $2;",
                guild.id,
                user_id,
            )
        except Exception:
            log.exception("Failed to forget a mute lifted by hand")

    async def _give_autoroles(self, member):
        """Give a new member the server's auto-roles, up to its limit."""
        guild = member.guild
        stored = self.bot.autoroles.get(guild.id)
        if not stored:
            return
        if member.bot:  # only a bot's join pays this read
            try:
                if await autorole_skips_bots(self.bot.db_pool, guild.id):
                    return
            except Exception:
                # Unreadable counts as the default.
                log.exception("Failed to read the auto-role bot setting")
        limit = premium.resolve_guild_limits(self.bot, guild.id).max_autoroles
        # One call per role: add_roles(*roles) stops at the first refusal, and
        # atomic=False rewrites the whole role list from the cache, which could
        # take back a role another bot has just given.
        for role_id in stored[:limit]:
            # Checked right before each grant: the ones before it may have waited.
            role = guild.get_role(role_id)
            if (
                role is None
                or not can_give_autorole(role, guild)
                or role_audit.refuse_dangerous_role(
                    role, surface=role_audit.SURFACE_AUTOROLE, guild_id=guild.id
                )
            ):
                continue
            try:
                await member.add_roles(role)
            except discord.HTTPException as exc:
                if exc.code == UNKNOWN_MEMBER:  # already gone
                    return
            except Exception:
                # A dropped connection must not cost the member the next ones.
                log.exception("Failed to give an auto-role")

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        """Keep the mute role effective in a channel created after the mute.

        The deny shape is NOT written here. It is asked of
        :func:`cogs.moderation.mute_perms.apply`, the one writer the mute
        role's creation path and ``?mutesync`` also go through.

        It used to be written here, inline, and that copy is exactly how the
        thread hole survived being fixed: this listener re-applied the OLD shape
        (``send_messages`` for text, ``speak`` for voice, and no forum branch at
        all), so in a guild where the mute role was correct, every channel
        created afterwards re-opened it - and a new forum, being nothing but
        threads, came up 100% unmuted. Two copies of a permission shape is one
        copy too many.
        """
        mute_role_id = self.bot.muteroles.get(channel.guild.id)
        if not mute_role_id:
            return
        mute_role = channel.guild.get_role(mute_role_id)
        if mute_role is None:
            return
        await mute_perms.apply(channel, mute_role, channel.guild.me)

async def setup(bot):
    await bot.add_cog(Events(bot))
