import logging

import discord
from discord.ext import commands

from cogs.community import vote_ask
from cogs.config import config_transfer
from cogs.system.events import autorole_skips_bots, can_give_autorole
from tools import (
    autoroles,
    db,
    modchecks,
    premium,
    premium_upsell,
    role_audit,
    settings,
)
from tools.formats import random_colour
from tools.i18n import N_, _
from tools.interactions import defer, notify_failure, refresh_layout, reply
from tools.views import AuthorLayoutView

log = logging.getLogger(__name__)

# Sentinel for "we tried to read this feature's state but the lookup failed".
# Distinct from None, which legitimately means "not configured".
_UNKNOWN = object()

# Features the panel can route the admin to. Leveling is toggled in-panel; the
# rest each point at their dedicated setup command. Each value is N_-marked for
# extraction and translated at the use site via _(...) (see handle_select).
GUIDANCE = {
    "prefix": N_(
        "Use `/prefix set <prefix>` to change the command prefix for this "
        "server."
    ),
    "autorole": N_(
        "Use `/autorole add <role>` to choose the roles new members receive on "
        "join."
    ),
    "automod": N_(
        "Use `/automod panel` to open the interactive AutoMod control panel "
        "(custom + native filters)."
    ),
    "modlog": N_(
        "Use `/modlog panel` to choose the log channel and what is logged."
    ),
    "starboard": N_(
        "Use `/starboard set <channel> [threshold]` to set up the starboard."
    ),
    "welcome": N_(
        "Use `/welcome panel` to choose the channel and write the welcome message."
    ),
}


def _onoff(value):
    """Render a tri-state boolean (True / False / unknown) as a labelled dot."""

    if value is _UNKNOWN:
        return "❔ " + _("Unknown")
    return ("🟢 " + _("Enabled")) if value else ("🔴 " + _("Disabled"))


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

    await refresh_layout(interaction, message, view, surface="config panel")


# ----------------------------------------------------------------------
# Interactive server-settings panel (Components V2)
# ----------------------------------------------------------------------
class ConfigSelect(discord.ui.Select):
    """Pick a feature: Leveling toggles in place, others point to a command."""

    def __init__(self, panel):
        self.panel = panel
        leveling = panel.state.get("leveling")
        if leveling is _UNKNOWN:
            lvl_desc = _("Current state unknown")
        elif leveling:
            lvl_desc = _("Currently enabled - select to disable")
        else:
            lvl_desc = _("Currently disabled - select to enable")

        options = [
            discord.SelectOption(
                label=_("Anime alerts"),
                value="anime",
                emoji="📺",
                description=_("Episode alerts for the shows you follow"),
            ),
            discord.SelectOption(
                label=_("Leveling"),
                value="leveling",
                emoji="📈",
                description=lvl_desc[:100],
            ),
            discord.SelectOption(
                label=_("Prefix"),
                value="prefix",
                emoji="💬",
                description=_("Change the command prefix"),
            ),
            discord.SelectOption(
                label=_("Auto-roles"),
                value="autorole",
                emoji="🎭",
                description=_("Roles granted to new members"),
            ),
            discord.SelectOption(
                label=_("AutoMod"),
                value="automod",
                emoji="🛡️",
                description=_("Filter links, invites and spam"),
            ),
            discord.SelectOption(
                label=_("Mod-log"),
                value="modlog",
                emoji="📝",
                description=_("Keep a record of moderation in a channel"),
            ),
            discord.SelectOption(
                label=_("Starboard"),
                value="starboard",
                emoji="⭐",
                description=_("Configure the starboard"),
            ),
            discord.SelectOption(
                label=_("Welcome"),
                value="welcome",
                emoji="👋",
                description=_("Configure welcome messages"),
            ),
            discord.SelectOption(
                label=_("Vote suggestions"),
                value="vote_ask",
                emoji="🗳️",
                description=(
                    _("Currently enabled - select to disable")
                    if panel.state["vote_ask"]
                    else _("Currently disabled - select to enable")
                )[:100],
            ),
        ]
        super().__init__(
            placeholder=_("Configure a feature..."),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction):
        await self.panel.handle_select(interaction, self.values[0])


