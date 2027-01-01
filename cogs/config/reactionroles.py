import logging

import discord
from discord.ext import commands

from .message_ref import parse_message_ref
from .rolemenus import valid_emoji
from .starboard import emoji_key
from tools import channel_access, modchecks
from tools.formats import random_colour
from tools.i18n import N_, _
from tools.interactions import notify_failure
from tools.paginator import Paginator, paginate_lines
from tools.views import AuthorView, LocaleModal

log = logging.getLogger(__name__)

# The audit-log reason the removal path writes. Named once because the cached
# and the uncached branch must produce the SAME audit entry - a moderator
# reading the log must not be able to tell which one ran.
REMOVE_REASON = "Reaction role removed"

UNKNOWN_EMOJI = 10014  # Discord's error code


# ----------------------------------------------------------------------
# Guided add: a modal (message ref + emoji + role picker) and, for the
# prefix path where no interaction exists yet, a one-button opener view.
# ----------------------------------------------------------------------
class ReactionRoleRefused(Exception):
    """The mapping could never work; the text says why, nothing was stored."""


class AddReactionRoleModal(LocaleModal):
    """Collect a message ref, an emoji and a role, then persist the mapping.

    Mirrors the buttonroles AddButtonModal / AttachModal patterns: two plain
    TextInputs plus a Label-wrapped RoleSelect (a Components V2 select inside a
    modal). Resolution and persistence run through the cog's shared add logic.
    """

    needs = "manage_roles"

    def __init__(self, cog, guild, default_channel_id):
        super().__init__(title=_("Add reaction role"))
        self.cog = cog
        self.guild = guild
        self.default_channel_id = default_channel_id

        self.ref_field = discord.ui.TextInput(
            label=_("Message ID or link"),
            required=True,
            max_length=200,
            placeholder="123456789012345678 or https://discord.com/channels/...",
        )
        self.emoji_field = discord.ui.TextInput(
            label=_("Emoji"),
            required=True,
            max_length=64,
            placeholder=_("Paste the emoji to react with"),
        )
        self.role_select = discord.ui.RoleSelect(
            placeholder=_("Pick the role to grant..."),
            min_values=1,
            max_values=1,
        )
        self.add_item(self.ref_field)
        self.add_item(self.emoji_field)
        self.add_item(discord.ui.Label(text=_("Role"), component=self.role_select))

    async def on_submit(self, interaction):
        role = self.role_select.values[0] if self.role_select.values else None
        if role is None:
            await interaction.response.send_message(
                _("Pick a role to grant."), ephemeral=True
            )
            return

        # manage_roles alone does NOT prove the configurer outranks the role they
        # are about to make self-assignable: without this, any manage_roles mod
        # could publish an emoji that hands out a role above their own (up to the
        # bot's ceiling). The same check also refuses a role Yasuho could never
        # grant (@everyone, integration-managed), whose mapping would 403 on
        # every reaction. Member-shaped, since a modal only holds an Interaction.
        err = modchecks.self_assignable_role_error(
            interaction.user, self.guild, role
        )
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return

        emoji = (self.emoji_field.value or "").strip()
        if not emoji:
            await interaction.response.send_message(
                _("Give me an emoji to react with."), ephemeral=True
            )
            return

        parsed = parse_message_ref(self.ref_field.value, self.default_channel_id)
        if parsed is None:
            await interaction.response.send_message(
                _("That doesn't look like a message ID or a Discord message link."),
                ephemeral=True,
            )
            return
        guild_id, channel_id, message_id = parsed
        if guild_id is not None and guild_id != self.guild.id:
            await interaction.response.send_message(
                _("That message link points to a different server."),
                ephemeral=True,
            )
            return

        channel = self.guild.get_channel_or_thread(channel_id)
        # A channel they cannot see is answered like one that does not exist.
        if channel is None or not channel_access.can_view(channel, interaction.user):
            await interaction.response.send_message(
                _("I can't find that channel in this server."), ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            embed = await self.cog._persist_reaction_role(
                self.guild, channel, message_id, emoji, role
            )
        except ReactionRoleRefused as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except Exception:
            log.exception("Reaction-role add modal failed")
            await notify_failure(interaction)
            return
        if embed is None:
            await interaction.followup.send(
                _("That message already has a reaction role in another server."),
                ephemeral=True,
            )
            return
        await interaction.followup.send(embed=embed, ephemeral=True)


class AddReactionRoleView(AuthorView):
    """One-button opener for the guided add modal (used on the prefix path)."""

    needs = "manage_roles"

    def __init__(self, cog, guild, default_channel_id, author_id, timeout=180):
        super().__init__(
            author_id, timeout=timeout, deny_message="This menu isn't for you."
        )
        self.cog = cog
        self.guild = guild
        self.default_channel_id = default_channel_id

    @discord.ui.button(label=N_("Open builder"), style=discord.ButtonStyle.primary)
    async def open_button(self, interaction, button):
        try:
            await interaction.response.send_modal(
                AddReactionRoleModal(self.cog, self.guild, self.default_channel_id)
            )
        except Exception:
            log.exception("Reaction-role builder open failed")
            await notify_failure(interaction)


async def stored_emojis(pool, guild_id, message_id, emoji):
    """How the table spells ``emoji`` on this message: the name of a custom one
    may have changed since, its id has not. As typed when it is not there."""
    rows = await pool.fetch(
        "SELECT emoji FROM reaction_roles WHERE message_id = $1 AND guild_id = $2;",
        message_id,
        guild_id,
    )
    found = [r["emoji"] for r in rows if emoji_key(r["emoji"]) == emoji_key(emoji)]
    return found or [emoji.replace("\uFE0F", "")]


class ReactionRoles(commands.Cog):
    """Assign roles to members when they react to a message."""

    def __init__(self, bot):
        self.bot = bot
        self.cache = {}

    async def cog_load(self):
        query = "SELECT message_id, emoji, role_id FROM reaction_roles;"
        rows = await self.bot.db_pool.fetch(query)
        self.cache = {
            (row["message_id"], emoji_key(row["emoji"])): row["role_id"]
            for row in rows
        }

    @commands.hybrid_group(aliases=["rr"])
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    async def reactionrole(self, ctx):
        """Manage reaction roles: add, remove, list."""

        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    async def _persist_reaction_role(self, guild, channel, mid, emoji, role):
        """React + upsert the mapping and refresh the cache.

        Raises :class:`ReactionRoleRefused` when the message is not in that channel
        or the emoji does not exist: such a row could never give anybody the role.
        When only the bot's own reaction fails, the mapping is kept and the embed
        says so (a custom emoji of another server still works once a member has
        reacted with it).

        Shared by the classic text command and the guided modal so both paths
        behave identically. Returns the confirmation embed to send, or None when
        the mapping belongs to ANOTHER guild (see below).

        The table's primary key is (message_id, emoji) with guild_id as a plain
        column, so an unqualified DO UPDATE repoints whatever row that key finds
        - INCLUDING one owned by a different server. Message ids are guessable
        (they are printed by ``reactionrole list``, quoted in links, and simply
        ordered snowflakes), so a mod with manage_roles on their OWN guild could
        aim at a known id and silently re-point a live mapping in someone else's.
        The ``WHERE reaction_roles.guild_id = EXCLUDED.guild_id`` guard turns
        that into a no-op, and ``RETURNING`` is what tells us it happened: the
        in-memory cache MUST NOT be written on a refused upsert either, since its
        key carries no guild and ``on_raw_reaction_add`` reads the cache, not the
        table - a blind write would break the victim guild until the next restart
        even though its row survived.
        """

        try:
            msg = await channel.fetch_message(mid)
        except (discord.NotFound, discord.Forbidden, AttributeError):
            # AttributeError: a category or a forum holds no message itself.
            raise ReactionRoleRefused(
                _(
                    "I can't find that message in {channel}, or I can't read it. "
                    "Check the ID and the channel."
                ).format(channel=channel.mention)
            ) from None
        reacted = True
        try:
            await msg.add_reaction(emoji)
        except Exception as exc:
            # Discord knows every emoji but the custom ones of servers Yasuho is not in,
            # which a member can still react with.
            unknown = getattr(exc, "code", None) == UNKNOWN_EMOJI
            if not valid_emoji(emoji) or (unknown and not emoji.startswith("<")):
                raise ReactionRoleRefused(
                    _("Pick a different emoji: I don't know that one.")
                ) from None
            log.info("Could not pre-add a reaction role's emoji: %r", exc)
            reacted = False

        stored_emoji = (await stored_emojis(self.bot.db_pool, guild.id, mid, emoji))[-1]

        query = """
            INSERT INTO reaction_roles
            (message_id, emoji, role_id, guild_id)
            VALUES
            ($1, $2, $3, $4)
            ON CONFLICT (message_id, emoji) DO UPDATE
                SET role_id = EXCLUDED.role_id
                WHERE reaction_roles.guild_id = EXCLUDED.guild_id
            RETURNING role_id;
            """

        written = await self.bot.db_pool.fetchval(
            query, mid, stored_emoji, role.id, guild.id
        )
        if written is None:
            return None

        self.cache[(mid, emoji_key(emoji))] = role.id

        embed = discord.Embed(
            title=_("Reaction role added"),
            colour=random_colour(),
        )
        embed.add_field(name=_("Message"), value=f"`{mid}`")
        embed.add_field(name=_("Emoji"), value=emoji)
        embed.add_field(name=_("Role"), value=f"<@&{role.id}>")
        if not reacted:
            embed.description = _(
                "I couldn't add the reaction myself. React with that emoji once so "
                "the others can click it."
            )
        return embed

    async def _prompt_add(self, ctx):
        """Open the guided add modal (slash) or a builder button (prefix)."""

        interaction = ctx.interaction
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.send_modal(
                AddReactionRoleModal(self, ctx.guild, ctx.channel.id)
            )
            return

        view = AddReactionRoleView(self, ctx.guild, ctx.channel.id, ctx.author.id)
        embed = discord.Embed(
            title=_("Add a reaction role"),
            description=_(
                "Open the builder to map an emoji on a message to a role."
            ),
            colour=random_colour(),
        )
        view.message = await ctx.send(embed=embed, view=view)

    @reactionrole.command(name="add")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @discord.app_commands.describe(
        message_id="The ID of the message to react to (blank opens a builder).",
        emoji="The emoji members react with.",
        role="The role that emoji grants.",
    )
    async def reactionrole_add(
        self,
        ctx,
        message_id: str = None,
        emoji: str = None,
        role: discord.Role = None,
    ):
        """Map an emoji on a message to a role.

        Give ``<message_id> <emoji> <role>`` for the classic one-shot, or run it
        with no arguments to open a guided builder.
        """

        # Guided path: anything missing opens the modal builder instead.
        if message_id is None or emoji is None or role is None:
            await self._prompt_add(ctx)
            return

        try:
            mid = int(message_id)
        except ValueError:
            await ctx.send(_("That doesn't look like a valid message ID."))
            return

        # manage_roles gates the command but proves nothing about hierarchy: a
        # mod must outrank the role they are making self-assignable, and Yasuho
        # must be able to grant it at all (not @everyone, not managed by an
        # integration, below her own top role) or every grant would silently 403.
        err = modchecks.self_assignable_role_error(ctx.author, ctx.guild, role)
        if err:
            await ctx.send(err)
            return

        # Show a typing indicator (and let the slash interaction resolve) so the
        # message fetch, reaction add and DB write can't blow the 3s window.
        async with ctx.typing():
            try:
                embed = await self._persist_reaction_role(
                    ctx.guild, ctx.channel, mid, emoji, role
                )
            except ReactionRoleRefused as exc:
                await ctx.send(str(exc))
                return

        if embed is None:
            await ctx.send(
                _("That message already has a reaction role in another server.")
            )
            return

        await ctx.send(embed=embed)

    @reactionrole.command(name="remove")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @discord.app_commands.describe(
        message_id="The message the mapping is on.",
        emoji="The emoji to unmap.",
    )
    async def reactionrole_remove(self, ctx, message_id: str, emoji: str):
        """Remove an emoji-to-role mapping from a message."""

        try:
            mid = int(message_id)
        except ValueError:
            await ctx.send(_("That doesn't look like a valid message ID."))
            return

        stored = await stored_emojis(self.bot.db_pool, ctx.guild.id, mid, emoji)

        # Scope the delete to this guild so a mod cannot wipe another guild's
        # mapping by guessing a message id; only drop the cache if we removed a row.
        query = """
            DELETE FROM reaction_roles
            WHERE message_id = $1 AND emoji = ANY($2::text[]) AND guild_id = $3;
            """

        result = await self.bot.db_pool.execute(
            query, mid, stored, ctx.guild.id
        )
        if result == "DELETE 0":
            await ctx.send(_("No reaction role with that emoji on that message."))
            return
        self.cache.pop((mid, emoji_key(emoji)), None)

        embed = discord.Embed(
            title=_("Reaction role removed"),
            colour=random_colour(),
        )
        embed.add_field(name=_("Message"), value=f"`{mid}`")
        embed.add_field(name=_("Emoji"), value=emoji)
        await ctx.send(embed=embed)

    @reactionrole.command(name="list")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    async def reactionrole_list(self, ctx):
        """List the reaction roles of this server."""

        query = """
            SELECT message_id, emoji, role_id FROM reaction_roles
            WHERE guild_id = $1;
            """

        rows = await self.bot.db_pool.fetch(query, ctx.guild.id)

        if not rows:
            embed = discord.Embed(
                title=_("Reaction roles"),
                description=_("No reaction roles have been set up for this guild."),
                colour=random_colour(),
            )
            await ctx.send(embed=embed)
            return

        lines = [
            _("Message `{mid}` - {emoji} -> <@&{role}>").format(
                mid=row["message_id"], emoji=row["emoji"], role=row["role_id"]
            )
            for row in rows
        ]
        await Paginator(
            paginate_lines(lines, title=_("Reaction roles")), author_id=ctx.author.id
        ).start(ctx)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        if payload.guild_id is None or payload.member is None or payload.member.bot:
            return

        key = (payload.message_id, emoji_key(payload.emoji))
        rid = self.cache.get(key)

        if not rid:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return

        role = guild.get_role(rid)

        if role and modchecks.bot_can_assign_role(role, guild):
            try:
                await payload.member.add_roles(role, reason="Reaction role")
            except Exception:
                log.exception("Failed to add role")

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        """Take the mapped role back off, in ONE REST call even uncached.

        Discord does NOT send the member object on a reaction REMOVE (only on an
        add), and this bot runs with ``chunk_guilds_at_startup=False``
        (``core.py``), so the member cache is sparse BY DESIGN: on a busy guild
        the reacting member is usually absent from it. The old body answered that
        with ``guild.get_member(...) or await guild.fetch_member(...)`` and then
        ``Member.remove_roles``, i.e. TWO REST calls - a GET to rebuild an object
        whose only use was to carry an id into the very next request.

        ``Member.remove_roles(role, reason=...)`` with the default
        ``atomic=True`` is literally
        ``state.http.remove_role(guild.id, member.id, role.id, reason=reason)``
        (discord.py 2.7.1, member.py l.1188-1196) - no client-side hierarchy or
        membership check, no cache read. So on a cache MISS the id-only call
        below is byte-identical on the wire, minus the fetch.

        The guards are the same ones, in a cheaper order:

        * the mapping lookup still decides everything, first;
        * ``guild.get_role`` still has to resolve the role - and now runs BEFORE
          any REST call, so a mapping whose role was deleted costs zero requests
          instead of a wasted member fetch;
        * a member we DO have cached keeps going through ``Member.remove_roles``:
          same one request, and the cached object stays the thing the library
          maintains;
        * ``discord.NotFound`` is swallowed rather than logged, because that is
          precisely the case the old ``except discord.HTTPException`` handled
          silently: the member (or the role) is gone, so there is nothing to
          remove and nothing to report.
        """
        if payload.guild_id is None:
            return

        key = (payload.message_id, emoji_key(payload.emoji))
        rid = self.cache.get(key)

        if not rid:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return

        role = guild.get_role(rid)
        if role is None or not modchecks.bot_can_assign_role(role, guild):
            return

        member = guild.get_member(payload.user_id)
        if member is not None:
            try:
                await member.remove_roles(role, reason=REMOVE_REASON)
            except Exception:
                log.exception("Failed to remove role")
            return

        try:
            await self.bot.http.remove_role(
                guild.id, payload.user_id, role.id, reason=REMOVE_REASON
            )
        except discord.NotFound:
            pass
        except Exception:
            log.exception("Failed to remove role")


async def setup(bot):
    await bot.add_cog(ReactionRoles(bot))
