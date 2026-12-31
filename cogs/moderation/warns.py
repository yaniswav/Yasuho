"""Warn family: the warn/delwarn/warnings/warninfo command surface.

House concern-split of the moderation package. This module owns the warn-family
commands (``warn``, ``delwarn``, the ``warnings`` view/config group, and
``warninfo``), the escalation hook wiring the ``warn`` command fires, the
paginated ``WarningsView`` those commands render, and the per-command
persistence helper ``remove_warn_case``. It joins the existing
``cogs/moderation/warn_config.py`` (the ``/warnings config`` control panel and
the escalation presentation helpers) and ``tools/warn_escalation.py`` (the pure
policy engine) as the complete warns package.

Cog split: discord.py hybrid commands are cog-bound, so the warn family lives on
its own :class:`Warns` cog. ``cogs/moderation/moderation.py`` keeps the member
actions (kick/ban/mute/...), purge/clean and the case/history commands on the
:class:`~cogs.moderation.moderation.Moderation` cog and registers BOTH cogs from
its ``setup``; this module has no ``setup`` of its own. The commands' names,
permissions, descriptions and slash-tree positions are unchanged - they are root
commands, so a second cog does not move them in the tree.

Import direction is one-way: this module imports ``warn_config`` (and tools),
never the moderation cog, so there is no cycle. ``moderation.py`` re-exports
:class:`WarningsView` for backward compatibility with existing imports.

The ``_post_modlog`` helper is a deliberate verbatim duplicate of the same
stateless helper on the Moderation cog: the moved ``warn`` command calls
``self._post_modlog`` and must stay AST-verbatim, so the cog it now lives on
carries its own copy rather than reaching across cogs (which would rewrite the
command body). It is the minimal seam, not shared state.

Typography rule: ASCII '-' and '...' only. No em dashes, en dashes, or the fancy
ellipsis anywhere in this file.
"""

import logging
import types

import discord
from discord.ext import commands

from . import modactions
from cogs.moderation.warn_config import (
    WarnConfigPanel,
    escalation_dm,
    escalation_failure_notice,
    escalation_summary,
    next_step,
    warn_dm,
)
from tools import i18n, modchecks, warn_escalation
from tools.i18n import N_, _
from tools.views import AuthorView

log = logging.getLogger(__name__)

WARN_HISTORY_CAP = 100
# Discord's code for a bot that opens private messages too fast.
OPENING_DMS_TOO_FAST = 40003
# Why a warned member got no private message, said on the card.
NOT_ACCEPTED = N_("Not delivered: this member does not accept private messages.")
NOT_SENT = N_("Not delivered: Discord did not accept the message.")
# Characters of each reason shown in the /warnings list (ten rows a page).
WARN_LIST_REASON_LIMIT = 300