class ConfigPanel(AuthorLayoutView):
    """Author-restricted overview of every server feature, with quick controls.

    A single Components V2 :class:`~discord.ui.Container` in the house style
    established by the welcome/Twitch panels: a Section (guild icon thumbnail
    accessory + summary lines) holds every feature's current state, and one
    ActionRow carries the feature select. Re-renders are view=-only edits (see
    ``_refresh_layout``); the deny wording matches AuthorLayoutView's default
    ("This panel isn't for you.", the same wording the old AuthorView-based
    panel used explicitly), so it is left unset here.
    """

    def __init__(self, cog, author_id, guild, state, timeout=180):
        super().__init__(author_id, timeout=timeout)
        self.cog = cog
        self.guild = guild
        self.state = state
        self._build()

    # -- rendering ------------------------------------------------------
    def _build(self):
        state = self.state
        container = discord.ui.Container(accent_colour=random_colour())

        role_ids = state["autorole"]
        if role_ids:
            autorole_value = "🟢 " + " ".join(f"<@&{r}>" for r in role_ids)
            if state["autorole_paused"]:
                autorole_value += " · " + _("{n} paused").format(
                    n=state["autorole_paused"]
                )
        else:
            autorole_value = "🔴 " + _("Not set up")

        starboard = state["starboard"]
        if starboard is _UNKNOWN:
            starboard_value = "❔ " + _("Unknown")
        elif starboard is None:
            starboard_value = "🔴 " + _("Not set up")
        else:
            channel_id, threshold = starboard
            starboard_value = f"🟢 <#{channel_id}> · {threshold} ⭐"

        automod = state["automod"]
        if automod is _UNKNOWN:
            automod_value = "❔ " + _("Unknown")
        elif automod is None:
            automod_value = "🔴 " + _("Not set up")
        else:
            antilink, antispam = automod
            automod_value = (
                _("Anti-link")
                + f" {'🟢' if antilink else '🔴'} · "
                + _("Anti-spam")
                + f" {'🟢' if antispam else '🔴'}"
            )

        modlog = state["modlog"]
        if modlog is _UNKNOWN:
            modlog_value = "❔ " + _("Unknown")
        elif modlog:
            modlog_value = f"🟢 <#{modlog}>"
        else:
            modlog_value = "🔴 " + _("Not set up")

        welcome = state["welcome"]
        if welcome is _UNKNOWN:
            welcome_value = "❔ " + _("Unknown")
        elif welcome:
            welcome_value = f"🟢 <#{welcome}>"
        else:
            welcome_value = "🔴 " + _("Not set up")

        field_lines = [
            "**💬 {label}:** `{value}`".format(
                label=_("Prefix"), value=state["prefix"]
            ),
            "**📈 {label}:** {value}".format(
                label=_("Leveling"), value=_onoff(state["leveling"])
            ),
            "**🎭 {label}:** {value}".format(
                label=_("Auto-roles"), value=autorole_value
            ),
            "**⭐ {label}:** {value}".format(
                label=_("Starboard"), value=starboard_value
            ),
            "**🛡️ {label}:** {value}".format(
                label=_("AutoMod"), value=automod_value
            ),
            "**📝 {label}:** {value}".format(
                label=_("Mod-log"), value=modlog_value
            ),
            "**👋 {label}:** {value}".format(
                label=_("Welcome"), value=welcome_value
            ),
            "**🗳️ {label}:** {value}".format(
                label=_("Vote suggestions"), value=_onoff(state["vote_ask"])
            ),
        ]

        header_text = discord.ui.TextDisplay(
            "### ⚙️ "
            + _("Configuration")
            + f" · {self.guild.name}"
            + "\n"
            + _(
                "An overview of every feature for this server. Use the menu "
                "below to toggle **Leveling** or jump to a feature's setup "
                "command."
            )
            + " "
            + _(
                "More leveling setup: `/levelconfig rewards add`, "
                "`/levelconfig card panel` and more."
            )
            + "\n\n"
            + "\n".join(field_lines)
        )

        icon = getattr(self.guild, "icon", None)
        if icon is not None:
            container.add_item(
                discord.ui.Section(
                    header_text, accessory=discord.ui.Thumbnail(icon.url)
                )
            )
        else:
            container.add_item(header_text)

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(ConfigSelect(self)))
        container.add_item(
            discord.ui.TextDisplay(
                "-# "
                + _("Only you can use these controls")
                + " · "
                + _("times out after 3 min")
            )
        )
        self.add_item(container)

    async def _rerender(self, interaction):
        """Rebuild from current state so the select's labels stay accurate."""

        new = ConfigPanel(
            self.cog, self.author_id, self.guild, dict(self.state)
        )
        new.message = self.message
        self.stop()
        await _refresh_layout(interaction, self.message, new)

    # -- callbacks ------------------------------------------------------
    async def handle_select(self, interaction, key):
        if key == "leveling":
            await self._toggle_leveling(interaction)
            return
        if key == "vote_ask":
            await self._toggle_vote_ask(interaction)
            return
        if key == "anime":
            await self._open_anime_alerts(interaction)
            return

        guidance = _(
            GUIDANCE.get(
                key, N_("Use the matching command to configure this feature.")
            )
        )
        try:
            # Re-render first so the dropdown resets, then send the tip.
            await self._rerender(interaction)
            await interaction.followup.send(guidance, ephemeral=True)
        except Exception:
            log.exception("Config panel guidance failed")
            await notify_failure(interaction)

    async def _open_anime_alerts(self, interaction):
        # The wizard checks Manage Server itself and opens as its own ephemeral
        # message; the panel re-renders first so its dropdown resets.
        from cogs.anilist.alerts_wizard import open_anime_alerts_wizard

        try:
            await self._rerender(interaction)
            await open_anime_alerts_wizard(interaction)
        except Exception:
            log.exception("Config panel anime alerts failed")
            await notify_failure(interaction)

    async def _toggle_leveling(self, interaction):
        try:
            current = self.state.get("leveling")
            new_value = True if current is _UNKNOWN else not bool(current)
            leveling = self.cog.bot.get_cog("Leveling")
            problem = (
                new_value
                and leveling is not None
                and await leveling.enable_refusal(self.guild, interaction.user)
            )
            if problem:
                return await reply(interaction, problem)
            await self.cog._set_leveling_enabled(self.guild.id, new_value)
            self.state["leveling"] = new_value
            await self._rerender(interaction)
        except Exception:
            log.exception("Config panel leveling toggle failed")
            await notify_failure(interaction)

    async def _toggle_vote_ask(self, interaction):
        try:
            wanted = not self.state["vote_ask"]
            await settings.set_guild(
                self.cog.bot.db_pool, self.guild.id, vote_ask.PREF_KEY, wanted
            )
            self.state["vote_ask"] = wanted
            await self._rerender(interaction)
        except Exception:
            log.exception("Config panel vote suggestions toggle failed")
            await notify_failure(interaction)


