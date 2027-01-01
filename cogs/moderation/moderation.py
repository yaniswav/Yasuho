import datetime
import logging
import re
import typing

import discord
from discord.ext import commands

from . import modactions, mute_perms
from cogs.moderation.warns import (  # noqa: F401  (WarningsView re-exported for back-compat)
    WarningsView,
    Warns,
)
from tools import db, duration_choices, i18n, modchecks, role_audit
from tools.config_loader import config_loader
from tools.formats import random_colour, unquoted
from tools.i18n import N_, _, ngettext
from tools.interactions import notify_failure
from tools.members import MemberConverter, load_all
from tools.paginator import Paginator, paginate_lines
from tools.time import ShortTime
from tools.views import AuthorView, LocaleLayoutView, LocaleModal

log = logging.getLogger(__name__)

# Discord's code for a member who is not connected to voice.
NOT_IN_VOICE = 40032
# The longest timeout Discord accepts.
MAX_MUTE = datetime.timedelta(days=28)
# "1.5h spam", "for 2 days": maybe a duration, which was not read as one.
A_NUMBER_FIRST = re.compile(r"\W*(?:\w+\s+)?\d")

E_VERIF = config_loader.getstr("Emojis", "verif")
CASE_HISTORY_CAP = 250


def trim_reason(reason):
    """Truncate a moderation reason to 100 characters, appending an ellipsis when clipped."""
    return reason if len(reason) <= 100 else f"{reason[:100]}..."


class MuteTime:
    """How long a mute lasts: "10m", "2 jours", "1h30", <t:...>.

    ``seconds`` counts from now, not from the message: the form that completes a
    command runs it again minutes later.
    """

    def __init__(self, argument):
        self.typed = argument
        found = duration_choices.leading_duration(argument)
        if found and not found[1]:
            self.seconds = found[0]
        else:
            until = ShortTime(argument).dt
            self.seconds = (until - discord.utils.utcnow()).total_seconds()

    @classmethod
    async def convert(cls, ctx, argument):
        return cls(argument)


class VisibleVoiceChannel(discord.app_commands.Transformer, commands.Converter):
    """A voice channel the invoker can see: Discord's picker on slash; a name
    (in any case), a mention or an id on prefix.

    A channel they cannot see is reported exactly like one that does not exist,
    so the reply never confirms that a hidden channel is there.
    """

    @property
    def type(self):
        return discord.AppCommandOptionType.channel

    @property
    def channel_types(self):
        return [discord.ChannelType.voice]

    async def transform(self, interaction, value):
        channel = interaction.guild.get_channel(value.id)
        if channel is None:
            raise self._not_found(value.name)
        return channel

    @staticmethod
    def _not_found(name):
        # The error report quotes the name safely and in the member's language.
        return commands.ChannelNotFound(name)

    async def convert(self, ctx, argument):
        def visible(channel):
            return channel.permissions_for(ctx.author).view_channel

        try:
            channel = await commands.VoiceChannelConverter().convert(ctx, argument)
            if channel.guild == ctx.guild and visible(channel):
                return channel
        except commands.ChannelNotFound:
            pass
        # As typed first: a name may really have quotes around it.
        for wanted in (argument.strip(), unquoted(argument)):
            for channel in ctx.guild.voice_channels:
                if channel.name.casefold() == wanted.casefold() and visible(channel):
                    return channel
        raise self._not_found(unquoted(argument))


class _MentionFallback:
    """Minimal stand-in for a user who is no longer reachable.

    Lets ``modactions.case_embed`` render a bare mention + id for someone who
    has left the guild, exactly as the old hand-rolled embed did. It exposes
    only ``id`` and ``mention`` (and deliberately no ``display_avatar``), so the
    embed simply omits the thumbnail.
    """

    __slots__ = ("id",)

    def __init__(self, user_id):
        self.id = user_id

    @property
    def mention(self):
        return f"<@{self.id}>"


class ConfirmView(AuthorView):
    """Author-restricted Confirm/Cancel prompt for dangerous moderation actions.

    The invoker presses Confirm or Cancel; the caller waits on the view and reads
    ``self.value`` (``True`` confirmed, ``False``/``None`` aborted).
    """

    def __init__(self, author_id, *, needs, timeout=30):
        super().__init__(
            author_id, timeout=timeout, deny_message="This menu isn't for you."
        )
        self.needs = needs
        self.value = None

    async def _finish(self, interaction, value):
        self.value = value
        for child in self.children:
            child.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except discord.HTTPException:
            log.exception("Confirm view failed to update")
        finally:
            self.stop()

    @discord.ui.button(label=N_("Confirm"), style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        await self._finish(interaction, True)

    @discord.ui.button(label=N_("Cancel"), style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await self._finish(interaction, False)


class ReasonEditModal(LocaleModal):
    """Edit a case's reason via a paragraph input prefilled with its current value.

    Opened from the interactive (slash) ``reason`` path once the case row has
    been resolved. On submit it reuses the cog's UPDATE + case-embed + mod-log
    plumbing so both the text and interactive paths persist identically.
    """

    needs = "manage_messages"

    def __init__(self, cog, guild, row):
        super().__init__(
            title=_("Edit reason - case #{number}").format(
                number=row["case_number"]
            )[:45]
        )
        self.cog = cog
        self.guild = guild
        self.row = row

        self.reason_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=modchecks.MAX_REASON_LENGTH,
            # Older cases may hold a longer reason; a default past max_length
            # makes Discord reject the whole modal.
            default=(row["reason"] or "")[: modchecks.MAX_REASON_LENGTH],
        )
        self.add_item(
            discord.ui.Label(
                text=_("New reason"), component=self.reason_input
            )
        )

    async def on_submit(self, interaction):
        new_reason = (self.reason_input.value or "").strip()
        if not new_reason:
            return await notify_failure(
                interaction, _("The reason can't be empty.")
            )

        try:
            row = await self.cog.bot.db_pool.fetchrow(
                # By id too: the number of a removed warn is given to the next case.
                "UPDATE cases SET reason = $3 "
                "WHERE guild_id = $1 AND case_number = $2 AND id = $4 RETURNING *;",
                self.guild.id,
                self.row["case_number"],
                new_reason,
                self.row["id"],
            )
            if row is None:
                return await notify_failure(
                    interaction,
                    _("No case #{number} found in this server.").format(
                        number=self.row["case_number"]
                    ),
                )

            embed = await self.cog._updated_case_embed(
                self.guild, row, interaction.user
            )
            await interaction.response.send_message(embed=embed)
            await self.cog._post_modlog(self.guild, embed)
        except Exception:
            log.exception("Failed to edit case reason via modal")
            await notify_failure(
                interaction, _("Sorry, I couldn't update that reason.")
            )


class NewUsersView(LocaleLayoutView):
    """Newest members rendered as a Components V2 layout.

    A single container holds one Section per member (their avatar as a Thumbnail
    accessory beside a TextDisplay of join/create relative timestamps), with
    Separators between. The member list is capped so the component budget holds.
    """

    MAX_MEMBERS = 8

    def __init__(self, members, *, timeout=180):
        super().__init__(timeout=timeout)

        container = discord.ui.Container(accent_colour=random_colour())
        container.add_item(discord.ui.TextDisplay(_("## New Members")))

        for member in members[: self.MAX_MEMBERS]:
            container.add_item(discord.ui.Separator())
            body = _(
                "**{member}** (ID: {id})\njoined {joined}, created {created}"
            ).format(
                member=member.mention,
                id=member.id,
                joined=discord.utils.format_dt(member.joined_at, "R"),
                created=discord.utils.format_dt(member.created_at, "R"),
            )
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(body),
                    accessory=discord.ui.Thumbnail(member.display_avatar.url),
                )
            )

        self.add_item(container)