class WarningsView(AuthorView):
    """Author-restricted, paginated list of a member's warn-cases.

    A dropdown selects a warn on the current page and the danger button removes
    it (deletes the case row and decrements the member's ``warns_count``).
    """

    needs = "kick_members"

    def __init__(self, cog, guild, member, warns, author_id, *, per_page=10, timeout=120):
        super().__init__(
            author_id, timeout=timeout, deny_message="This menu isn't for you."
        )
        self.cog = cog
        self.guild = guild
        self.member = member
        self.warns = list(warns)  # asyncpg Records, newest first
        self.per_page = per_page
        self.index = 0
        self.selected = None

        self.select = discord.ui.Select(
            placeholder=_("Select a warn to remove..."), row=0
        )
        self.select.callback = self._on_select
        self.add_item(self.select)
        self._rebuild()

    @property
    def page_count(self):
        if not self.warns:
            return 1
        return (len(self.warns) + self.per_page - 1) // self.per_page

    def _page_slice(self):
        start = self.index * self.per_page
        return self.warns[start : start + self.per_page]

    def _mod_text(self, moderator_id):
        mod = self.guild.get_member(moderator_id)
        return mod.mention if mod else f"<@{moderator_id}>"

    def embed(self):
        embed = discord.Embed(
            title=_("Warnings - {member}").format(member=self.member),
            colour=modactions.action_colour("warn"),
        )
        embed.set_thumbnail(url=self.member.display_avatar.url)

        page = self._page_slice()
        if not page:
            embed.description = _("No warnings on record.")
        else:
            lines = []
            for warn in page:
                reason = (
                    modactions.shown_reason(warn["reason"])
                    if warn["reason"]
                    else _("*No reason provided*")
                )
                # Ten full reasons would overrun the 4096-character embed
                # description, so each row shows the start of its reason.
                if len(reason) > WARN_LIST_REASON_LIMIT:
                    reason = reason[: WARN_LIST_REASON_LIMIT - 3] + "..."
                when = discord.utils.format_dt(warn["created_at"], "R")
                lines.append(
                    _("**Case #{case}** - {reason}\nby {mod} - {when}").format(
                        case=warn["case_number"],
                        reason=reason,
                        mod=self._mod_text(warn["moderator_id"]),
                        when=when,
                    )
                )
            embed.description = "\n\n".join(lines)

        embed.set_footer(
            text=_("Page {current}/{total} - {count} warn(s)").format(
                current=self.index + 1,
                total=self.page_count,
                count=len(self.warns),
            )
        )
        return embed

    def _rebuild(self):
        """Refresh the select options and button states for the current page."""
        page = self._page_slice()
        options = []
        for warn in page:
            reason = modactions.shown_reason(warn["reason"])
            options.append(
                discord.SelectOption(
                    label=_("Case #{case}").format(case=warn["case_number"]),
                    description=reason[:100],
                    value=str(warn["case_number"]),
                )
            )

        if options:
            self.select.options = options
            self.select.disabled = False
        else:
            self.select.options = [
                discord.SelectOption(label=_("No warnings"), value="none")
            ]
            self.select.disabled = True

        self.selected = None
        self.remove_warn.disabled = True
        self.prev_page.disabled = self.index <= 0
        self.next_page.disabled = self.index >= self.page_count - 1

    async def _on_select(self, interaction):
        try:
            self.selected = int(self.select.values[0])
            self.remove_warn.disabled = False
            for option in self.select.options:
                option.default = option.value == self.select.values[0]
            await interaction.response.edit_message(view=self)
        except Exception:
            log.exception("Warnings select failed")
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message(
                        _("Couldn't select that warn, please try again."),
                        ephemeral=True,
                    )
                except Exception:
                    log.exception("Warnings select failed")

    @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.secondary, row=1)
    async def prev_page(self, interaction, button):
        await self._turn(interaction, self.index - 1)

    @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.secondary, row=1)
    async def next_page(self, interaction, button):
        await self._turn(interaction, self.index + 1)

    async def _turn(self, interaction, index):
        try:
            self.index = max(0, min(index, self.page_count - 1))
            self._rebuild()
            await interaction.response.edit_message(embed=self.embed(), view=self)
        except Exception:
            log.exception("Warnings pagination failed")
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message(
                        _("Couldn't turn the page, please try again."), ephemeral=True
                    )
                except Exception:
                    log.exception("Warnings pagination failed")

    @discord.ui.button(label=N_("Remove warn"), style=discord.ButtonStyle.danger, row=1)
    async def remove_warn(self, interaction, button):
        if self.selected is None:
            return await interaction.response.send_message(
                _("Pick a warn from the dropdown first."), ephemeral=True
            )

        # Read the pick before any await: a later dropdown change must not
        # redirect this click to another case.
        removed = self.selected
        try:
            # The member fetch and the mod-log post below must not eat the 3 s.
            await interaction.response.defer()

            # Re-check the rank at click time against the target's CURRENT
            # membership: the clicker may not clear their own warns or those of
            # someone they don't outrank. A target who left the guild has no
            # rank to compare, so their warns stay removable. Removing a warn
            # is a database write, so the bot's own rank is not checked.
            err = await modchecks.hierarchy_error_resolved(
                types.SimpleNamespace(author=interaction.user, guild=self.guild),
                discord.Object(id=self.member.id),
                check_bot=False,
            )
            if err:
                return await interaction.followup.send(err, ephemeral=True)

            if await self.cog.remove_warn_case(
                self.guild.id, self.member.id, removed
            ):
                await self.cog._log_warn_removal(
                    self.guild,
                    self.member,
                    interaction.user,
                    lambda: _("Removed case #{case} for {member}.").format(
                        case=removed, member=self.member.mention
                    ),
                )

            self.warns = [
                w for w in self.warns if w["case_number"] != removed
            ]
            if self.index >= self.page_count:
                self.index = self.page_count - 1
            self._rebuild()
            await interaction.edit_original_response(
                embed=self.embed(), view=self
            )
        except Exception:
            log.exception("Failed to remove warn case")
            send = (
                interaction.followup.send
                if interaction.response.is_done()
                else interaction.response.send_message
            )
            try:
                await send(
                    _("Couldn't remove that warn, please try again."), ephemeral=True
                )
            except Exception:
                log.exception("Failed to remove warn case")


