import asyncio
import datetime
import logging

import discord
from discord.ext import commands

from cogs.config.arrivals import Burst
from cogs.moderation import modactions
from tools import channel_access, db, embed_creator, i18n, interactions, settings
from tools.i18n import N_, _
from tools.lru_cache import BoundedLRU
from tools.modchecks import everyone_can_read, outside_reader
from tools.views import AuthorLayoutView, LocaleLayoutView

log = logging.getLogger(__name__)

# message_id -> edited_timestamp of the last edit the mod-log posted. A message
# keeps its edited_timestamp after an author edit, so a LATER MESSAGE_UPDATE on
# it (Discord attaching a link preview, a flag change) still carries one - and,
# for a message no longer in the cache, nothing else tells it apart from a new
# edit. Same timestamp = same edit, never logged twice. Bot-wide and bounded:
# only guilds with a mod-log channel and the event on ever write here.
EDIT_DEDUP_CAPACITY = 4096

# How long, after the stamped edited_timestamp, an UNCACHED message's
# MESSAGE_UPDATE is still trusted as reporting that same edit. An author's own
# edit fires its MESSAGE_UPDATE within seconds of the edit; a LATER
# MESSAGE_UPDATE on the same message (a pin/unpin, a moderator suppressing its
# embeds, a link preview Discord attaches on its own well after the fact, or
# the guild only just enabling the mod-log after an old edit) still carries
# that same, now-stale edited_timestamp - Discord never clears it - and must
# not be logged as a fresh edit. The cached path needs no such gate: it
# compares actual content, so a content-free update (a pin) is already caught
# there regardless of how old the timestamp is.
EDIT_FRESHNESS = datetime.timedelta(seconds=60)

# Per-event embed colour (replaces the old random_colour() so the log reads at
# a glance: greens for "good", reds for bans, oranges/blurple for messages).
EVENT_COLOURS = {
    "join": 0x2ECC71,
    "leave": 0x95A5A6,
    "ban": 0xE74C3C,
    "unban": 0x2ECC71,
    "message_delete": 0xE67E22,
    "message_edit": 0x5865F2,
}

# Human labels for the panel's multi-select. Order defines the option order and
# the max_values (one per event key).
EVENT_LABELS = {
    "join": N_("Member joins"),
    "leave": N_("Member leaves / kicks"),
    "ban": N_("Member bans"),
    "unban": N_("Member unbans"),
    "message_delete": N_("Message deletions"),
    "message_edit": N_("Message edits"),
}

EVENT_KEYS = list(EVENT_LABELS)


def _event_lines(enabled):
    """One line per event, with a green dot on the logged ones."""
    return [
        f"{'🟢' if key in enabled else '⚪'} {_(label)}"
        for key, label in EVENT_LABELS.items()
    ]


# Embed titles for the shared member-event embed, keyed by the same action key
# used for EVENT_COLOURS.
MEMBER_EVENT_TITLES = {
    "join": N_("Member Joined"),
    "leave": N_("Member Left / Kicked"),
    "ban": N_("Member Banned"),
    "unban": N_("Member Unbanned"),
}


def _member_event_embed(user, action):
    """Build the shared join/leave/ban/unban embed for a member event.

    ``action`` is the event key (join/leave/ban/unban) used to look up both the
    title and the colour. Callers that need extra fields (e.g. join's account
    age) add them to the returned embed.
    """

    embed = discord.Embed(
        title=_(MEMBER_EVENT_TITLES[action]),
        description=f"{user.mention} ({user})",
        colour=EVENT_COLOURS[action],
        timestamp=discord.utils.utcnow(),
    )
    embed.set_thumbnail(url=user.display_avatar.url)
    embed.set_footer(text=_("ID: {id}").format(id=user.id))
    return embed


# ----------------------------------------------------------------------
# Interactive control panel (discord.ui)
# ----------------------------------------------------------------------
class LogChannelSelect(discord.ui.ChannelSelect):
    """Pick the text channel that mod-log embeds are sent to."""

    def __init__(self, panel):
        self.panel = panel
        super().__init__(
            channel_types=[discord.ChannelType.text],
            placeholder=_("Select the log channel..."),
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction):
        try:
            channel = self.values[0]
            problem = channel_access.refusal(
                interaction.guild, channel.id, "embed_links", actor=interaction.user
            )
            if problem:
                return await interactions.reply(interaction, problem)
            await self.panel.cog._set_channel(interaction.guild.id, channel.id)
            self.panel.channel_id = channel.id
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Mod-log panel channel select failed")
            await embed_creator.notify_failure(interaction)