def _unfit_mute_role():
    return _(
        "I can't use this server's mute role: it must be an ordinary role without "
        "moderation permissions. Choose another one on the website."
    )


def _refused_channels_line(count):
    """The warning for channels where the mute role could not be fully applied."""
    return ngettext(
        "{count} channel refused the change - check my role position "
        "and permissions there.",
        "{count} channels refused the change - check my role position "
        "and permissions there.",
        count,
    ).format(count=count)


# How far back /clean looks for the member's messages.
CLEAN_SEARCH = 1000


class Moderation(commands.Cog):
    """Ultracool moderator commands"""

    def __init__(self, bot):
        self.bot = bot
        # {mute role id: refused channels}, left by _ensure_mute_role for the
        # mute that created the role, which takes it out again.
        self._mute_refusals = {}
        self.units = {
            "minute": 60,
            "hour": 3600,
            "day": 86400,
            "week": 604800,
            "month": 2592000,
        }

    async def _post_modlog(self, guild, embed):
        """Funnel a mod-action embed to the guild's configured mod-log channel."""
        await modactions.funnel_action(self.bot, guild, embed)

    async def _no_perms(self, ctx):
        """Standard 'Discord refused' notice, which goes away by itself."""
        await ctx.send(
            _(
                "Discord won't let me do that: I am missing a permission, or my role "
                "is too low in this server's role list."
            ),
            delete_after=modchecks.REFUSAL_SECONDS,
        )

    async def _action_failed(self, ctx, error, absent):
        """Say why Discord refused a kick, a ban or an unban.

        ``absent`` is the answer when the target is simply not there; only a
        real refusal is reported as a missing permission.
        """
        if isinstance(error, discord.NotFound):
            await ctx.send(absent, delete_after=modchecks.REFUSAL_SECONDS)
        elif isinstance(error, discord.Forbidden):
            await self._no_perms(ctx)
        else:
            await ctx.send(
                _("Something went wrong, please try again."), delete_after=modchecks.REFUSAL_SECONDS
            )

    async def _not_moved(self, ctx, error):
        """Why a member could not be moved, or taken out of a voice channel."""
        absent = _("This member is not in a voice channel.")
        if getattr(error, "code", None) == NOT_IN_VOICE:
            return await ctx.send(absent, delete_after=modchecks.REFUSAL_SECONDS)
        await self._action_failed(ctx, error, absent)

    async def _edit_confirm(self, ctx, **kwargs):
        """Edit the stored confirm-prompt message in place, ignoring HTTP errors."""
        try:
            await ctx.confirm_message.edit(**kwargs)
        except discord.HTTPException:
            pass

    async def _confirm(self, ctx, embed, *, needs, timeout=30):
        """Send a danger-action confirm prompt and wait for the author's choice.

        Builds a ConfirmView locked to the invoker, sends ``embed`` with it, then
        waits and returns True only if Confirm was pressed by somebody who still has
        the server permission ``needs``. The prompt message is
        stored on ``ctx`` as ``confirm_message`` so callers can edit it in place
        to show the cancelled/result embed exactly as before.
        """
        view = ConfirmView(ctx.author.id, needs=needs, timeout=timeout)
        view.message = await ctx.send(embed=embed, view=view)
        ctx.confirm_message = view.message
        await view.wait()
        return bool(view.value)

    async def _get_mute_role_id(self, guild_id):
        """Return the guild's mute-role id from the bot cache, DB-filling on a miss."""
        role_id = self.bot.muteroles.get(guild_id)
        if role_id is not None:
            return role_id
        role_id = await self.bot.db_pool.fetchval(
            "SELECT role_id FROM muterole WHERE guild_id = $1;", guild_id
        )
        if role_id is not None:
            # No eager_cache_lock here, unlike the WRITERS of this map: this is
            # a read-through fill of a value that is already in the row, so a
            # reload discarding it costs one re-read, never a wrong answer.
            self.bot.muteroles[guild_id] = role_id
        return role_id

    async def _updated_case_embed(self, guild, row, editor):
        """The card of a case whose reason ``editor`` changed, for the channel and
        the mod-log: in the server's language."""
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            embed = self._case_record_embed(guild, row)
            embed.add_field(name=_("Updated by"), value=editor.mention, inline=False)
        return embed

    def _case_record_embed(self, guild, row):
        """Render a stored case row (DB record) as a consistent case embed.

        Thin wrapper over ``modactions.case_embed``: resolves the
        target/moderator from cache when possible and degrades to a bare-mention
        shim when they are no longer reachable (e.g. the user left the guild),
        then restamps the embed with the case's stored creation time.
        """
        target = (
            guild.get_member(row["user_id"])
            or self.bot.get_user(row["user_id"])
            or _MentionFallback(row["user_id"])
        )
        moderator = (
            guild.get_member(row["moderator_id"])
            or self.bot.get_user(row["moderator_id"])
            or _MentionFallback(row["moderator_id"])
        )

        embed = modactions.case_embed(
            row["case_number"],
            row["action"],
            target,
            moderator,
            row["reason"],
            row["expires"],
        )
        # case_embed stamps "now" for live actions; a stored record must reflect
        # when the case was actually created.
        embed.timestamp = row["created_at"]
        return embed

    @commands.hybrid_command(aliases=["newmembers"])
    @commands.guild_only()
    @discord.app_commands.describe(count="How many members to show, up to 8 (5 if empty).")
    async def newusers(self, ctx, *, count: int = 5):
        """Show the newest members of the server."""
        try:
            count = max(1, min(count, NewUsersView.MAX_MEMBERS))

            async with ctx.typing():
                if not await load_all(ctx.guild):
                    await ctx.send(_("Sorry, I couldn't load the newest members."))
                    return

                # joined_at can be None (members cached from a partial payload):
                # they have no join date to rank, and the view renders it.
                members = sorted(
                    (m for m in ctx.guild.members if m.joined_at is not None),
                    key=lambda m: m.joined_at,
                    reverse=True,
                )[:count]

                # A LayoutView carries its own content, so it is sent with no
                # embed and no content. It renders member mentions via
                # TextDisplay, so suppress pings on send.
                view = NewUsersView(members)
                await ctx.send(
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

        except Exception:
            log.exception("Failed to send new members view")
            await ctx.send(_("Sorry, I couldn't load the newest members."))

    @commands.hybrid_command(name="kick", aliases=["k"])
    @commands.guild_only()
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_permissions(kick_members=True)
    @discord.app_commands.describe(target="The member to kick.", reason="Why they're being kicked.")
    async def _kick(self, ctx, target: discord.User, *, reason: str = None):
        """Kick a member from the server."""

        if reason is None:
            reason = modactions.NO_REASON

        err = modchecks.reason_error(reason)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        # ``discord.User`` means the target may not be in the member cache
        # (chunk_guilds_at_startup=False), and a cache miss is NOT proof they
        # left: resolve first, refuse if their rank stays unknown.
        err = await modchecks.hierarchy_error_resolved(ctx, target)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        # Suppress the ModLog leave listener so this bot kick is logged once
        # (the case embed below), not twice.
        modactions.funnel_suppress(self.bot, ctx.guild.id, target.id, "remove")

        try:
            await ctx.guild.kick(
                target,
                reason=f"{ctx.author}: {trim_reason(reason)}",
            )
        except Exception as exc:
            if not isinstance(exc, (discord.NotFound, discord.Forbidden)):
                log.exception("Failed to kick member")
            modactions.funnel_unsuppress(self.bot, ctx.guild.id, target.id, "remove")
            return await self._action_failed(
                ctx, exc, _("That user isn't in this server.")
            )

        num = await modactions.create_case(
            self.bot.db_pool,
            ctx.guild.id,
            target.id,
            ctx.author.id,
            "kick",
            reason,
        )
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
            embed = modactions.case_embed(num, "kick", target, ctx.author, reason)
        await ctx.send(embed=embed)
        await self._post_modlog(ctx.guild, embed)

    @commands.hybrid_command(name="voicekick", aliases=["vkick", "voicek"])
    @commands.guild_only()
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    # Guild-level, not channel-level: these run from a text channel, and a
    # text channel's permissions_for strips every voice permission, so
    # has_permissions(move_members=True) would refuse everyone.
    @commands.has_guild_permissions(move_members=True)
    @commands.bot_has_guild_permissions(move_members=True)
    @discord.app_commands.describe(
        user="The member to disconnect from voice.", reason="Why they're being removed."
    )
    async def _voicekick(self, ctx, user: discord.Member, *, reason: str = None):
        """Disconnect a member from their voice channel."""

        if reason is None:
            reason = modactions.NO_REASON

        err = modchecks.hierarchy_error(ctx, user) or modchecks.voice_source_error(
            ctx, user
        )
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        embedkick = discord.Embed(
            color=random_colour(),
            timestamp=ctx.message.created_at,
            title=_("Kick | {mod} has kicked {target}").format(
                mod=ctx.author.name, target=user.name
            ),
        )
        embedkick.set_thumbnail(url=user.display_avatar.url)
        embedkick.add_field(
            name=_("**🔴 Voice Kick Info**"),
            value=_(
                "Moderator: **{mod}**\nReason: **{reason}**\nTime: **{time}**"
            ).format(
                mod=ctx.author.mention,
                reason=trim_reason(modactions.shown_reason(reason)),
                time=ctx.message.created_at,
            ),
        )
        embedkick.set_footer(text=ctx.guild, icon_url=ctx.guild.icon.url if ctx.guild.icon else None)

        try:
            await user.move_to(
                None,
                reason=f"{ctx.author}: {trim_reason(reason)}",
            )
            await ctx.send(embed=embedkick)
        except Exception as error:
            log.exception("Failed to voice kick member")
            await self._not_moved(ctx, error)

    @commands.hybrid_command(name="move")
    @commands.guild_only()
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_guild_permissions(move_members=True)
    @commands.bot_has_guild_permissions(move_members=True)
    @discord.app_commands.describe(
        user="The member to move.", room="The voice channel to move them to."
    )
    async def _move(self, ctx, user: discord.Member, *, room: VisibleVoiceChannel):
        """Move a member to a different voice channel."""

        # Same guard as voicekick, and for the same reason: this command is a
        # voice kick with extra steps, so a move_members moderator must not be
        # able to drag staff ranked above them (or the owner) around.
        err = modchecks.hierarchy_error(ctx, user) or modchecks.voice_source_error(
            ctx, user
        )
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        # The bot does the move with its own Move Members, so without this a
        # moderator could drop someone (an alt, say) into a private channel
        # they cannot join themselves (VisibleVoiceChannel already refused one
        # they cannot see).
        perms = room.permissions_for(ctx.author)
        if not (perms.view_channel and perms.connect):
            return await ctx.send(
                _("You can't move someone into a channel you can't join."),
                delete_after=modchecks.REFUSAL_SECONDS,
            )

        try:
            await user.move_to(room, reason=None)
            await ctx.send(
                _("{user} has been moved to {channel}").format(
                    user=user.name, channel=room
                )
            )
        except Exception as error:
            log.exception("Failed to move member to channel")
            await self._not_moved(ctx, error)

    @commands.hybrid_command(name="ban", aliases=["b"])
    @commands.guild_only()
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_permissions(ban_members=True)
    @discord.app_commands.describe(target="The member to ban.", reason="Why they're being banned.")
    async def _ban(self, ctx, target: discord.User, *, reason: str = None):
        """Ban a member from the server."""

        if reason is None:
            reason = modactions.NO_REASON

        err = modchecks.reason_error(reason)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        # Resolve before deciding: on a ``discord.User`` an uncached member used
        # to fall through the guard entirely, so a mod could ban staff above them
        # simply because nobody had spoken to that staffer recently.
        err = await modchecks.hierarchy_error_resolved(ctx, target)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        confirm = discord.Embed(
            title=_("Confirm ban"),
            description=_("Are you sure you want to ban {target} (`{id}`)?").format(
                target=target.mention, id=target.id
            ),
            colour=modactions.action_colour("ban"),
        )
        confirm.add_field(name=_("Reason"), value=trim_reason(modactions.shown_reason(reason)), inline=False)
        confirm.set_thumbnail(url=target.display_avatar.url)

        if not await self._confirm(ctx, confirm, needs="ban_members"):
            aborted = discord.Embed(
                title=_("Ban cancelled"),
                description=_("No action taken against {target}.").format(
                    target=target.mention
                ),
                colour=modactions.action_colour("note"),
            )
            await self._edit_confirm(ctx, embed=aborted, view=None)
            return

        # Suppress the ModLog ban listener so this bot ban is logged once
        # (the case embed below), not twice.
        modactions.funnel_suppress(self.bot, ctx.guild.id, target.id, "ban")

        try:
            await ctx.guild.ban(
                target,
                reason=f"{ctx.author}: {trim_reason(reason)}",
            )
        except Exception as exc:
            if not isinstance(exc, (discord.NotFound, discord.Forbidden)):
                log.exception("Failed to ban member")
            modactions.funnel_unsuppress(self.bot, ctx.guild.id, target.id, "ban")
            return await self._action_failed(
                ctx, exc, _("That user doesn't exist anymore.")
            )
        await modactions.cancel_tempban_timers(self.bot.db_pool, ctx.guild.id, target.id)

        num = await modactions.create_case(
            self.bot.db_pool,
            ctx.guild.id,
            target.id,
            ctx.author.id,
            "ban",
            reason,
        )
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
            embed = modactions.case_embed(num, "ban", target, ctx.author, reason)
        try:
            await ctx.confirm_message.edit(embed=embed, view=None)
        except discord.HTTPException:
            await ctx.send(embed=embed)
        await self._post_modlog(ctx.guild, embed)

    @commands.hybrid_command(name="unban", aliases=["ub"])
    @commands.guild_only()
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_permissions(ban_members=True)
    @discord.app_commands.describe(target="The user to unban.", reason="Why they're being unbanned.")
    async def _unban(self, ctx, target: discord.User, *, reason: str = None):
        """Unban a user from the server."""

        if reason is None:
            reason = modactions.NO_REASON

        err = modchecks.reason_error(reason)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        # Suppress the ModLog unban listener so this bot unban is logged once
        # (the case embed below), not twice.
        modactions.funnel_suppress(self.bot, ctx.guild.id, target.id, "unban")

        try:
            await ctx.guild.unban(
                target,
                reason=f"{ctx.author}: {trim_reason(reason)}",
            )
        except Exception as exc:
            if not isinstance(exc, (discord.NotFound, discord.Forbidden)):
                log.exception("Failed to unban member")
            modactions.funnel_unsuppress(self.bot, ctx.guild.id, target.id, "unban")
            return await self._action_failed(
                ctx, exc, _("That user isn't banned here.")
            )
        await modactions.cancel_tempban_timers(self.bot.db_pool, ctx.guild.id, target.id)

        num = await modactions.create_case(
            self.bot.db_pool,
            ctx.guild.id,
            target.id,
            ctx.author.id,
            "unban",
            reason,
        )
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
            embed = modactions.case_embed(num, "unban", target, ctx.author, reason)
        await ctx.send(embed=embed)
        await self._post_modlog(ctx.guild, embed)

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    @discord.app_commands.describe(
        member="The member to ban.",
        duration="How long the ban lasts, e.g. 1d or 2h30m.",
        reason="Why they're being banned.",
    )
    async def tempban(
        self,
        ctx,
        member: discord.User,
        duration: ShortTime,
        *,
        reason: str = None,
    ):
        """Ban a member for a limited time."""

        err = modchecks.reason_error(reason)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        # ``discord.User`` again: resolve the target so an uncached staffer is
        # not silently exempt from the rank comparison.
        err = await modchecks.hierarchy_error_resolved(ctx, member)
        if err:
            return await ctx.send(err)

        # Preflight the scheduler before applying the external Discord action.
        # A missing Reminder cog must never turn a requested temp-ban into a
        # permanent ban.
        reminder = self.bot.get_cog("Reminder")
        if reminder is None:
            return await ctx.send(_("Scheduling is unavailable right now."))

        # A past date or 0d would throw the member out and lift the ban at once. The
        # completion form may be sent minutes after the message the duration counts
        # from, so the end also has to be ahead of now.
        typed = (duration.dt - ctx.message.created_at).total_seconds()
        left = (duration.dt - discord.utils.utcnow()).total_seconds()
        if typed < 60 or left < 30:
            return await ctx.send(_("The duration must be at least one minute."))

        # Logged once, by the case embed below.
        modactions.funnel_suppress(self.bot, ctx.guild.id, member.id, "ban")
        try:
            await ctx.guild.ban(member, reason=reason)
        except discord.HTTPException as exc:
            modactions.funnel_unsuppress(self.bot, ctx.guild.id, member.id, "ban")
            return await ctx.send(
                _("I don't have permission to ban that member.")
                if isinstance(exc, discord.Forbidden)
                else _("Sorry, I couldn't ban that member.")
            )

        # A new tempban replaces any earlier one: drop the old expiry first.
        await modactions.cancel_tempban_timers(self.bot.db_pool, ctx.guild.id, member.id)
        try:
            await reminder.create_timer(
                duration.dt,
                "tempban",
                guild_id=ctx.guild.id,
                user_id=member.id,
            )
        except Exception:
            log.exception(
                "Failed to schedule temp-ban for user %s in guild %s",
                member.id,
                ctx.guild.id,
            )
            # Compensate immediately. The command must fail closed: if durable
            # scheduling fails, restore the member's unbanned state.
            try:
                await ctx.guild.unban(
                    discord.Object(id=member.id),
                    reason="Temp-ban scheduling failed; rolling back",
                )
            except Exception:
                log.critical(
                    "TEMP-BAN ROLLBACK FAILED for user %s in guild %s",
                    member.id,
                    ctx.guild.id,
                    exc_info=True,
                )
                return await ctx.send(
                    _(
                        "The temporary ban could not be scheduled and the rollback "
                        "failed. Please unban that user manually."
                    )
                )
            return await ctx.send(
                _("The temporary ban could not be scheduled, so I rolled it back.")
            )

        try:
            num = await modactions.create_case(
                self.bot.db_pool,
                ctx.guild.id,
                member.id,
                ctx.author.id,
                "tempban",
                reason,
                duration.dt,
            )
        except Exception:
            log.exception("Failed to record temp-ban moderation case")
        else:
            with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
                embed = modactions.case_embed(
                    num,
                    "tempban",
                    member,
                    ctx.author,
                    reason,
                    expires=duration.dt,
                )
            await self._post_modlog(ctx.guild, embed)

        await ctx.send(
            _("Banned {member} until {time}.").format(
                member=member, time=discord.utils.format_dt(duration.dt, "F")
            )
        )

    @tempban.autocomplete("duration")
    async def tempban_duration_autocomplete(self, interaction, current):
        await i18n.apply_interaction_locale(interaction)
        return duration_choices.suggest(
            current, ((1, "h"), (12, "h"), (1, "d"), (3, "d"), (7, "d"), (30, "d"))
        )

    @commands.command(name="massban", aliases=["bulkban", "hackban"])
    @commands.guild_only()
    @commands.cooldown(1.0, 10.0, commands.BucketType.guild)
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True, manage_guild=True)
    async def massban(self, ctx, users: commands.Greedy[discord.Object], *, reason: str = None):
        """Ban many users at once by id, for raid cleanup.

        Usage: massban <id1> <id2> <id3> ... [reason]
        Bans up to 200 ids in one go and does NOT delete their messages.
        Requires the Ban Members permission. Yasuho also needs Manage Server:
        Discord asks for both when many users are banned at once.
        """
        if not users:
            return await ctx.send(
                _(
                    "Give me at least one user id to ban.\n"
                    "Usage: `massban <id1> <id2> ... [reason]`"
                )
            )
        if len(users) > 200:
            return await ctx.send(_("I can ban at most 200 users in one go."))

        if reason is None:
            reason = modactions.NO_REASON

        err = modchecks.reason_error(reason)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        confirm = discord.Embed(
            title=_("Confirm mass ban"),
            description=_(
                "Are you sure you want to ban **{count}** user(s) by id?"
            ).format(count=len(users)),
            colour=modactions.action_colour("ban"),
        )
        confirm.add_field(name=_("Reason"), value=trim_reason(modactions.shown_reason(reason)), inline=False)
        if not await self._confirm(ctx, confirm, needs="ban_members"):
            aborted = discord.Embed(
                title=_("Mass ban cancelled"),
                description=_("No action taken."),
                colour=modactions.action_colour("note"),
            )
            await self._edit_confirm(ctx, embed=aborted, view=None)
            return

        # Discord evaluates a bulk_ban's hierarchy against the BOT's top role, not
        # the invoker's, so a Ban-Members moderator could otherwise wipe staff
        # ranked above them. Gate each target the same way the single-target
        # commands do - but massban's targets are BARE IDS, so the member cache
        # (sparse: chunk_guilds_at_startup=False) is asked about people it has
        # every reason not to know. Resolve the whole lot up front instead: two
        # gateway round-trips at the 200-id cap, versus 200 REST fetches. Ids
        # proven absent from the guild stay eligible (that is what a hackban IS);
        # ids we could NOT resolve are skipped, never banned on a guess.
        resolved, unresolved = await modchecks.resolve_guild_members(
            ctx.guild, [obj.id for obj in users]
        )
        eligible = []
        skipped = 0
        for obj in users:
            if obj.id in unresolved:
                skipped += 1
                continue
            member = resolved.get(obj.id)
            if modchecks.hierarchy_error_with_member(ctx, obj, member) is not None:
                skipped += 1
                continue
            eligible.append(obj)

        banned = []
        failed = []
        if eligible:
            # Log each ban once (the summary below), not twice via the ModLog listener.
            for obj in eligible:
                modactions.funnel_suppress(self.bot, ctx.guild.id, obj.id, "ban")

            try:
                result = await ctx.guild.bulk_ban(
                    eligible,
                    reason=f"{ctx.author}: {trim_reason(reason)}",
                    delete_message_seconds=0,
                )
            except Exception:
                log.exception("Failed to bulk ban")
                for obj in eligible:
                    modactions.funnel_unsuppress(
                        self.bot, ctx.guild.id, obj.id, "ban"
                    )
                return await ctx.send(
                    _("**:x: Sorry, I could not ban those users (missing permissions?).**"),
                    delete_after=modchecks.REFUSAL_SECONDS,
                )

            banned = result.banned
            failed = result.failed
            for obj in failed:
                modactions.funnel_unsuppress(self.bot, ctx.guild.id, obj.id, "ban")
            # Discord lists users who were ALREADY banned (a running tempban)
            # under failed_users, yet the moderator asked for a permanent ban:
            # cancel for every eligible id, harmless for one never banned.
            for obj in eligible:
                await modactions.cancel_tempban_timers(
                    self.bot.db_pool, ctx.guild.id, obj.id
                )
            for obj in banned:
                try:
                    await modactions.create_case(
                        self.bot.db_pool,
                        ctx.guild.id,
                        obj.id,
                        ctx.author.id,
                        "ban",
                        reason,
                    )
                except Exception:
                    log.exception("Failed to record mass-ban case for %s", obj.id)

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
            embed = discord.Embed(
                title=_("Mass ban complete"),
                colour=modactions.action_colour("ban"),
                timestamp=discord.utils.utcnow(),
            )
            embed.add_field(name=_("Members banned"), value=str(len(banned)))
            embed.add_field(name=_("Failed"), value=str(len(failed)))
            embed.add_field(name=_("Skipped"), value=str(skipped))
            embed.add_field(
                name=_("Reason"),
                value=trim_reason(modactions.shown_reason(reason)),
                inline=False,
            )
            embed.set_footer(
                text=_("By {author}").format(author=ctx.author),
                icon_url=ctx.author.display_avatar.url,
            )
        try:
            await ctx.confirm_message.edit(embed=embed, view=None)
        except discord.HTTPException:
            await ctx.send(embed=embed)
        await self._post_modlog(ctx.guild, embed)

    @commands.hybrid_command(
        name="purge", aliases=["pg", "massclean", "massdelete", "prune"]
    )
    @commands.guild_only()
    @commands.cooldown(1.0, 3.0, commands.BucketType.user)
    @commands.has_permissions(manage_messages=True)
    @discord.app_commands.describe(count="How many messages to delete (1 to 999).")
    async def _purge(self, ctx, count: int):
        """Delete a number of recent messages in this channel."""

        if ctx.interaction:
            await ctx.interaction.response.defer()

        if count > 999 or count < 1:
            return await ctx.send(
                _("Give me a number from 1 to 999."),
                delete_after=modchecks.REFUSAL_SECONDS,
            )

        else:
            try:
                await ctx.channel.purge(limit=count + 1)
            except Exception as error:
                log.exception("Failed to purge messages")
                return await self._action_failed(
                    ctx, error, _("Something went wrong, please try again.")
                )

        return await ctx.send(
            _("{emoji} **Deleted successfully!**").format(emoji=E_VERIF),
            delete_after=3,
        )

    @commands.hybrid_command(description="Delete a number of a member's recent messages.")
    @commands.guild_only()
    @commands.cooldown(1.0, 3.0, commands.BucketType.user)
    @commands.has_permissions(manage_messages=True)
    @discord.app_commands.describe(
        num="How many of the member's messages to delete (max 500).",
        target="The member whose messages to delete.",
    )
    async def clean(self, ctx, num: int, target: discord.Member):
        """Delete a number of a member's recent messages."""

        if num > 500 or num < 1:
            return await ctx.send(_("Invalid amount. Maximum is 500."))

        found = 0

        def is_wanted(message):
            nonlocal found
            wanted = message.author.id == target.id and found < num
            found += wanted
            return wanted

        if ctx.interaction:
            await ctx.interaction.response.defer()

        # ``limit`` is how many messages are SEARCHED. Past 14 days Discord only
        # deletes one by one, which would take minutes. ``after`` alone would make
        # discord.py read from the oldest.
        deleted = await ctx.channel.purge(
            limit=CLEAN_SEARCH,
            check=is_wanted,
            before=ctx.message,
            after=discord.utils.utcnow() - datetime.timedelta(days=14),
            oldest_first=False,
        )
        await ctx.send(
            _("{emoji} Deleted **{deleted}/{num}** possible messages for you.").format(
                emoji=E_VERIF, deleted=len(deleted), num=num
            ),
            delete_after=3,
        )

    @staticmethod
    async def _sync_mute_overwrites(guild, role):
        """Apply the mute deny shape to every channel of ``guild``. Returns counts.

        ONE pass over ``guild.channels``, dispatching on channel type, instead of
        three passes over text/voice/categories: those three lists do not add up
        to the guild's channels. Forums are in none of them, and a forum post is
        a thread, so the busiest place a muted member could still talk was the
        one place the loops never visited.

        Shared by the creation path and the admin re-apply, which is the whole
        point: the fix that only the creation path knows about is a fix no
        existing guild ever receives.

        The writing itself is :func:`.mute_perms.apply`: a channel already
        carrying every deny is skipped, so re-running this on a correct guild
        costs zero REST calls, and an unrelated deny a server put there by hand
        survives.

        Per-channel failures are counted rather than raised: one channel the bot
        cannot edit (a staff category above its role) must not abort the other
        four hundred. A channel left without one of the denies that matter counts
        as failed, not applied, even when the rest was written.
        """
        applied = 0
        failed = 0
        for channel in guild.channels:
            written, complete = await mute_perms.apply(channel, role, guild.me)
            if not complete:
                failed += 1
            elif written:
                applied += 1
        return applied, failed

    @commands.hybrid_command(name="mutesync")
    @commands.guild_only()
    @commands.cooldown(1.0, 300.0, commands.BucketType.guild)
    @commands.has_guild_permissions(manage_guild=True, manage_roles=True)
    @commands.bot_has_permissions(manage_roles=True)
    async def mutesync(self, ctx):
        """Re-apply the mute role's channel permissions everywhere."""

        # WHY THIS COMMAND EXISTS. The deny shape is only ever written when the
        # Muted role is CREATED, and every guild that already has one created it
        # long ago - so a correction to that shape (the thread permissions, the
        # voice channel's text chat) would otherwise reach nobody who is already
        # running the bot. This is the door that lets an admin take the fix.
        # It is also the repair tool for a role whose overwrites were edited by
        # hand, and it is idempotent and free when nothing needs changing.
        role_id = await self._get_mute_role_id(ctx.guild.id)
        role = (
            ctx.guild.get_role(role_id) if role_id is not None else None
        )
        if role is None:
            return await ctx.send(
                _(
                    "This server has no mute role yet - I create one the first "
                    "time you use `mute`."
                ),
                delete_after=modchecks.REFUSAL_SECONDS,
            )
        if role_audit.refuse_mute_role(role, guild_id=ctx.guild.id):
            return await ctx.send(
                _unfit_mute_role(), delete_after=modchecks.REFUSAL_SECONDS
            )

        if ctx.interaction is not None:
            await ctx.interaction.response.defer()
        applied, failed = await self._sync_mute_overwrites(ctx.guild, role)

        message = ngettext(
            "Mute role re-applied in {count} channel.",
            "Mute role re-applied in {count} channels.",
            applied,
        ).format(count=applied)
        if failed:
            message += " " + _refused_channels_line(failed)
        await ctx.send(message)

    async def _ensure_mute_role(self, guild):
        """Create the guild's "Muted" role, persist it, and return it.

        Provisions the role with deny overwrites across every channel that can
        carry speech - text, forum, voice, stage and category - persists the role
        id via the muterole upsert, and primes the in-memory ``bot.muteroles``
        cache so subsequent mutes resolve it without recreating it.

        The deny shape itself lives in :mod:`cogs.moderation.mute_perms`, and the
        walk is :meth:`_sync_mute_overwrites`, shared with ``mutesync`` so this
        path and the re-apply can never answer the question differently. Channels
        that refused it are counted in ``_mute_refusals`` under the role id.
        """
        mrole = await guild.create_role(
            name="Muted", permissions=mute_perms.role_permissions()
        )
        # Under eager_cache_lock: bot.muteroles is mutated IN PLACE here while
        # core.load_eager_caches REBINDS it (the dashboard resync re-runs that at
        # runtime), so an unsynchronised write landing inside a reload would go
        # to the dict the rebind discards.
        async with self.bot.eager_cache_lock:
            await db.upsert_guild_value(
                self.bot.db_pool, "muterole", "role_id", guild.id, mrole.id
            )
            self.bot.muteroles[guild.id] = mrole.id

        _applied, failed = await self._sync_mute_overwrites(guild, mrole)
        if failed:
            self._mute_refusals[mrole.id] = failed
        return mrole

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @discord.app_commands.describe(
        user="The member to mute.",
        duration="How long, up to 28 days. Leave it empty for a mute without an end.",
        reason="Why they're being muted.",
    )
    async def mute(
        self,
        ctx,
        user: discord.Member,
        duration: typing.Optional[MuteTime] = None,
        *,
        reason: str = None,
    ):
        """Mute a member, for a while or until you unmute them."""

        err = modchecks.reason_error(reason)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        err = modchecks.hierarchy_error(ctx, user)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        seconds = duration.seconds if duration else None
        if ctx.interaction is None:
            # On text the duration and the reason follow each other: "1d 12h spam",
            # "2 jours spam". The slash command has an option for each.
            typed = f"{duration.typed if duration else ''} {reason or ''}"
            found = duration_choices.leading_duration(typed)
            # "2 years of harassment" is a reason.
            if found and (
                duration or not found[1] or found[0] <= MAX_MUTE.total_seconds()
            ):
                seconds, reason = found
        reason = reason or modactions.NO_REASON

        role_id = await self._get_mute_role_id(ctx.guild.id)
        mutedrole = (
            discord.utils.get(ctx.guild.roles, id=role_id)
            if role_id is not None
            else None
        )
        if seconds is not None and mutedrole not in user.roles:
            return await self._timed_mute(ctx, user, seconds, reason)
        # Only here: a mute with a duration needs no role.
        if not ctx.guild.me.guild_permissions.manage_roles:
            raise commands.BotMissingPermissions(["manage_roles"])
        refused = 0

        try:
            if mutedrole is None:
                # Never configured, or the configured role was deleted: a stale
                # id would otherwise fail every mute until someone edited the
                # DB. _ensure_mute_role upserts the new id over the old one.
                # Setting it up walks every channel: show that something happens.
                async with ctx.typing():
                    mutedrole = await self._ensure_mute_role(ctx.guild)
                await ctx.send(
                    _("I created the role `{role}` for this server.").format(
                        role=mutedrole.name
                    )
                )
                refused = self._mute_refusals.pop(mutedrole.id, 0)

            if role_audit.refuse_mute_role(mutedrole, guild_id=ctx.guild.id):
                return await ctx.send(
                    _unfit_mute_role(), delete_after=modchecks.REFUSAL_SECONDS
                )

            # add_roles is an idempotent PUT that succeeds on a member who
            # already has the role, so this has to be asked up front or a
            # re-mute files a second case.
            if mutedrole in user.roles:
                embed = discord.Embed(
                    title=_("Already Muted"),
                    colour=random_colour(),
                    description=_(":red_circle: {user} is already muted!").format(
                        user=user
                    ),
                    timestamp=discord.utils.utcnow(),
                )
                if seconds is not None:
                    embed.description += "\n" + _(
                        "That mute has no end. To give it one, use `unmute` first."
                    )
                return await ctx.send(embed=embed)

            if mutedrole >= ctx.guild.me.top_role:
                return await ctx.send(
                    _(
                        "I can't give the role `{role}`: it is above mine. Move my "
                        "role above it in Server Settings > Roles, then try again."
                    ).format(role=mutedrole.name.replace("`", "'")),
                    delete_after=modchecks.REFUSAL_SECONDS,
                )

            await user.add_roles(
                mutedrole, reason=trim_reason(f"Muted by {ctx.author}: {reason}")
            )

            query = (
                "INSERT INTO mutedmembers (mguild_id, member_id) VALUES ($1, $2) "
                "ON CONFLICT DO NOTHING"
            )
            await self.bot.db_pool.execute(query, ctx.guild.id, user.id)

            num = await modactions.create_case(
                self.bot.db_pool,
                ctx.guild.id,
                user.id,
                ctx.author.id,
                "mute",
                reason,
            )
            with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
                embed = modactions.case_embed(num, "mute", user, ctx.author, reason)
                if A_NUMBER_FIRST.match(reason):
                    embed.add_field(
                        name=_("This mute has no end"),
                        value=_(
                            "If you meant a duration, use `unmute`, then type it "
                            "right after the member, like `10m`."
                        ),
                        inline=False,
                    )
            await ctx.send(embed=embed)
            await self._post_modlog(ctx.guild, embed)

        except Exception:
            log.exception("Failed to mute member")
            embed = discord.Embed(
                title=_("Mute failed"),
                colour=random_colour(),
                description=_(
                    ":red_circle: Could not mute {user}, please try again."
                ).format(user=user),
                timestamp=discord.utils.utcnow(),
            )
            await ctx.send(embed=embed)
            return

        # The member has the role and the case is filed, but in these channels
        # the role does not silence anybody yet.
        if refused:
            await ctx.send(_refused_channels_line(refused))

    @mute.autocomplete("duration")
    async def mute_duration_autocomplete(self, interaction, current):
        await i18n.apply_interaction_locale(interaction)
        return duration_choices.suggest(
            current,
            ((10, "m"), (1, "h"), (1, "d"), (7, "d"), (28, "d")),
            low=duration_choices.MINUTE,
            high=MAX_MUTE.total_seconds(),
        )

    async def _timed_mute(self, ctx, user, seconds, reason):
        """Mute ``user`` for that long with Discord's own timeout.

        Discord ends it by itself, even with the bot off, and keeps it on a member who
        leaves and comes back: no role, no row, no timer.
        """
        err = None
        if not duration_choices.MINUTE <= seconds <= MAX_MUTE.total_seconds():
            err = _(
                "A mute with an end lasts from 1 minute to 28 days. Leave the duration "
                "out to mute until you use `unmute`."
            )
        elif user.guild_permissions.administrator:
            err = _("Discord does not let anyone mute an admin for a while.")
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)
        if not ctx.guild.me.guild_permissions.moderate_members:
            raise commands.BotMissingPermissions(["moderate_members"])

        until = min(
            discord.utils.utcnow() + datetime.timedelta(seconds=seconds),
            # By Discord's clock, which refuses one second more.
            ctx.message.created_at + MAX_MUTE,
        )
        before = user.timed_out_until if user.is_timed_out() else None
        try:
            await user.timeout(
                until, reason=trim_reason(f"Muted by {ctx.author}: {reason}")
            )
        except discord.HTTPException as error:
            log.exception("Failed to time out member")
            return await self._action_failed(
                ctx, error, _("This member is not in this server any more.")
            )

        try:
            num = await modactions.create_case(
                self.bot.db_pool,
                ctx.guild.id,
                user.id,
                ctx.author.id,
                "mute",
                reason,
                expires=until,
            )
        except Exception:
            # The member is muted all the same: do not say that it failed.
            log.exception("Failed to file a timed mute")
            return await ctx.send(
                _("{user} is muted until {time}, but I could not file the case.").format(
                    user=user.mention, time=discord.utils.format_dt(until, "f")
                )
            )
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
            embed = modactions.case_embed(
                num, "mute", user, ctx.author, reason, expires=until
            )
            if before:
                embed.add_field(
                    name=_("Replaces the mute until"),
                    value=discord.utils.format_dt(before, "f"),
                )
        await ctx.send(embed=embed)
        await self._post_modlog(ctx.guild, embed)

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @discord.app_commands.describe(user="The member to unmute.")
    async def unmute(self, ctx, user: discord.Member):
        """Unmute a member."""

        # check_bot=False: removing the Muted role only needs the bot above
        # that role, not above the member, so a muted member promoted past the
        # bot can still be unmuted.
        err = modchecks.hierarchy_error(ctx, user, check_bot=False)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        role_id = await self._get_mute_role_id(ctx.guild.id)
        mutedrole = (
            discord.utils.get(ctx.guild.roles, id=role_id)
            if role_id is not None
            else None
        )
        # A mute can be the role, a timeout, or both.
        has_role = mutedrole is not None and mutedrole in user.roles
        timed = user.is_timed_out()
        refused = None

        try:
            if has_role:
                try:
                    await user.remove_roles(mutedrole, reason=f"Unmuted by {ctx.author}")
                except discord.HTTPException as error:
                    log.exception("Failed to remove the mute role")
                    has_role, refused = False, error
            if refused is None:
                # Even without the role: this row gives it back on a rejoin.
                await self.bot.db_pool.execute(
                    "DELETE FROM mutedmembers WHERE mguild_id = $1 AND member_id = $2;",
                    ctx.guild.id,
                    user.id,
                )
            if timed:
                try:
                    await user.timeout(None, reason=f"Unmuted by {ctx.author}")
                except discord.HTTPException as error:
                    log.exception("Failed to end a timeout")
                    timed, refused = False, error

            if not has_role and not timed:
                if refused is None:
                    return await ctx.send(
                        _("This member is not muted."),
                        delete_after=modchecks.REFUSAL_SECONDS,
                    )
                return await self._action_failed(
                    ctx, refused, _("This member is not in this server any more.")
                )

            num = await modactions.create_case(
                self.bot.db_pool,
                ctx.guild.id,
                user.id,
                ctx.author.id,
                "unmute",
                None,
            )
            with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
                embed = modactions.case_embed(num, "unmute", user, ctx.author, None)
            await ctx.send(embed=embed)
            await self._post_modlog(ctx.guild, embed)
            if refused is not None:
                await ctx.send(
                    _(
                        "I removed the mute role, but Discord did not let me end the "
                        "timeout: this member still can't talk."
                    )
                    if has_role
                    else _(
                        "I ended the timeout, but Discord did not let me remove the "
                        "mute role: this member still can't talk."
                    )
                )

        except Exception:
            log.exception("Failed to unmute member")
            embed = discord.Embed(
                title=_("Unmute failed"),
                colour=random_colour(),
                description=_(
                    ":red_circle: Could not unmute {user}, please try again."
                ).format(user=user),
                timestamp=discord.utils.utcnow(),
            )
            await ctx.send(embed=embed)

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @discord.app_commands.describe(
        member="The member to give the role to (or -all for everyone).",
        role="The role to give.",
    )
    async def addrole(self, ctx, member, role: discord.Role):
        """Give a role to a member."""

        err = modchecks.role_hierarchy_error(ctx, role)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        if member == "-all":
            confirm = discord.Embed(
                title=_("Confirm mass role add"),
                description=_(
                    "Add the **{role}** role to **all** members of this "
                    "server? This can take a while."
                ).format(role=role.name),
                colour=modactions.action_colour("note"),
            )
            if not await self._confirm(ctx, confirm, needs="manage_roles"):
                await self._edit_confirm(
                    ctx, content=_("Cancelled."), embed=None, view=None
                )
                return

            # Chunk first so we see every member (guilds are not chunked at
            # startup), and never let one failure abort the whole sweep.
            if not await load_all(ctx.guild):
                await self._edit_confirm(
                    ctx,
                    content=_(
                        "I couldn't load every member of this server, so nothing "
                        "was changed. Give the name of a member instead of `-all`."
                    ),
                    embed=None,
                    view=None,
                )
                return
            done, failed = 0, 0
            async with ctx.typing():
                for m in ctx.guild.members:
                    if role in m.roles:
                        continue
                    try:
                        await m.add_roles(
                            role, reason=f"addrole -all by {ctx.author}"
                        )
                        done += 1
                    except discord.HTTPException:
                        failed += 1

            return await ctx.send(
                _("Added **{role}** to {done} member(s) ({failed} failed).").format(
                    role=role.name, done=done, failed=failed
                )
            )

        # ACKNOWLEDGE FIRST. ``member`` is free text, so the SLASH path runs
        # MemberConverter in the body, and on a cache miss that converter does
        # not read the cache and give up - it asks the GATEWAY for the member
        # (ConnectionState.query_members) and waits on the chunk reply under
        # `asyncio.wait_for(..., timeout=30.0)`. A miss is the normal case here:
        # core.py sets chunk_guilds_at_startup=False, so only people who have
        # spoken are cached. Waiting up to thirty seconds inside a three-second
        # window is not a tail risk, it is arithmetic - the token dies while the
        # converter is still waiting, and the role change that follows lands
        # with nobody left to tell. Public, like the answer below; a no-op on
        # the prefix path, where the same converter simply blocks the command.
        await ctx.defer()
        converter = MemberConverter()
        m = await converter.convert(ctx, member)
        await m.add_roles(role)
        return await ctx.send(
            _("{emoji} **`{role}`** role has been added to **{member}**").format(
                emoji=E_VERIF, role=role.name, member=m.name
            )
        )

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @discord.app_commands.describe(
        member="The member to remove the role from (or -all for everyone).",
        role="The role to remove.",
    )
    async def removerole(self, ctx, member, role: discord.Role):
        """Remove a role from a member."""

        err = modchecks.role_hierarchy_error(ctx, role)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        if member == "-all":
            confirm = discord.Embed(
                title=_("Confirm mass role remove"),
                description=_(
                    "Remove the **{role}** role from **all** members of "
                    "this server? This can take a while."
                ).format(role=role.name),
                colour=modactions.action_colour("note"),
            )
            if not await self._confirm(ctx, confirm, needs="manage_roles"):
                await self._edit_confirm(
                    ctx, content=_("Cancelled."), embed=None, view=None
                )
                return

            # Chunk first so we see every member (guilds are not chunked at
            # startup), and never let one failure abort the whole sweep.
            if not await load_all(ctx.guild):
                await self._edit_confirm(
                    ctx,
                    content=_(
                        "I couldn't load every member of this server, so nothing "
                        "was changed. Give the name of a member instead of `-all`."
                    ),
                    embed=None,
                    view=None,
                )
                return
            done, failed = 0, 0
            async with ctx.typing():
                for m in ctx.guild.members:
                    if role not in m.roles:
                        continue
                    try:
                        await m.remove_roles(
                            role, reason=f"removerole -all by {ctx.author}"
                        )
                        done += 1
                    except discord.HTTPException:
                        failed += 1

            return await ctx.send(
                _("Removed **{role}** from {done} member(s) ({failed} failed).").format(
                    role=role.name, done=done, failed=failed
                )
            )

        # ACKNOWLEDGE FIRST - the same gateway-query converter as addrole (see
        # the note there): an uncached name makes MemberConverter wait on a
        # member chunk for up to thirty seconds, inside a three-second window.
        await ctx.defer()
        converter = MemberConverter()
        m = await converter.convert(ctx, member)
        await m.remove_roles(role)
        return await ctx.send(
            _("{emoji} **`{role}`** role has been removed to **{member}**").format(
                emoji=E_VERIF, role=role.name, member=m.name
            )
        )

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @discord.app_commands.describe(
        role="The role to move.", pos="The position to move it to in the role hierarchy."
    )
    async def moverole(self, ctx, role: discord.Role, pos: int):
        """Move a role to the given position in the hierarchy."""

        err = modchecks.role_hierarchy_error(ctx, role)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)
        # The current position alone is not enough: moving a role the invoker
        # outranks up past their own top role would promote them through it.
        # Only the guild owner skips this, as in role_hierarchy_error.
        if (
            ctx.author.id != ctx.guild.owner_id
            and pos >= ctx.author.top_role.position
        ):
            return await ctx.send(
                _("You can't move a role to or above your highest role."),
                delete_after=modchecks.REFUSAL_SECONDS,
            )
        if pos >= ctx.guild.me.top_role.position:
            return await ctx.send(
                _("You can't move a role to or above my highest role."),
                delete_after=modchecks.REFUSAL_SECONDS,
            )

        try:
            await role.edit(position=pos)
            await ctx.send(_("{role} moved.").format(role=role))
        except discord.Forbidden:
            await ctx.send(_("You do not have permission to do that"))
        except discord.HTTPException:
            await ctx.send(_("Failed to move role"))
        except (TypeError, ValueError):
            await ctx.send(_("Invalid argument"))

    @commands.hybrid_command(name="case")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @discord.app_commands.describe(number="The case number to look up.")
    async def case(self, ctx, number: int):
        """Show a single moderation case by its number."""

        row = await self.bot.db_pool.fetchrow(
            "SELECT * FROM cases WHERE guild_id = $1 AND case_number = $2;",
            ctx.guild.id,
            number,
        )
        if row is None:
            return await ctx.send(
                _("No case #{number} found in this server.").format(number=number)
            )

        await ctx.send(embed=self._case_record_embed(ctx.guild, row))

    @commands.hybrid_command(name="cases", aliases=["history"])
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @discord.app_commands.describe(member="Only show cases for this member (optional).")
    async def cases(self, ctx, member: discord.Member | discord.User = None):
        """Paginated moderation case history (optionally filtered to a member)."""

        if member is None:
            rows = await self.bot.db_pool.fetch(
                "SELECT case_number, user_id, action, reason, created_at FROM cases "
                "WHERE guild_id = $1 ORDER BY case_number DESC LIMIT $2;",
                ctx.guild.id,
                CASE_HISTORY_CAP,
            )
            title = _("Case history - {guild}").format(guild=ctx.guild.name)
        else:
            rows = await self.bot.db_pool.fetch(
                "SELECT case_number, user_id, action, reason, created_at FROM cases "
                "WHERE guild_id = $1 AND user_id = $2 "
                "ORDER BY case_number DESC LIMIT $3;",
                ctx.guild.id,
                member.id,
                CASE_HISTORY_CAP,
            )
            title = _("Case history - {member}").format(member=member)

        if not rows:
            return await ctx.send(_("No cases on record."))

        lines = []
        for row in rows:
            verb = modactions.action_verb(row["action"])
            reason = modactions.shown_reason(row["reason"])
            if len(reason) > 60:
                reason = f"{reason[:57]}..."
            when = discord.utils.format_dt(row["created_at"], "d")
            lines.append(
                f"`#{row['case_number']}` **{verb}** <@{row['user_id']}> "
                f"- {reason} ({when})"
            )

        embeds = paginate_lines(
            lines, title=title, colour=modactions.action_colour("note")
        )
        await Paginator(embeds, author_id=ctx.author.id).start(ctx)

    async def _case_locked(self, ctx, row):
        """Why ``ctx.author`` may not rewrite the reason of this case, or None.

        Not one's own sanction, nor that of somebody ranked as high or higher, unless
        they filed the case themselves (the person may have been promoted since).
        """
        if ctx.author.id == ctx.guild.owner_id:
            return None
        if row["user_id"] == ctx.author.id:
            return _("You can't change the reason of your own case.")
        if row["moderator_id"] == ctx.author.id:
            return None
        return await modchecks.hierarchy_error_resolved(
            ctx, discord.Object(row["user_id"]), check_bot=False
        )

    @commands.hybrid_command(name="reason")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_messages=True)
    @discord.app_commands.describe(
        case_number="The case to update.", new_reason="The new reason to record."
    )
    async def reason(self, ctx, case_number: int, *, new_reason: str = None):
        """Update the reason recorded on an existing case."""

        # Text path with no reason: nothing to update, show usage.
        if new_reason is None and ctx.interaction is None:
            return await ctx.send_help(ctx.command)

        err = new_reason is not None and modchecks.reason_error(new_reason)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        row = await self.bot.db_pool.fetchrow(
            "SELECT * FROM cases WHERE guild_id = $1 AND case_number = $2;",
            ctx.guild.id,
            case_number,
        )
        if row is None:
            return await ctx.send(
                _("No case #{number} found in this server.").format(
                    number=case_number
                )
            )
        err = await self._case_locked(ctx, row)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        # Interactive path: no reason supplied via the slash command. A modal
        # prefilled with the current reason, persisted on submit.
        if new_reason is None:
            await ctx.interaction.response.send_modal(
                ReasonEditModal(self, ctx.guild, row)
            )
            return

        row = await self.bot.db_pool.fetchrow(
            "UPDATE cases SET reason = $3 "
            "WHERE guild_id = $1 AND case_number = $2 AND id = $4 RETURNING *;",
            ctx.guild.id,
            case_number,
            new_reason,
            row["id"],
        )
        if row is None:
            return await ctx.send(
                _("No case #{number} found in this server.").format(
                    number=case_number
                )
            )

        embed = await self._updated_case_embed(ctx.guild, row, ctx.author)
        await ctx.send(embed=embed)
        await self._post_modlog(ctx.guild, embed)


async def setup(bot):
    await bot.add_cog(Moderation(bot))
    await bot.add_cog(Warns(bot))