class Settings(commands.Cog):
    """Server configuration: prefix, auto-role, and the feature panel."""

    def __init__(self, bot):
        self.bot = bot

    async def _set_leveling_enabled(self, guild_id, enabled):
        """Persist a leveling on/off toggle through the Leveling cog.

        The Leveling cog owns the level_config table and the hot-path config cache,
        so the toggle is delegated to it in one call: it writes the row (the new
        source of truth) AND refreshes the in-memory map so the change applies on
        the very next message, no restart. Cross-cog by name is the house seam (see
        the many bot.get_cog call sites); if the Leveling cog is not loaded there is
        nothing to level, so this is a guarded no-op.
        """
        cog = self.bot.get_cog("Leveling")
        if cog is not None:
            await cog.set_enabled(guild_id, bool(enabled))

    @commands.hybrid_group()
    @commands.guild_only()
    async def prefix(self, ctx):
        """Manage the command prefix: set or view it."""


        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @prefix.command(name="set")
    @commands.cooldown(1.0, 15.0, commands.BucketType.user)
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(prefix="The new command prefix (max 10 characters).")
    async def set_prefix(self, ctx, prefix: str):
        """Change what text commands start with in this server."""

        # Reject a blank or whitespace-only prefix (which would break parsing)
        # and cap the length; a trailing space is kept on purpose (e.g. "y ").
        if not prefix.strip():
            return await ctx.send(_("The prefix can't be blank."))
        if len(prefix) > 10:
            return await ctx.send(
                _("The prefix can't be longer than 10 characters.")
            )

        # Under eager_cache_lock: bot.prefixes is mutated IN PLACE here while
        # core.load_eager_caches REBINDS it to a map it fetched earlier (the
        # dashboard resync re-runs that at runtime). Unsynchronised, a write
        # landing inside that reload goes to the dict the rebind discards, and
        # the guild keeps serving its old prefix although the row is correct.
        async with self.bot.eager_cache_lock:
            await db.upsert_guild_value(
                self.bot.db_pool, "prefixes", "prefix", ctx.guild.id, prefix
            )
            self.bot.prefixes[ctx.guild.id] = prefix
        embed = discord.Embed(
            title=_("Server prefix"), colour=random_colour()
        )
        embed.add_field(name=_("Prefix has been set to:"), value=f"`{prefix}`")
        await ctx.send(embed=embed)

    @prefix.command(name="current", aliases=["list", "info"])
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_permissions(manage_guild=True)
    async def list_prefix(self, ctx):
        """Show the prefix of this server."""

        query = """

            SELECT prefix FROM prefixes
            WHERE guild_id = $1;

            """

        # The DB only stores *custom* prefixes now, so an unconfigured guild
        # gets None back - fall back to the bot-wide default for display.
        prefix = (
            await self.bot.db_pool.fetchval(query, ctx.guild.id)
        ) or self.bot.default_prefix
        embed = discord.Embed(
            title=_("Server prefix"), colour=random_colour()
        )
        embed.add_field(name=_("Current server prefix"), value=f"`{prefix}`")
        await ctx.send(embed=embed)

    @commands.hybrid_group(aliases=["auto-role"])
    @commands.guild_only()
    async def autorole(self, ctx):
        """Manage the auto-roles, given to every new member."""

        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @staticmethod
    def _autorole_refusal(ctx, role):
        """Why ``role`` may not become an auto-role, or None."""

        # An auto-role is a self-grant with extra steps: whatever lands here is
        # handed to EVERY member who joins, so manage_guild alone would let its
        # holder point it at any role below Yasuho and then rejoin (or invite an
        # alt) to collect it. Same helper the reaction-role / button-role
        # publishers use - the configurer must outrank the role AND Yasuho must
        # be able to grant it at all, or on_member_join would skip it forever
        # with nobody ever told.
        err = modchecks.self_assignable_role_error(ctx.author, ctx.guild, role)
        # The grant (cogs/system/events.py) skips a role carrying one of these
        # permissions, so storing it would look like success and never apply.
        if err is None and role_audit.refuse_dangerous_role(
            role, surface="autorole_set", guild_id=ctx.guild.id
        ):
            err = _(
                "That role carries powerful permissions, so I won't hand it out "
                "automatically."
            )
        return err

    async def _change_autoroles(self, ctx, change):
        """Store ``change(current ids)``; return the ids before and after.

        A deleted role leaves the list on the way: it cannot be picked in
        /autorole remove, so it would keep its place for ever.
        """

        def change_existing(current):
            return change([r for r in current if ctx.guild.get_role(r) is not None])

        # Under eager_cache_lock, for the reason spelled out in set_prefix - a
        # lost REMOVAL is worse than a lost set: the guild would keep granting a
        # role its row no longer names.
        async with self.bot.eager_cache_lock:
            before, after = await autoroles.update(
                self.bot.db_pool, ctx.guild.id, change_existing
            )
            if after:
                self.bot.autoroles[ctx.guild.id] = after
            else:
                self.bot.autoroles.pop(ctx.guild.id, None)
        return before, after

    async def _send_autoroles(self, ctx, role_ids, note=None):
        """Show the auto-roles, the ones over the limit marked, under ``note``."""

        limit = premium.resolve_guild_limits(self.bot, ctx.guild.id).max_autoroles
        lines = []
        for index, role_id in enumerate(role_ids):
            line = f"<@&{role_id}>"
            role = ctx.guild.get_role(role_id)
            if role is None:
                line = _("Deleted role") + f" (`{role_id}`)"
            elif index >= limit:
                line += " - " + _("paused (over the limit)")
            elif not can_give_autorole(
                role, ctx.guild
            ) or role_audit.refuse_dangerous_role(
                role, surface=role_audit.SURFACE_AUTOROLE, guild_id=ctx.guild.id
            ):
                line += " - " + _("I can't give this role")
            lines.append(line)
        embed = discord.Embed(
            title=_("Auto-roles"), description=note, colour=random_colour()
        )
        embed.add_field(
            name=_("New members receive"),
            value="\n".join(lines) or _("No role"),
            inline=False,
        )
        if role_ids:
            skips = await autorole_skips_bots(self.bot.db_pool, ctx.guild.id)
            embed.add_field(
                name=_("Bots"),
                value=_("Never receive them") if skips else _("Receive them too"),
            )
        await ctx.send(embed=embed)

    @autorole.command(name="set")
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(role="The role to grant new members automatically.")
    async def autorole_set(self, ctx, *, role: discord.Role):
        """Give new members this role only, in place of all the others."""

        err = self._autorole_refusal(ctx, role)
        if err:
            await ctx.send(err)
            return

        await ctx.defer()
        before, after = await self._change_autoroles(ctx, lambda _current: [role.id])
        dropped = [
            f"<@&{r}>"
            for r in before
            if r != role.id and ctx.guild.get_role(r) is not None
        ]
        note = None
        if dropped:
            note = _("Removed: {roles}").format(roles=" ".join(dropped))
        await self._send_autoroles(ctx, after, note)

    @autorole.command(name="add")
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(role="The role to grant new members automatically.")
    async def autorole_add(self, ctx, *, role: discord.Role):
        """Add a role that every new member receives."""

        err = self._autorole_refusal(ctx, role)
        if err:
            await ctx.send(err)
            return

        await ctx.defer()
        limit = premium.resolve_guild_limits(self.bot, ctx.guild.id).max_autoroles

        def add(current):
            if role.id in current or len(current) >= limit:
                return current
            return [*current, role.id]

        before, after = await self._change_autoroles(ctx, add)
        if role.id not in after:
            await premium_upsell.refuse_in_context(
                self.bot,
                ctx,
                _("This server already has the maximum of {n} auto-roles.").format(
                    n=limit
                ),
                limit_key="max_autoroles",
                benefit=str(premium.GUILD_PREMIUM.max_autoroles),
            )
            return
        note = _("This role is already in the list.") if role.id in before else None
        await self._send_autoroles(ctx, after, note)

    @autorole.command(name="remove")
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        role="The role to stop giving. Leave empty to remove them all."
    )
    # Not Optional[Role]: typed with the prefix, a misspelt role would then read
    # as no role at all and remove them all.
    async def autorole_rm(self, ctx, *, role: discord.Role = None):
        """Stop giving a role to new members, or all of them."""

        await ctx.defer()
        before, after = await self._change_autoroles(
            ctx,
            lambda current: [] if role is None else [r for r in current if r != role.id],
        )
        if role is None:
            note = _("New members no longer receive any role.") if before else None
        elif role.id in before:
            note = _("Removed: {roles}").format(roles=role.mention)
        else:
            note = _("This role is not in the list.")
        await self._send_autoroles(ctx, after, note)

    @autorole.command(name="info", aliases=["current"])
    @commands.cooldown(1.0, 5.0, commands.BucketType.user)
    @commands.has_permissions(manage_guild=True)
    async def autorole_info(self, ctx):
        """Show the roles every new member receives."""

        role_ids = await autoroles.load_one(self.bot.db_pool, ctx.guild.id)
        await self._send_autoroles(ctx, role_ids or ())

    # -- config panel ---------------------------------------------------
    async def _config_state(self, guild):
        """Collect every feature's current state, each lookup guarded."""

        pool = self.bot.db_pool
        gid = guild.id
        state = {}

        state["prefix"] = self.bot.prefixes.get(gid) or self.bot.default_prefix
        role_ids = self.bot.autoroles.get(gid, ())
        limit = premium.resolve_guild_limits(self.bot, gid).max_autoroles
        state["autorole"] = role_ids[:limit]
        state["autorole_paused"] = len(role_ids[limit:])

        try:
            # Read the authoritative in-memory answer from the Leveling cog, which
            # already resolved level_config with the legacy JSONB fallback at load;
            # _UNKNOWN if that cog is not loaded (nothing to level).
            leveling_cog = self.bot.get_cog("Leveling")
            state["leveling"] = (
                leveling_cog.is_enabled(gid)
                if leveling_cog is not None
                else _UNKNOWN
            )
        except Exception:
            log.exception("Config panel: failed to read leveling setting")
            state["leveling"] = _UNKNOWN

        try:
            row = await pool.fetchrow(
                "SELECT channel_id, threshold FROM starboard "
                "WHERE guild_id = $1",
                gid,
            )
            state["starboard"] = (
                (row["channel_id"], row["threshold"]) if row else None
            )
        except Exception:
            log.exception("Config panel: failed to read starboard config")
            state["starboard"] = _UNKNOWN

        try:
            row = await pool.fetchrow(
                "SELECT antilink, antispam FROM automod WHERE guild_id = $1",
                gid,
            )
            state["automod"] = (
                (bool(row["antilink"]), bool(row["antispam"]))
                if row is not None
                else None
            )
        except Exception:
            log.exception("Config panel: failed to read automod config")
            state["automod"] = _UNKNOWN

        try:
            state["modlog"] = await pool.fetchval(
                "SELECT channel_id FROM modlog WHERE guild_id = $1", gid
            )
        except Exception:
            log.exception("Config panel: failed to read modlog config")
            state["modlog"] = _UNKNOWN

        try:
            # Welcome stores its state as a JSONB blob via settings.set_guild;
            # the legacy ``welcome`` table is no longer written, so read the blob
            # the same way the Welcome cog does (matches starboard/automod/modlog).
            blob = await settings.get_guild(pool, gid, "welcome", None)
            state["welcome"] = (
                blob.get("channel_id") if blob and blob.get("enabled") else None
            )
        except Exception:
            log.exception("Config panel: failed to read welcome config")
            state["welcome"] = _UNKNOWN

        try:
            state["vote_ask"] = await settings.get_guild(
                pool, gid, vote_ask.PREF_KEY, True
            )
        except Exception:
            log.exception("Config panel: failed to read the vote suggestions")
            state["vote_ask"] = True

        return state

    # A group since lot V5d (export / import / templates). The panel is the
    # FALLBACK: `?config` / `?setup` still open it, and on the slash surface it is
    # `/config panel` (a hybrid group cannot also be invoked bare as a slash
    # command). The group's checks do NOT run for its subcommands (see
    # tests/test_hybrid_gating_hygiene.py), so every subcommand carries its own.
    @commands.hybrid_group(name="config", aliases=["setup"], fallback="panel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def config(self, ctx):
        """Open the interactive server settings panel."""

        state = await self._config_state(ctx.guild)
        view = ConfigPanel(self, ctx.author.id, ctx.guild, state)
        view.message = await ctx.send(view=view)

    @config.command(name="export")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.cooldown(1, 30.0, commands.BucketType.guild)
    async def config_export(self, ctx):
        """Download this server's bot configuration as a file."""
        await config_transfer.export_command(self.bot, ctx)

    @config.command(name="import")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(file="A configuration file made by /config export.")
    async def config_import(self, ctx, file: discord.Attachment):
        """Load a configuration file into this server, with a preview (Yasuho+)."""
        await config_transfer.import_command(self.bot, ctx, file)

    @config.group(name="template")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def config_template(self, ctx):
        """Save and apply configuration templates (Yasuho+)."""
        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @config_template.command(name="save")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(name="The template name (replaces a template of the same name).")
    async def config_template_save(self, ctx, *, name: str):
        """Save this server's configuration as a template (Yasuho+)."""
        await config_transfer.template_save_command(self.bot, ctx, name)

    @config_template.command(name="apply")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(name="The template to apply.")
    async def config_template_apply(self, ctx, *, name: str):
        """Apply a saved template, with a preview (Yasuho+)."""
        await config_transfer.template_apply_command(self.bot, ctx, name)

    @config_template.command(name="list")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def config_template_list(self, ctx):
        """List this server's saved configuration templates."""
        await config_transfer.template_list_command(self.bot, ctx)

    @config_template.command(name="delete")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(name="The template to delete.")
    async def config_template_delete(self, ctx, *, name: str):
        """Delete a saved configuration template."""
        await config_transfer.template_delete_command(self.bot, ctx, name)


async def open_config_panel(interaction):
    """Open the ``/config panel`` server-settings panel, ephemerally, for a click.

    The same ``_config_state`` + ``ConfigPanel`` the command builds. Gated here
    on Manage Server (the command's decorator does not run for a button), so no
    caller can forget it. Safe on a fresh or an already deferred interaction.
    """

    guild = interaction.guild
    cog = interaction.client.get_cog("Settings")
    if guild is None or cog is None:
        return await reply(interaction, _("The settings panel is unavailable here right now."))
    if not interaction.user.guild_permissions.manage_guild:
        return await reply(
            interaction, _("You need the Manage Server permission to open the settings panel.")
        )
    if not interaction.response.is_done():
        await defer(interaction, ephemeral=True, thinking=True, surface="config panel")
    state = await cog._config_state(guild)
    view = ConfigPanel(cog, interaction.user.id, guild, state)
    view.message = await interaction.followup.send(view=view, ephemeral=True, wait=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Settings(bot))