class EventSelect(discord.ui.Select):
    """Multi-select of which server events should be logged."""

    def __init__(self, panel):
        self.panel = panel
        enabled = panel._enabled_set()
        options = [
            discord.SelectOption(
                label=_(label),
                value=key,
                default=key in enabled,
            )
            for key, label in EVENT_LABELS.items()
        ]
        super().__init__(
            placeholder=_("Choose which events to log..."),
            min_values=0,
            max_values=len(EVENT_KEYS),  # all six event keys
            options=options,
        )

    async def callback(self, interaction):
        try:
            selected = list(self.values)
            await self.panel.cog._set_events(interaction.guild.id, selected)
            self.panel.events = selected
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Mod-log panel event select failed")
            await embed_creator.notify_failure(interaction)


class _DisableButton(discord.ui.Button):
    def __init__(self, panel):
        self.panel = panel
        super().__init__(label=_("Disable logging"), style=discord.ButtonStyle.danger)

    async def callback(self, interaction):
        try:
            await self.panel.cog._disable(interaction.guild.id)
            self.panel.channel_id = None
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Mod-log panel disable failed")
            await embed_creator.notify_failure(interaction)


# ----------------------------------------------------------------------
# Edit a LayoutView panel in place with view=-only (no embed/content)
# ----------------------------------------------------------------------
async def _refresh_layout(interaction, message, view):
    """Edit a LayoutView panel in place with ``view=`` only (no embed/content).

    A Components V2 message carries its content inside the view and Discord
    rejects an ``embed=`` on such an edit. Tries the live interaction edit
    first, then falls back to editing the stored message when the interaction
    was already answered (e.g. a deferred modal submit).
    """

    await interactions.refresh_layout(
        interaction, message, view, surface="modlog panel"
    )


class ModLogPanel(AuthorLayoutView):
    """Author-restricted control panel for the mod-log: channel + event toggles.

    A single Components V2 :class:`~discord.ui.Container` in the house style
    established by the settings/welcome/Twitch panels. The deny wording
    matches AuthorLayoutView's default ("This panel isn't for you.", the same
    wording the old AuthorView-based panel used explicitly), so it is left
    unset here.
    """

    needs = "manage_guild"

    def __init__(self, cog, guild, author_id, *, channel_id, events, timeout=180):
        super().__init__(author_id, timeout=timeout)
        self.cog = cog
        self.guild = guild
        self.channel_id = channel_id
        # ``events`` is None (unset -> everything enabled) or an explicit list.
        self.events = events
        self._build()

    def _enabled_set(self):
        if self.events is None:
            return set(EVENT_KEYS)
        return set(self.events)

    def _build(self):
        """(Re)assemble the layout from the current channel/events state."""

        enabled = self._enabled_set()
        if self.channel_id:
            channel_value = f"<#{self.channel_id}>"
            problem = channel_access.refusal(
                self.guild, self.channel_id, "embed_links"
            )
            if problem:
                channel_value += "\n\u26a0\ufe0f " + problem
        else:
            channel_value = _("*Not set - logging is off.*")

        lines = _event_lines(enabled)

        container = discord.ui.Container(accent_colour=0x5865F2)
        header_lines = [
            "### " + _("Mod-log settings"),
            _(
                "Choose where server events are logged and which events to "
                "record. Changes apply instantly."
            ),
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(header_lines)))
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                "**" + _("Log channel") + ":** " + channel_value
            )
        )
        container.add_item(
            discord.ui.TextDisplay(
                "**" + _("Events") + "**\n" + "\n".join(lines)
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(LogChannelSelect(self)))
        container.add_item(discord.ui.ActionRow(EventSelect(self)))
        container.add_item(discord.ui.ActionRow(_DisableButton(self)))
        container.add_item(
            discord.ui.TextDisplay(
                "-# " + _("Only you can use these controls.")
            )
        )
        self.add_item(container)

    async def _rerender(self, interaction):
        """Re-render with a fresh panel so option defaults reflect new state."""

        new = ModLogPanel(
            self.cog,
            self.guild,
            self.author_id,
            channel_id=self.channel_id,
            events=self.events,
        )
        new.message = self.message
        self.stop()
        await _refresh_layout(interaction, self.message, new)


class ModLogStatusView(LocaleLayoutView):
    """Single-page Components V2 card: the current mod-log configuration for a
    guild (read-only, no controls)."""

    def __init__(self, guild, channel_id, events, *, timeout=180):
        super().__init__(timeout=timeout)
        self.message = None
        self._build(guild, channel_id, events)

    def _build(self, guild, channel_id, events):
        enabled_set = set(events) if events is not None else set(EVENT_KEYS)
        enabled = channel_id is not None
        channel_value = f"<#{channel_id}>" if channel_id else _("*Not set.*")
        status_value = (
            ("\U0001F7E2 " + _("Enabled"))
            if enabled
            else ("\U0001F534 " + _("Disabled"))
        )
        problem = (
            channel_access.refusal(guild, channel_id, "embed_links") if enabled else None
        )
        if problem:
            status_value = "\u26a0\ufe0f " + _("Nothing is logged right now.")
        lines = _event_lines(enabled_set)

        container = discord.ui.Container(accent_colour=0x5865F2)
        container.add_item(
            discord.ui.TextDisplay(
                "## " + _("Mod-log | {guild}").format(guild=guild.name)
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                _("**Status:** {status}\n**Log channel:** {channel}").format(
                    status=status_value, channel=channel_value
                )
            )
        )
        if problem:
            container.add_item(discord.ui.TextDisplay(problem))
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                "**" + _("Events") + "**\n" + "\n".join(lines)
            )
        )
        if not enabled:
            container.add_item(discord.ui.Separator())
            container.add_item(
                discord.ui.TextDisplay(
                    "-# " + _("Use `/modlog set` to choose a log channel.")
                )
            )
        self.add_item(container)


