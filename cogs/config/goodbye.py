"""The goodbye message: posted in a channel of its own when a member leaves.

Its config and its text are in arrivals.py; it is set from ``/welcome goodbye`` and the
web dashboard.

LEAVES come from ``on_raw_member_remove``: members are not chunked, so
``on_member_remove`` never fires for most of the people who leave. The person is then a
plain User, without a server nickname.

KICKS AND BANS. Discord announces them exactly like a leave. What tells them apart is a
second event, sent only to a bot allowed to see it: a kick needs View Audit Log, a ban
View Audit Log or Ban Members. Discord does not promise which event comes first, so a
server that skips them waits REMOVAL_GRACE seconds before a goodbye. Without the
permission the goodbye is posted, which is why the default text says no more than that
the person is gone.
"""

import asyncio
import logging

import discord
from discord.ext import commands

from cogs.config import arrivals, welcome
from tools import embed_creator, i18n, settings
from tools.cooldowns import Cooldowns
from tools.i18n import _

log = logging.getLogger(__name__)

REMOVAL_GRACE = 3
# How long a kick or a ban explains a leave.
REMOVAL_WINDOW = 30
_REMOVALS = (discord.AuditLogAction.kick, discord.AuditLogAction.ban)


class GoodbyePanel(welcome.WelcomePanel):
    """The welcome panel's little sister: same controls, fewer of them."""

    placeholder_hint = arrivals.GOODBYE_HINT

    def channel_needs(self):
        return ("embed_links",) if self.config["mode"] == arrivals.MODE_EMBED else ()

    def _build(self):
        config = self.config
        embed_cfg = config["embed"]
        colour = embed_cfg.get("color")
        cid = config["channel_id"]
        container = discord.ui.Container(
            accent_colour=(
                colour if isinstance(colour, int) else welcome.PANEL_ACCENT_DEFAULT
            )
        )
        lines = [
            "### " + _("Goodbye message"),
            _(
                "Posted when a member leaves. It never pings anyone, and it stops "
                "while many members leave at once."
            ),
            "**{status}:** {status_value}   **{channel}:** {channel_value}".format(
                status=_("Status"),
                status_value=_("Enabled") if config["enabled"] else _("Disabled"),
                channel=_("Channel"),
                channel_value=f"<#{cid}>" if cid else _("*Not set.*"),
            ),
        ]
        blind = self._blind_spot() if config["skip_removed"] else None
        if blind:
            lines.append("⚠️ " + blind)
        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                "**" + _("Embed") + "**\n" + embed_creator.summarise(embed_cfg)
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.ActionRow(
                welcome.WelcomeChannelSelect(self, _("Select the goodbye channel..."))
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                welcome.WelcomeModeSelect(
                    self,
                    {
                        arrivals.MODE_EMBED: _("The embed"),
                        arrivals.MODE_TEXT: _(
                            "The embed's description as a plain message, no image"
                        ),
                    },
                )
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                embed_creator.make_edit_select(
                    self, placeholder=_("Edit the goodbye embed...")
                )
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                welcome._EnableButton(self),
                welcome._ToggleButton(self, "skip_removed", _("Skip kicks and bans")),
                welcome._PreviewButton(self),
            )
        )
        container.add_item(
            discord.ui.TextDisplay(
                "-# "
                + _(
                    "Only you can use these controls. Placeholders: {placeholders}"
                ).format(placeholders=self.placeholder_hint)
            )
        )
        self.add_item(container)

    def _blind_spot(self):
        """What Yasuho cannot recognise here for want of a permission, or None."""

        me = self.guild.me
        if me is None or me.guild_permissions.view_audit_log:
            return None
        if me.guild_permissions.ban_members:
            return _("Without View Audit Log, I cannot tell a kick from a leave.")
        return _("Without View Audit Log, I cannot tell a kick or a ban from a leave.")


class Goodbye(welcome.PanelStore, commands.Cog):
    """Post the goodbye message a server set up."""

    def __init__(self, bot):
        super().__init__()
        self.bot = bot
        self.leaves = arrivals.Burst()
        self._removed = Cooldowns(REMOVAL_WINDOW)  # (guild_id, user_id)

    async def get_config(self, guild_id):
        return await arrivals.load_goodbye(self.bot.db_pool, guild_id)

    async def save(self, guild_id, config):
        await settings.set_guild(
            self.bot.db_pool, guild_id, arrivals.KEY_GOODBYE, config
        )

    async def open_panel(self, ctx):
        config = await self.get_config(ctx.guild.id)
        view = GoodbyePanel(self, ctx.guild, ctx.author.id, config)
        view.message = await ctx.send(view=view)

    async def build(self, config, user, guild):
        """The ``send`` keywords of a goodbye, in the server's language."""

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            return arrivals.build_goodbye(config, user, guild)

    async def send_preview(self, interaction, config):
        kwargs = await self.build(config, interaction.user, interaction.guild)
        await interaction.followup.send(**kwargs, ephemeral=True)

    # -- listeners ------------------------------------------------------
    @commands.Cog.listener()
    async def on_member_ban(self, guild, user):
        self._removed.touch((guild.id, user.id))

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry):
        if entry.action in _REMOVALS and entry.target is not None:
            self._removed.touch((entry.guild.id, entry.target.id))

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload):
        user, guild_id = payload.user, payload.guild_id
        if user.bot:
            return
        try:
            self.leaves.record(guild_id)
            # Never greeted, and banned by Yasuho as soon as they join.
            if user.id in self.bot.blacklist:
                return
            config = await self.get_config(guild_id)
            if not config["enabled"] or not config["channel_id"]:
                return
            if config["skip_removed"]:
                await asyncio.sleep(REMOVAL_GRACE)
                if self._removed.is_active((guild_id, user.id)):
                    return
            # A prune or the clean-up of a raid must not fill the channel.
            if self.leaves.active(guild_id):
                return
            guild = self.bot.get_guild(guild_id)
            channel = guild and guild.get_channel(config["channel_id"])
            if not hasattr(channel, "send"):
                return
            await channel.send(**await self.build(config, user, guild))
        except discord.HTTPException as exc:
            log.warning("Goodbye in guild %s not posted (HTTP %s)", guild_id, exc.status)
        except Exception:
            log.exception("Goodbye failed in guild %s", guild_id)


async def setup(bot):
    await bot.add_cog(Goodbye(bot))