class Warns(commands.Cog):
    """Warnings and warn-escalation commands."""

    def __init__(self, bot):
        self.bot = bot

    async def _post_modlog(self, guild, embed):
        """Funnel a mod-action embed to the guild's configured mod-log channel."""
        await modactions.funnel_action(self.bot, guild, embed)

    async def _log_warn_removal(self, guild, member, moderator, summary):
        """Record a warn removal in the mod-log (the cases are hard-deleted).

        ``summary`` is called here so that it is written in the server's language.
        """
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            embed = discord.Embed(
                title=_("Warn removed"),
                description=summary(),
                colour=modactions.action_colour("note"),
                timestamp=discord.utils.utcnow(),
            )
            embed.add_field(name=_("User"), value=f"{member.mention} (`{member.id}`)")
            embed.add_field(name=_("Moderator"), value=moderator.mention)
        await self._post_modlog(guild, embed)

    async def remove_warn_case(self, guild_id, user_id, case_number):
        """Delete a member's warn-case row and clamp their warns_count at 0.

        Owns the persistence the warnings UI used to run inline: removes the
        single ``warn`` case and decrements the running ``warns_count`` (floored
        at 0 via ``GREATEST(..., 0)``).
        """
        removed, _remaining = await modactions.remove_warn_case(
            self.bot.db_pool, guild_id, user_id, case_number
        )
        return bool(removed)

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    @discord.app_commands.describe(member="The member to check.")
    async def warninfo(self, ctx, member: discord.Member | discord.User):
        """Show how many warns a member currently has."""

        query = """

        SELECT warns_count FROM warns
        WHERE guild_id = $1 AND user_id = $2;

        """

        fetch = await self.bot.db_pool.fetchval(query, ctx.guild.id, member.id)

        if not fetch:
            return await ctx.send(
                _("{member} has no warns.").format(member=member.mention)
            )

        await ctx.send(
            _("{member} has {count} warn(s)").format(
                member=member.mention, count=fetch
            )
        )

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    @discord.app_commands.describe(member="The member to warn.", reason="Why they're being warned (they receive it).")
    async def warn(self, ctx, member: discord.Member, *, reason: str = None):
        """Warn a member (escalates per this server's warn rules)."""

        err = modchecks.reason_error(reason)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        err = modchecks.hierarchy_error(ctx, member)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        # Every warn is recorded as its own case for history/auditing, while the
        # warns_count row is the running total the escalation policy keys on.
        # record_warn owns both writes atomically and is shared with AutoMod, so
        # both surfaces count identically. The policy is per-guild configurable
        # (defaulting to kick at 3 for an unconfigured server).
        num, new_count = await modactions.record_warn(
            self.bot.db_pool,
            ctx.guild.id,
            member.id,
            ctx.author.id,
            reason,
        )

        policy, _default = await modactions.load_escalation_policy(
            self.bot.db_pool, ctx.guild.id
        )
        rule = warn_escalation.action_for_count(policy, new_count)

        # A kicked or banned member has no next step.
        removes = rule is not None and rule["action"] in (
            warn_escalation.KICK,
            warn_escalation.BAN,
        )

        # Read by the channel and copied to the mod-log: the server's language.
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, ctx.guild)):
            embed = modactions.case_embed(num, "warn", member, ctx.author, reason)
            if rule is None:
                embed.add_field(name=_("Warns"), value=str(new_count), inline=False)
            else:
                embed.add_field(
                    name=_("Auto-action"),
                    value=escalation_summary(new_count, rule),
                    inline=False,
                )
            following = None if removes else next_step(policy, new_count)
            if following:
                embed.add_field(name=_("Next step"), value=following, inline=False)

        # The case embed reads the same whether or not a rule's action succeeds, so
        # it answers first and the DM and action below never hold up the interaction.
        card = await ctx.send(embed=embed)
        applied = (escalation_dm, new_count, rule, reason)
        plain = (warn_dm, new_count, reason)

        # No rule fires at this exact count: tell the member about the warn.
        if rule is None:
            _sent, problem = await self._dm(member, ctx.guild, *plain)
            await self._say_not_told(card, ctx.guild, embed, problem)
            await self._post_modlog(ctx.guild, embed)
            return

        # A rule fires. A kicked or banned member usually shares no guild with the
        # bot any more, so Discord refuses a DM sent afterwards: tell them first.
        dm = problem = None
        if removes:
            dm, problem = await self._dm(member, ctx.guild, *applied)
        ok = await modactions.apply_escalation_action(
            self.bot, ctx.guild, member, rule
        )
        if not ok:
            # Role hierarchy, missing permissions... The warn itself stands, so the
            # member hears about that, in place of an action that did not happen.
            await ctx.send(escalation_failure_notice(member.mention, new_count, rule))
            if dm is not None or not removes:
                dm, problem = await self._dm(member, ctx.guild, *plain, replaces=dm)
        elif not removes:
            dm, problem = await self._dm(member, ctx.guild, *applied)
        await self._say_not_told(card, ctx.guild, embed, problem)
        await self._post_modlog(ctx.guild, embed)

    async def _dm(self, member, guild, text, *args, replaces=None):
        """Best-effort private message, in the member's language.

        ``text(guild name, *args)`` writes it, over the message ``replaces`` if there
        is one. Returns ``(message, why the member did not get it)``, one of them None;
        both for a bot. Only ``/warn`` sends one: AutoMod records warns too, and would
        write to a spammer at every message.
        """
        if member.bot:
            return None, None
        try:
            locale = await i18n.resolve_locale(
                self.bot, user_id=member.id, guild_id=guild.id
            )
            with i18n.locale(locale):
                content = text(guild.name, *args)
            if replaces is not None:
                try:
                    return await replaces.edit(content=content), None
                except discord.HTTPException:
                    log.debug("Could not correct a warn DM", exc_info=True)
            return await member.send(content), None
        except discord.HTTPException as exc:
            if isinstance(exc, discord.Forbidden) and exc.code != OPENING_DMS_TOO_FAST:
                # Closed DMs or no shared guild: routine, not an error.
                return None, NOT_ACCEPTED
            log.info("Warn DM not delivered (HTTP %s)", exc.status)
        except Exception:
            log.exception("Failed to DM member after a warn")
        return None, NOT_SENT

    async def _say_not_told(self, card, guild, embed, problem):
        """Add ``problem`` to the warn's card when the member got no message."""
        if problem is None:
            return
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            embed.add_field(name=_("Private message"), value=_(problem), inline=False)
        try:
            await card.edit(embed=embed)
        except discord.HTTPException:
            log.debug("Could not update a warn card", exc_info=True)

    @commands.hybrid_command(aliases=["rmwarn", "removewarn"])
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    @discord.app_commands.describe(
        member="The member to remove warns from.", num="How many warns to remove (default 1)."
    )
    async def delwarn(self, ctx, member: discord.Member, num: int = 1):
        """Remove a warn from a member."""

        if num < 1:
            return await ctx.send(_("The number of warns must be at least 1."))

        # A database-only action: the bot's own rank does not matter here.
        err = modchecks.hierarchy_error(ctx, member, check_bot=False)
        if err:
            return await ctx.send(err, delete_after=modchecks.REFUSAL_SECONDS)

        removed, remaining = await modactions.remove_latest_warns(
            self.bot.db_pool, ctx.guild.id, member.id, num
        )
        if not removed:
            return await ctx.send(
                _("{member} has no warns!").format(member=member.mention)
            )

        def summary():
            if remaining == 0:
                return _("Removed all warns for {member}.").format(
                    member=member.mention
                )
            return _("Removed {num} warn(s) for {member}. [{remaining} warns]").format(
                num=removed, member=member.mention, remaining=remaining
            )

        await ctx.send(summary())
        await self._log_warn_removal(ctx.guild, member, ctx.author, summary)

    @commands.hybrid_group(
        name="warnings",
        aliases=["warns"],
        fallback="view",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    @discord.app_commands.describe(member="Whose warnings to browse (defaults to you).")
    async def warnings(self, ctx, member: discord.Member = None):
        """Interactively browse and remove a member's warnings."""

        member = member or ctx.author

        rows = await self.bot.db_pool.fetch(
            "SELECT case_number, reason, moderator_id, created_at FROM cases "
            "WHERE guild_id = $1 AND user_id = $2 AND action = 'warn' "
            "ORDER BY case_number DESC LIMIT $3;",
            ctx.guild.id,
            member.id,
            WARN_HISTORY_CAP,
        )

        view = WarningsView(self, ctx.guild, member, rows, ctx.author.id)
        view.message = await ctx.send(embed=view.embed(), view=view)

    @warnings.command(name="config")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def warnings_config(self, ctx):
        """Configure this server's warn escalation rules (threshold -> action)."""

        # manage_guild-gated (the browse fallback keeps its kick_members gate;
        # invoke_without_command=True means a subcommand runs only its own
        # checks, so this needs manage_guild only - see the command-tree notes).
        policy, _default = await modactions.load_escalation_policy(
            self.bot.db_pool, ctx.guild.id
        )
        state = {
            "policy": policy,
            "pending_action": warn_escalation.TIMEOUT,
        }
        view = WarnConfigPanel(self, ctx.guild, ctx.author.id, state)
        view.message = await ctx.send(view=view)