def _logged_text(channel, source, text, limit):
    """The message text for a mod-log field, or a notice when it is withheld.

    Copied message text is moderation evidence, the one use the Message
    Content intent is requested for: it only goes into a log channel that
    @everyone cannot read (an unverifiable channel counts as readable), and
    whose readers can all read ``source``, where it was written.
    """
    if everyone_can_read(channel, unknown=True):
        return _(
            "*Hidden: everyone can read this log channel. Make it staff-only "
            "to see message text here.*"
        )
    outsider = outside_reader(channel, source)
    if outsider == "":
        return _(
            "*Hidden: I could not check who can read the channel of this message.*"
        )
    if outsider is not None:
        return _(
            "*Hidden: `{name}` can read this log channel, but not the channel of "
            "this message.*"
        ).format(name=outsider.replace("`", "'"))
    return text[:limit] or "\u200b"


class ModLog(commands.Cog):
    """Logs moderation actions and server events to a configured channel."""

    def __init__(self, bot):
        self.bot = bot
        self._recent_bans = set()
        # (guild_id, user_id, kind) keys for bot-initiated actions whose own
        # case embed is already posted by the moderation cog; the matching
        # listener skips its duplicate embed. Keys auto-expire after ~10s.
        self._suppressed = set()
        # guild_id -> channel_id | None (negative-cached: None means "looked up,
        # not configured", so unconfigured guilds never re-query).
        self._channels = {}
        self._unseen = Burst()  # departures of members who were not cached
        self._logged_edits = BoundedLRU(EDIT_DEDUP_CAPACITY)

    def suppress(self, guild_id, user_id, kind):
        """Mark a bot-initiated action so its listener skips the duplicate embed.

        The moderation cog posts its own case embed for ban/kick/unban, so the
        matching gateway listener ('ban'/'unban'/'remove') would otherwise log
        the same action twice. The key auto-expires after ~10s in case the
        gateway event never arrives (e.g. the action failed).
        """
        key = (guild_id, user_id, kind)
        self._suppressed.add(key)
        asyncio.get_running_loop().call_later(
            10, self._suppressed.discard, key
        )

    def unsuppress(self, guild_id, user_id, kind):
        """The action was refused: its next event is somebody else's."""
        self._suppressed.discard((guild_id, user_id, kind))

    # -- settings helpers (shared by panel + fallback subcommands) ------
    async def _set_channel(self, guild_id, channel_id):
        await db.upsert_guild_value(
            self.bot.db_pool, "modlog", "channel_id", guild_id, channel_id
        )
        self._channels[guild_id] = channel_id

    async def _disable(self, guild_id):
        await self.bot.db_pool.execute(
            "DELETE FROM modlog WHERE guild_id = $1;", guild_id
        )
        self._channels[guild_id] = None

    async def _get_events(self, guild_id):
        return await settings.get_guild(
            self.bot.db_pool, guild_id, "modlog_events", None
        )

    async def _set_events(self, guild_id, events):
        await settings.set_guild(
            self.bot.db_pool, guild_id, "modlog_events", events
        )

    async def _enabled(self, guild_id, key):
        """True if ``key`` should be logged. Unset settings = all enabled."""

        events = await self._get_events(guild_id)
        if events is None:
            return True
        return key in events

    # -- commands -------------------------------------------------------
    # SECURITY: every subcommand below repeats guild_only + has_permissions.
    # That is NOT redundant with the group's own checks. discord.py forces
    # ``HybridGroup.invoke_without_command = True``, so Group.invoke takes the
    # ``early_invoke = False`` branch and never calls the group's prepare() -
    # the group's checks run ONLY on a bare ``?modlog``. The slash path is worse
    # still: HybridAppCommand._check_can_run consults ``self.wrapped.checks``,
    # i.e. the SUBCOMMAND's checks alone. A check that lives only on the parent
    # gates neither path for a subcommand.
    #
    # Discord cannot run a bare group: on slash the panel is `/modlog panel`,
    # and that fallback runs the group's OWN checks.
    @commands.hybrid_group(name="modlog", fallback="panel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def modlog(self, ctx):
        """Open the moderation-log control panel."""

        if ctx.invoked_subcommand is not None:
            return

        # Warm the cache so we can render the current channel, then build the
        # panel from current state.
        await self.get_log_channel(ctx.guild)
        channel_id = self._channels.get(ctx.guild.id)
        events = await self._get_events(ctx.guild.id)
        view = ModLogPanel(
            self, ctx.guild, ctx.author.id, channel_id=channel_id, events=events
        )
        view.message = await ctx.send(view=view)

    @modlog.command(name="set")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(channel="The channel to send moderation logs to.")
    async def modlog_set(self, ctx, channel: discord.TextChannel):
        """Set the channel where moderation logs are sent."""

        problem = channel_access.refusal(
            ctx.guild, channel, "embed_links", actor=ctx.author
        )
        if problem:
            return await ctx.send(problem, ephemeral=True)
        await self._set_channel(ctx.guild.id, channel.id)
        description = _("Mod-log channel set to {channel}.").format(
            channel=channel.mention
        )
        if everyone_can_read(channel, unknown=False):
            description += "\n" + _(
                "Heads up: everyone can read {channel}, so edited and deleted "
                "message text is hidden there. Make it staff-only to see it."
            ).format(channel=channel.mention)
        embed = discord.Embed(
            title=_("Mod log"),
            description=description,
            colour=EVENT_COLOURS["join"],
        )
        await ctx.send(embed=embed)

    @modlog.command(name="disable")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def modlog_disable(self, ctx):
        """Turn off the moderation log."""

        await self._disable(ctx.guild.id)
        embed = discord.Embed(
            title=_("Mod log"),
            description=_("Mod-log has been disabled for this guild."),
            colour=EVENT_COLOURS["leave"],
        )
        await ctx.send(embed=embed)

    @modlog.command(name="status")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def modlog_status(self, ctx):
        """Show the current moderation-log configuration."""

        await self.get_log_channel(ctx.guild)
        channel_id = self._channels.get(ctx.guild.id)
        events = await self._get_events(ctx.guild.id)
        view = ModLogStatusView(ctx.guild, channel_id, events)
        view.message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    # -- channel resolution + send funnel -------------------------------
    async def get_log_channel(self, guild):
        if guild is None:
            return None

        gid = guild.id
        if gid not in self._channels:
            query = "SELECT channel_id FROM modlog WHERE guild_id = $1;"
            self._channels[gid] = await self.bot.db_pool.fetchval(query, gid)

        cid = self._channels[gid]
        return guild.get_channel(cid) if cid else None

    async def post_action(self, guild, embed):
        """Send a pre-built embed to the guild's configured log channel.

        The single funnel the moderation and automod cogs use (via
        ``ml = self.bot.get_cog('ModLog'); await ml.post_action(...)``); this
        cog's own event listeners route through it too.
        """

        channel = await self.get_log_channel(guild)
        if channel is None:
            return
        try:
            await channel.send(embed=embed)
        except Exception:
            log.exception("Failed to send mod-log message")

    # -- event listeners ------------------------------------------------
    @commands.Cog.listener()
    async def on_member_ban(self, guild, user):
        # Always record the ban so on_raw_member_remove can dedup the resulting
        # leave, regardless of which events are enabled.
        key = (guild.id, user.id)
        self._recent_bans.add(key)
        asyncio.get_running_loop().call_later(
            5, self._recent_bans.discard, key
        )

        # A bot ban already posted its own case embed; skip the duplicate here
        # (the recent-ban dedup above still applies to the resulting leave).
        skey = (guild.id, user.id, "ban")
        if skey in self._suppressed:
            self._suppressed.discard(skey)
            return

        if not await self._enabled(guild.id, "ban"):
            return

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            embed = _member_event_embed(user, "ban")
        await self.post_action(guild, embed)

    @commands.Cog.listener()
    async def on_member_unban(self, guild, user):
        # Any unban (Discord UI, blacklist removal, ?unban) makes a pending
        # tempban expiry meaningless, and left alone it could lift a later ban.
        await modactions.cancel_tempban_timers(self.bot.db_pool, guild.id, user.id)

        # A bot unban already posted its own case embed; skip the duplicate.
        skey = (guild.id, user.id, "unban")
        if skey in self._suppressed:
            self._suppressed.discard(skey)
            return

        if not await self._enabled(guild.id, "unban"):
            return

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            embed = _member_event_embed(user, "unban")
        await self.post_action(guild, embed)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload):
        # The raw event: on_member_remove only fires for a cached member, and most of
        # a large server is not (see cogs/config/goodbye.py).
        guild, member = self.bot.get_guild(payload.guild_id), payload.user
        if guild is None or (guild.id, member.id) in self._recent_bans:
            return
        # Yasuho's own ban, whose leave came before the ban event.
        if (guild.id, member.id, "ban") in self._suppressed:
            return

        # A bot kick already posted its own case embed; skip the duplicate.
        skey = (guild.id, member.id, "remove")
        if skey in self._suppressed:
            self._suppressed.discard(skey)
            return

        if not await self._enabled(guild.id, "leave"):
            return

        # Pruning a server removes hundreds of members nobody has seen lately: their
        # cards stop while it lasts.
        if not isinstance(member, discord.Member) and self._unseen.record(guild.id):
            return

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            embed = _member_event_embed(member, "leave")
        await self.post_action(guild, embed)

    @commands.Cog.listener()
    async def on_member_join(self, member):
        if not await self._enabled(member.guild.id, "join"):
            return

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, member.guild)):
            embed = _member_event_embed(member, "join")
            embed.add_field(
                name=_("Account created"),
                value=discord.utils.format_dt(member.created_at, "R"),
            )
        await self.post_action(member.guild, embed)

    @commands.Cog.listener()
    async def on_message_delete(self, message):
        """Log a deletion - CACHED messages only, deliberately not the raw event.

        Unlike the edit listener below, this one is not moved to
        ``on_raw_message_delete``. A raw delete payload carries only IDs: no
        author, no content. Without an author this cog cannot even run its
        "skip bot messages" guard, so every bot-initiated cleanup in a guild
        (ticket transcripts, panel refreshes, moderation's own case embeds
        being replaced, automod's own deletions) would flood the log channel
        the moment the deleted message was not already in
        ``Client.cached_messages``. Without content there is nothing to show
        in the embed either. Covering the uncached case would need a
        dedicated bounded cache of recent message (author, content) - a
        separate feature, not a one-listener fix like the edit side got.
        """

        if message.author.bot or message.guild is None or not message.content:
            return

        if not await self._enabled(message.guild.id, "message_delete"):
            return

        channel = await self.get_log_channel(message.guild)
        if channel is None:
            return

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, message.guild)):
            embed = discord.Embed(
                title=_("Message Deleted"),
                colour=EVENT_COLOURS["message_delete"],
                timestamp=discord.utils.utcnow(),
            )
            embed.set_thumbnail(url=message.author.display_avatar.url)
            embed.add_field(
                name=_("Author"), value=f"{message.author.mention} ({message.author})"
            )
            embed.add_field(name=_("Channel"), value=message.channel.mention)
            embed.add_field(
                name=_("Content"),
                value=_logged_text(channel, message.channel, message.content, 1024),
                inline=False,
            )
            jump = getattr(message, "jump_url", None)
            if jump:
                embed.add_field(
                    name=_("Jump"),
                    value=_("[Go to location]({url})").format(url=jump),
                    inline=False,
                )
            embed.set_footer(text=_("ID: {id}").format(id=message.author.id))
        await self.post_action(message.guild, embed)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        """Log an edit - the RAW event, not ``on_message_edit``.

        WHY RAW. discord.py dispatches ``message_edit`` only when the edited
        message is still in ``ConnectionState``'s message cache
        (``parse_message_update``), and this bot never passes
        ``max_messages``, so that cache is the default 1000 entries BOT-WIDE
        across roughly 185 guilds. It turns over in seconds to minutes of
        traffic, so most edits were never logged - silently, with no error
        and no sign anything was missing - and a moderator reading the log
        had no way to know it was incomplete. ``raw_message_edit`` fires on
        EVERY MESSAGE_UPDATE, cached or not, and since discord.py 2.5
        ``payload.message`` is a fully built :class:`discord.Message`, so
        nothing has to be fetched to log it.

        ORDERING (this is a hot listener - every link-preview unfurl Discord
        attaches to ANY message, in ANY guild, on its own, also fires
        MESSAGE_UPDATE here, seconds after the fact):

        1. bot/DM guard, free;
        2. the content-changed gate, free and SYNCHRONOUS, before any
           ``await``. With the message cached it is the exact comparison the
           old listener made (``payload.cached_message.content``). Without
           it, an unfurl is told apart from a real edit by
           ``edited_timestamp``: Discord sets that only when the AUTHOR
           edits, never when it attaches an embed or flips a flag - so an
           uncached unfurl, which we now see for every guild on every embed
           Discord attaches, costs nothing beyond this check. For an
           uncached message that DOES carry an ``edited_timestamp``, the same
           synchronous step also rejects one that is not FRESH (see
           ``EDIT_FRESHNESS``): that field is never cleared, so a pin, an
           embed suppression or a late unfurl on a message edited long ago
           would otherwise read as a brand-new edit;
        3. only then the per-guild gates, cheapest first: the log-channel
           lookup (a dict cache, including a negative ``None`` entry after
           the first DB read, so a guild with no mod-log costs one dict hit
           per edit once warm) before ``_enabled`` (a settings read behind
           its own cache). A guild with no configured channel therefore never
           even asks whether the event is enabled.

        The embed shows the cached "before" content when the message was
        still in the cache, or a placeholder when it was not - which, at the
        scale this project designs for, is most of the time. That is the
        trade going raw makes: coverage of every edit, at the cost of not
        always knowing what the message used to say.
        """

        after = getattr(payload, "message", None)
        if after is None or after.author.bot or after.guild is None:
            return

        before = getattr(payload, "cached_message", None)
        if before is not None:
            if before.content == after.content:
                return
            if not before.content and not after.content:
                return
        else:
            edited_at = getattr(after, "edited_timestamp", None)
            if edited_at is None:
                return
            # Freshness gate (synchronous, before any await - see
            # EDIT_FRESHNESS above): an uncached message's edited_timestamp
            # never clears, so without this a pin, an embed suppression or a
            # late link-preview unfurl on a message edited long ago would be
            # logged as a brand-new "Message Edited".
            if discord.utils.utcnow() - edited_at > EDIT_FRESHNESS:
                return

        channel = await self.get_log_channel(after.guild)
        if channel is None:
            return

        if not await self._enabled(after.guild.id, "message_edit"):
            return

        # Check and record with no await in between, so two updates for the
        # same edit arriving together cannot both get through.
        edited_at = getattr(after, "edited_timestamp", None)
        if edited_at is not None:
            if self._logged_edits.get(after.id) == edited_at:
                return
            self._logged_edits[after.id] = edited_at

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, after.guild)):
            if before is not None:
                before_value = _logged_text(channel, after.channel, before.content, 512)
            else:
                before_value = _(
                    "*Not in the bot's cache - previous content unknown.*"
                )

            embed = discord.Embed(
                title=_("Message Edited"),
                colour=EVENT_COLOURS["message_edit"],
                timestamp=discord.utils.utcnow(),
            )
            embed.set_thumbnail(url=after.author.display_avatar.url)
            embed.add_field(
                name=_("Author"), value=f"{after.author.mention} ({after.author})"
            )
            embed.add_field(name=_("Channel"), value=after.channel.mention)
            embed.add_field(name=_("Before"), value=before_value, inline=False)
            embed.add_field(
                name=_("After"),
                value=_logged_text(channel, after.channel, after.content, 512),
                inline=False,
            )
            jump = getattr(after, "jump_url", None)
            if jump:
                embed.add_field(
                    name=_("Jump"),
                    value=_("[Go to message]({url})").format(url=jump),
                    inline=False,
                )
            embed.set_footer(text=_("ID: {id}").format(id=after.author.id))
        await self.post_action(after.guild, embed)


async def setup(bot):
    await bot.add_cog(ModLog(bot))
