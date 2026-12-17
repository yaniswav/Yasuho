import dataclasses
import logging
import random

import discord
from discord.ext import commands

from . import welcome_card
from cogs.community.leveling import rank_card
from tools import (
    card_themes,
    embed_creator,
    interactions,
    premium,
    premium_upsell,
    rendering,
    settings,
)
from tools.formats import random_colour
from tools.i18n import _
from tools.snowflake import coerce_id
from tools.views import AuthorLayoutView, LocaleLayoutView, LocaleModal

log = logging.getLogger(__name__)

# Hint shown in modals so admins know what they can interpolate. The embed
# editing (modals, edit select, render, colour parsing, summary) all comes from
# tools.embed_creator now; welcome only owns its token vocabulary and the
# non-embed controls below.
PLACEHOLDER_HINT = "{mention} {user} {server} {count} {membercount}"
ASSET_HINT = "https://... or {avatar}"

# Fallback/accent colour for the panel and its GIF sub-panel when the
# configured welcome embed carries no colour of its own (Discord blurple).
PANEL_ACCENT_DEFAULT = 0x5865F2


def _default_config():
    """A fresh, fully-populated welcome config blob (no shared references)."""

    return {
        "channel_id": None,
        "enabled": False,
        "ping": True,
        "card": True,
        "gifs": [],
        "random_gif": False,
        # Yasuho+ card extras (None = the stock card). Kept when premium lapses.
        "card_greeting": None,
        "card_subtitle": None,
        "card_color": None,
        "embed": {
            "title": "Welcome {user}!",
            "description": "Welcome to {server}, {mention}! You are member #{count}.",
            "color": 0x5865F2,
            "author": {"name": "", "icon": ""},
            "footer": {"text": "", "icon": ""},
            "thumbnail": "{avatar}",
            "image": "",
            "fields": [],
        },
    }


def _clean_line(value):
    """A stored custom card line, clamped, or None (dashboard input is untrusted)."""

    if not isinstance(value, str):
        return None
    return " ".join(value.split())[: welcome_card.MAX_LINE_LENGTH] or None


def _clean_colour(value):
    """A stored text colour normalised to "#RRGGBB", or None."""

    try:
        accent = rank_card.validate_accent(value)
    except rank_card.InvalidAccent:
        return None
    return None if accent is None else "#{:06X}".format(accent)


def _merge_defaults(blob):
    """Return a fresh config merged over the defaults (fills missing keys).

    Every nested container is rebuilt so the result never aliases the settings
    cache; the panel can mutate it freely and persist with one set_guild call.
    The "embed" sub-blob is normalised by embed_creator.merge_embed, the shared
    spine for every embed-builder cog.
    """

    config = _default_config()
    if not isinstance(blob, dict):
        return config

    for key in ("channel_id", "enabled", "ping", "card", "random_gif"):
        if key in blob:
            config[key] = blob[key]
    # The dashboard (Node) serialises snowflakes as STRINGS, and
    # ``guild.get_channel("123")`` silently returns None - so the greeting would
    # just never send. Coerce at this single read seam (every reader goes
    # through get_config -> _merge_defaults).
    config["channel_id"] = coerce_id(config.get("channel_id"))
    config["gifs"] = list(blob.get("gifs") or [])
    config["card_greeting"] = _clean_line(blob.get("card_greeting"))
    config["card_subtitle"] = _clean_line(blob.get("card_subtitle"))
    config["card_color"] = _clean_colour(blob.get("card_color"))
    config["embed"] = embed_creator.merge_embed(blob.get("embed"))
    return config


# ----------------------------------------------------------------------
# GIF pool modal (welcome-specific; the embed modals come from embed_creator)
# ----------------------------------------------------------------------
class AddGifModal(LocaleModal):
    """Add a single GIF/image URL to the random pool."""

    def __init__(self, manage_view):
        super().__init__(title=_("Add a GIF"))
        self.manage_view = manage_view
        self.url_field = discord.ui.TextInput(
            label=_("GIF or image URL"),
            required=True,
            max_length=1024,
            placeholder="https://...",
        )
        self.add_item(self.url_field)

    async def on_submit(self, interaction):
        try:
            url = self.url_field.value.strip()
            if not embed_creator.is_url(url):
                return await interaction.response.send_message(
                    _("That doesn't look like a valid URL."), ephemeral=True
                )
            gifs = self.manage_view.config.setdefault("gifs", [])
            gifs.append(url)
            await self.manage_view.cog.save(
                self.manage_view.guild.id, self.manage_view.config
            )
            await self.manage_view.refresh(interaction)
        except Exception:
            log.exception("Welcome add-GIF modal failed")
            await embed_creator.notify_failure(interaction, _("Something went wrong."))


class CardModal(LocaleModal):
    """Yasuho+: the custom greeting, subtitle and text colour of the card."""

    def __init__(self, panel):
        super().__init__(title=_("Customize card"))
        self.panel = panel
        config = panel.config
        hint = "{user} {server} {count}"
        self.greeting_field = discord.ui.TextInput(
            label=_("Greeting (empty = default)"),
            placeholder=hint,
            default=config.get("card_greeting"),
            required=False,
            max_length=welcome_card.MAX_LINE_LENGTH,
        )
        self.subtitle_field = discord.ui.TextInput(
            label=_("Subtitle (empty = default)"),
            placeholder=hint,
            default=config.get("card_subtitle"),
            required=False,
            max_length=welcome_card.MAX_LINE_LENGTH,
        )
        self.colour_field = discord.ui.TextInput(
            label=_("Text colour (empty = default)"),
            placeholder="#FFFFFF",
            default=config.get("card_color"),
            required=False,
            max_length=10,
        )
        self.add_item(self.greeting_field)
        self.add_item(self.subtitle_field)
        self.add_item(self.colour_field)

    async def on_submit(self, interaction):
        try:
            raw = (self.colour_field.value or "").strip()
            colour = _clean_colour(raw) if raw else None
            config = self.panel.config
            # The lines are saved even when the colour is refused.
            config["card_greeting"] = _clean_line(self.greeting_field.value)
            config["card_subtitle"] = _clean_line(self.subtitle_field.value)
            if not raw or colour is not None:
                config["card_color"] = colour
            await self.panel.cog.save(self.panel.guild.id, config)
            if raw and colour is None:
                return await interaction.response.send_message(
                    _(
                        "Your lines were saved, but that is not a valid hex "
                        "colour (like #5865F2), so the colour was kept."
                    ),
                    ephemeral=True,
                )
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Welcome card modal failed")
            await embed_creator.notify_failure(interaction, _("Something went wrong."))


# ----------------------------------------------------------------------
# Panel components
# ----------------------------------------------------------------------
class WelcomeChannelSelect(discord.ui.ChannelSelect):
    """Pick the channel welcome messages are sent to."""

    def __init__(self, panel):
        self.panel = panel
        defaults = []
        cid = panel.config.get("channel_id")
        if cid:
            channel = panel.guild.get_channel(cid)
            if channel is not None:
                defaults = [channel]
        super().__init__(
            channel_types=[discord.ChannelType.text],
            placeholder=_("Select the welcome channel..."),
            min_values=1,
            max_values=1,
            default_values=defaults,
        )

    async def callback(self, interaction):
        try:
            self.panel.config["channel_id"] = self.values[0].id
            await self.panel.cog.save(self.panel.guild.id, self.panel.config)
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Welcome channel select failed")
            await self.panel._error(interaction)


class _ToggleButton(discord.ui.Button):
    """A boolean config toggle, green when on and grey when off."""

    def __init__(self, panel, key, label):
        self.panel = panel
        self.key = key
        on = bool(panel.config.get(key))
        super().__init__(
            label=label + ": " + (_("On") if on else _("Off")),
            style=(
                discord.ButtonStyle.success
                if on
                else discord.ButtonStyle.secondary
            ),
        )

    async def callback(self, interaction):
        try:
            self.panel.config[self.key] = not bool(
                self.panel.config.get(self.key)
            )
            await self.panel.cog.save(self.panel.guild.id, self.panel.config)
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Welcome toggle button failed")
            await self.panel._error(interaction)


class _ManageGifsButton(discord.ui.Button):
    def __init__(self, panel):
        self.panel = panel
        super().__init__(label=_("Manage GIFs"), style=discord.ButtonStyle.primary)

    async def callback(self, interaction):
        try:
            view = ManageGifsView(self.panel)
            await interaction.response.send_message(view=view, ephemeral=True)
        except Exception:
            log.exception("Welcome manage-GIFs launch failed")
            await self.panel._error(interaction)


class _PreviewButton(discord.ui.Button):
    def __init__(self, panel):
        self.panel = panel
        super().__init__(label=_("Preview"), style=discord.ButtonStyle.primary)

    async def callback(self, interaction):
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.panel.cog.send_preview(interaction, self.panel.config)
        except Exception:
            log.exception("Welcome preview failed")
            await embed_creator.notify_failure(
                interaction, _("Could not render the preview.")
            )


class _CardButton(discord.ui.Button):
    """Yasuho+: opens the card customisation modal (an upsell otherwise)."""

    def __init__(self, panel):
        self.panel = panel
        super().__init__(
            label=_("Customize card"), style=discord.ButtonStyle.secondary
        )

    async def callback(self, interaction):
        try:
            panel = self.panel
            bot = panel.cog.bot
            if premium.resolve_guild_limits(bot, panel.guild.id).premium_welcome_card:
                return await interaction.response.send_modal(CardModal(panel))
            await interaction.response.defer(ephemeral=True)
            upsell = await premium_upsell.for_guild_refusal(
                bot,
                limit_key="premium_welcome_card",
                guild_id=panel.guild.id,
                person_id=interaction.user.id,
                is_admin=premium_upsell.invoker_is_admin(interaction.user),
                already_top_tier=premium_upsell.is_guild_already_top_tier(
                    bot, panel.guild.id
                ),
                kind="unlock",
            )
            text = _("Card customisation is a Yasuho+ feature.")
            kwargs = {"ephemeral": True}
            if upsell is not None:
                text += "\n" + upsell.line
                view = upsell.view()
                if view is not None:
                    kwargs["view"] = view
            await interaction.followup.send(text, **kwargs)
        except Exception:
            log.exception("Welcome card button failed")
            await self.panel._error(interaction)


class _EnableButton(discord.ui.Button):
    def __init__(self, panel):
        self.panel = panel
        enabled = bool(panel.config.get("enabled"))
        super().__init__(
            label=_("Disable") if enabled else _("Enable"),
            style=(
                discord.ButtonStyle.danger
                if enabled
                else discord.ButtonStyle.success
            ),
        )

    async def callback(self, interaction):
        try:
            self.panel.config["enabled"] = not bool(
                self.panel.config.get("enabled")
            )
            await self.panel.cog.save(self.panel.guild.id, self.panel.config)
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Welcome enable button failed")
            await self.panel._error(interaction)


# ----------------------------------------------------------------------
# Manage-GIFs sub-panel (ephemeral)
# ----------------------------------------------------------------------
class RemoveGifSelect(discord.ui.Select):
    def __init__(self, manage_view):
        self.manage_view = manage_view
        gifs = manage_view.config.get("gifs") or []
        options = []
        for index, url in enumerate(gifs[:25]):
            name = url.rsplit("/", 1)[-1] or url
            options.append(
                discord.SelectOption(
                    label=name[:100] or _("GIF"),
                    value=str(index),
                    description=url[:100],
                )
            )
        super().__init__(
            placeholder=_("Remove a GIF..."),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction):
        try:
            index = int(self.values[0])
            gifs = self.manage_view.config.get("gifs") or []
            if 0 <= index < len(gifs):
                gifs.pop(index)
                self.manage_view.config["gifs"] = gifs
                await self.manage_view.cog.save(
                    self.manage_view.guild.id, self.manage_view.config
                )
            await self.manage_view.refresh(interaction)
        except Exception:
            log.exception("Welcome remove-GIF select failed")
            await embed_creator.notify_failure(interaction, _("Something went wrong."))


class _AddGifButton(discord.ui.Button):
    def __init__(self, manage_view):
        self.manage_view = manage_view
        super().__init__(label=_("Add GIF"), style=discord.ButtonStyle.success)

    async def callback(self, interaction):
        try:
            await interaction.response.send_modal(AddGifModal(self.manage_view))
        except Exception:
            log.exception("Welcome add-GIF launch failed")
            await embed_creator.notify_failure(
                interaction, _("Could not open the form.")
            )


class ManageGifsView(AuthorLayoutView):
    """Small ephemeral Components V2 flow to add/remove GIFs in the random pool."""

    def __init__(self, panel, timeout=180):
        super().__init__(panel.author_id, timeout=timeout)
        self.panel = panel
        self.cog = panel.cog
        self.guild = panel.guild
        self.config = panel.config
        self._build()

    def _build(self):
        gifs = self.config.get("gifs") or []
        container = discord.ui.Container(accent_colour=PANEL_ACCENT_DEFAULT)
        container.add_item(
            discord.ui.TextDisplay(
                "### "
                + _("Manage welcome GIFs")
                + "\n"
                + _(
                    "Add image/GIF URLs to the random pool, or remove one below. "
                    "Turn on **Random GIF** on the main panel to use the pool."
                )
            )
        )
        container.add_item(discord.ui.Separator())
        if gifs:
            lines = [f"{i + 1}. {url}" for i, url in enumerate(gifs[:15])]
            if len(gifs) > 15:
                lines.append(_("...and {count} more").format(count=len(gifs) - 15))
            value = "\n".join(lines)[:1024]
            container.add_item(
                discord.ui.TextDisplay(
                    "**"
                    + _("Pool ({count})").format(count=len(gifs))
                    + "**\n"
                    + value
                )
            )
        else:
            container.add_item(
                discord.ui.TextDisplay(
                    "**"
                    + _("Pool (0)")
                    + "**\n"
                    + _("No GIFs yet. Add one to build the random pool.")
                )
            )
        container.add_item(discord.ui.ActionRow(_AddGifButton(self)))
        if gifs:
            container.add_item(discord.ui.ActionRow(RemoveGifSelect(self)))
        self.add_item(container)

    async def refresh(self, interaction):
        """Re-render this ephemeral view and sync the main panel summary."""

        new = ManageGifsView(self.panel)
        self.stop()
        try:
            if not interaction.response.is_done():
                await interaction.response.edit_message(view=new)
            else:
                await interaction.edit_original_response(view=new)
        except discord.HTTPException:
            pass
        await self.panel.sync_message()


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
        interaction, message, view, surface="welcome panel"
    )


# ----------------------------------------------------------------------
# Main control panel
# ----------------------------------------------------------------------
class WelcomePanel(AuthorLayoutView):
    """Author-restricted welcome control panel (the single entry point).

    A single Components V2 :class:`~discord.ui.Container` whose accent tracks
    the configured welcome embed's own colour (falling back to Discord
    blurple), in the house style established by the AniList feed panel. This
    View is the embed_creator.EmbedEditorHost for the welcome embed: it
    exposes ``embed_config`` (the config["embed"] sub-blob the shared modals
    mutate) and ``on_embed_changed`` (persist + refresh). ``placeholder_hint``
    and ``asset_hint`` feed the shared modals' input placeholders.
    """

    def __init__(self, cog, guild, author_id, config, timeout=180):
        super().__init__(author_id, timeout=timeout)
        self.cog = cog
        self.guild = guild
        self.config = config
        # Read by the embed_creator modals via getattr.
        self.placeholder_hint = PLACEHOLDER_HINT
        self.asset_hint = ASSET_HINT
        self._build()

    # -- embed_creator.EmbedEditorHost contract -------------------------
    @property
    def embed_config(self):
        """The embed sub-blob the shared modals/edit select mutate in place."""

        return self.config["embed"]

    async def on_embed_changed(self, interaction):
        """Persist the config blob and re-render the panel in place.

        Called by the shared embed_creator modals and edit select after they
        mutate embed_config; mirrors the channel/toggle save + refresh flow.
        """

        await self.cog.save(self.guild.id, self.config)
        await self._rerender(interaction)

    def _build(self):
        """(Re)assemble the layout from the current config."""

        config = self.config
        embed_cfg = config.get("embed") or {}
        enabled = bool(config.get("enabled"))
        colour = embed_cfg.get("color")

        container = discord.ui.Container(
            accent_colour=colour if isinstance(colour, int) else PANEL_ACCENT_DEFAULT
        )

        cid = config.get("channel_id")
        channel_value = f"<#{cid}>" if cid else _("*Not set.*")
        status_value = (
            ("\U0001F7E2 " + _("Enabled"))
            if enabled
            else ("\U0001F534 " + _("Disabled"))
        )

        header_lines = [
            "### " + _("Welcome system"),
            _(
                "Design the greeting new members receive. Use the menus below; "
                "every change saves instantly. Hit **Preview** to see it live."
            ),
            "**{status}:** {status_value}   **{channel}:** {channel_value}".format(
                status=_("Status"),
                status_value=status_value,
                channel=_("Channel"),
                channel_value=channel_value,
            ),
            "**{pool}:** {pool_value}".format(
                pool=_("GIF pool"),
                pool_value=_("{count} saved").format(
                    count=len(config.get("gifs") or [])
                ),
            ),
            "**{card}:** {card_value}   **{rgif}:** {rgif_value}   "
            "**{ping}:** {ping_value}".format(
                card=_("Card"),
                card_value=_("On") if config.get("card") else _("Off"),
                rgif=_("Random GIF"),
                rgif_value=_("On") if config.get("random_gif") else _("Off"),
                ping=_("Ping"),
                ping_value=_("On") if config.get("ping") else _("Off"),
            ),
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(header_lines)))

        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                "**" + _("Embed") + "**\n" + embed_creator.summarise(embed_cfg)
            )
        )

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(WelcomeChannelSelect(self)))
        container.add_item(
            discord.ui.ActionRow(
                embed_creator.make_edit_select(
                    self, placeholder=_("Edit the welcome embed...")
                )
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                _ToggleButton(self, "card", _("Card")),
                _ToggleButton(self, "random_gif", _("Random GIF")),
                _ToggleButton(self, "ping", _("Ping")),
                _ManageGifsButton(self),
                _PreviewButton(self),
            )
        )
        container.add_item(
            discord.ui.ActionRow(_EnableButton(self), _CardButton(self))
        )

        container.add_item(
            discord.ui.TextDisplay(
                "-# "
                + _(
                    "Only you can use these controls. Placeholders: {placeholders}"
                ).format(placeholders=PLACEHOLDER_HINT)
            )
        )
        self.add_item(container)

    async def _rerender(self, interaction):
        """Rebuild a fresh panel from current config and show it in place."""

        new = WelcomePanel(self.cog, self.guild, self.author_id, self.config)
        new.message = self.message
        self.stop()
        await _refresh_layout(interaction, self.message, new)

    async def sync_message(self):
        """Re-render the stored panel message (used by the GIF sub-panel)."""

        if self.message is None:
            return
        new = WelcomePanel(self.cog, self.guild, self.author_id, self.config)
        new.message = self.message
        self.stop()
        try:
            await self.message.edit(view=new)
        except discord.HTTPException:
            pass

    async def _error(self, interaction):
        await embed_creator.notify_failure(interaction, _("Something went wrong."))


# ----------------------------------------------------------------------
# Read-only status card
# ----------------------------------------------------------------------
class WelcomeStatusView(LocaleLayoutView):
    """Single-page Components V2 card: the current welcome configuration for a
    guild (read-only, no controls)."""

    def __init__(self, guild, config, *, timeout=180):
        super().__init__(timeout=timeout)
        self.message = None
        self._build(guild, config)

    def _build(self, guild, config):
        embed_cfg = config.get("embed") or {}
        enabled = bool(config.get("enabled"))
        colour = embed_cfg.get("color")

        container = discord.ui.Container(
            accent_colour=colour if isinstance(colour, int) else PANEL_ACCENT_DEFAULT
        )

        cid = config.get("channel_id")
        channel_value = f"<#{cid}>" if cid else _("*Not set.*")
        status_value = (
            ("\U0001F7E2 " + _("Enabled"))
            if enabled
            else ("\U0001F534 " + _("Disabled"))
        )

        container.add_item(
            discord.ui.TextDisplay(
                "## " + _("Welcome | {guild}").format(guild=guild.name)
            )
        )
        container.add_item(discord.ui.Separator())
        header_lines = [
            "**{status}:** {status_value}   **{channel}:** {channel_value}".format(
                status=_("Status"),
                status_value=status_value,
                channel=_("Channel"),
                channel_value=channel_value,
            ),
            "**{card}:** {card_value}   **{rgif}:** {rgif_value}   "
            "**{ping}:** {ping_value}".format(
                card=_("Card"),
                card_value=_("On") if config.get("card") else _("Off"),
                rgif=_("Random GIF"),
                rgif_value=_("On") if config.get("random_gif") else _("Off"),
                ping=_("Ping"),
                ping_value=_("On") if config.get("ping") else _("Off"),
            ),
            "**{pool}:** {pool_value}".format(
                pool=_("GIF pool"),
                pool_value=_("{count} saved").format(
                    count=len(config.get("gifs") or [])
                ),
            ),
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(header_lines)))
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                "**" + _("Embed") + "**\n" + embed_creator.summarise(embed_cfg)
            )
        )
        if not enabled or not cid:
            container.add_item(discord.ui.Separator())
            container.add_item(
                discord.ui.TextDisplay(
                    "-# " + _("Use `/welcome panel` to open the full builder.")
                )
            )
        self.add_item(container)


# ----------------------------------------------------------------------
# Cog
# ----------------------------------------------------------------------
class Welcome(commands.Cog):
    """Greet new members with a configurable embed, card, and GIF pool."""

    def __init__(self, bot):
        self.bot = bot
        # Guilds already confirmed to have no legacy ``welcome`` row, so the
        # lookup below is never repeated for them - same shape as the
        # TemporaryRooms hub index (cogs/config/rooms.py) and the Twitch
        # presence gate (cogs/config/twitch.py): an absent/negative outcome is
        # cached in memory rather than re-probed. Without this, a guild that
        # never had a legacy row pays that fetchrow on every single member
        # join, forever, since no blob ever gets saved to make it terminal.
        # Process-local and re-probed once per restart, which is fine: a
        # legacy table is migration-only and nothing still writes to it.
        self._no_legacy_row = set()

    # -- config storage (single JSONB blob per guild) -------------------
    async def get_config(self, guild_id):
        """Load the welcome blob, migrating the legacy table on first access."""

        pool = self.bot.db_pool
        blob = await settings.get_guild(pool, guild_id, "welcome", None)
        if blob is not None:
            return _merge_defaults(blob)

        # No blob yet: seed it from the legacy ``welcome`` table if present,
        # unless we already confirmed this guild has no legacy row.
        config = _default_config()
        if guild_id in self._no_legacy_row:
            return config

        try:
            row = await pool.fetchrow(
                "SELECT channel_id, message FROM welcome WHERE guild_id = $1;",
                guild_id,
            )
        except Exception:
            log.exception("Welcome legacy lookup failed")
            row = None

        if row is not None:
            config["channel_id"] = row["channel_id"]
            config["enabled"] = True
            if row["message"]:
                config["embed"]["description"] = row["message"]
            await self.save(guild_id, config)
        else:
            self._no_legacy_row.add(guild_id)
        return config

    async def save(self, guild_id, config):
        await settings.set_guild(self.bot.db_pool, guild_id, "welcome", config)

    # -- placeholder + embed building -----------------------------------
    def _substitution(self, member):
        """Build the token resolver passed to embed_creator.render.

        Folds every welcome placeholder ({mention}/{user}/{server}/{count}/
        {membercount}) and the asset token {avatar} into one callable, so the
        text parts and the thumbnail/image URLs all resolve through render's
        single substitute path.
        """

        guild = member.guild if member else None
        count = guild.member_count if guild else None
        count_text = str(count) if count is not None else ""
        avatar = member.display_avatar.url if member else ""
        replacements = {
            "{mention}": member.mention if member else "",
            "{user}": member.display_name if member else "",
            "{server}": guild.name if guild else "",
            "{count}": count_text,
            "{membercount}": count_text,
            "{avatar}": avatar,
        }

        def substitute(text):
            for key, value in replacements.items():
                text = text.replace(key, value)
            return text

        return substitute

    def _compose(self, config, member):
        """Build (content, embed) exactly as a real join would render."""

        substitute = self._substitution(member)
        embed = embed_creator.render(
            config.get("embed") or {}, substitute=substitute
        )
        gifs = config.get("gifs") or []
        if config.get("random_gif") and gifs:
            embed.set_image(url=random.choice(gifs))

        if not embed_creator.embed_has_content(embed):
            embed.description = substitute(_("Welcome {mention}!"))

        content = member.mention if config.get("ping") else None
        return content, embed

    # -- welcome card ---------------------------------------------------
    async def render_welcome_card(self, member, config=None):
        """Render a welcome card for a joining member.

        Returns a BytesIO PNG. All Pillow work runs in an executor so the join
        event loop is never blocked. The caller wraps this in try/except and
        falls back to a text-only welcome on any failure.
        """

        # Pull the avatar bytes off the loop before handing PIL the raw data,
        # then delegate the pure Pillow rendering to cogs.config.welcome_card.
        avatar_bytes = await member.display_avatar.replace(size=128).read()
        display_name = member.display_name
        member_count = member.guild.member_count or 0
        colour = random_colour()
        bg_rgb = ((colour >> 16) & 0xFF, (colour >> 8) & 0xFF, colour & 0xFF)
        theme = await card_themes.for_guild(self.bot, member.guild.id)
        style = theme.welcome
        background = greeting = subtitle = None

        # Yasuho+ extras. A lapsed guild just draws the free card; its stored
        # values are never touched and apply again when premium returns.
        guild = member.guild
        if premium.resolve_guild_limits(self.bot, guild.id).premium_welcome_card:
            if config is None:
                config = await self.get_config(guild.id)
            if config.get("card_color"):
                rgb = rank_card.accent_to_rgb(int(config["card_color"][1:], 16))
                style = dataclasses.replace(style, text=rgb, ring=rgb)
            args = (display_name, guild.name, member_count)
            greeting = welcome_card.fill_template(
                config.get("card_greeting"), *args
            )
            subtitle = welcome_card.fill_template(
                config.get("card_subtitle"), *args
            )
            # One PK lookup per premium render (per join, low rate), never cached.
            try:
                background = await rank_card.fetch_background(
                    self.bot.db_pool, guild.id
                )
            except Exception:
                log.warning("Welcome card background read failed", exc_info=True)

        return await rendering.run_image_job(
            self.bot,
            welcome_card.render_card,
            avatar_bytes,
            display_name,
            member_count,
            bg_rgb,
            style,
            background,
            greeting,
            subtitle,
        )

    async def _render_card_file(self, member, config=None):
        try:
            buf = await self.render_welcome_card(member, config)
            return discord.File(buf, filename="welcome.png")
        except Exception:
            log.exception("Failed to render welcome card")
            return None

    async def send_preview(self, interaction, config):
        """Render the welcome exactly as a real join would, shown to the admin."""

        member = interaction.user
        content, embed = self._compose(config, member)
        file = (
            await self._render_card_file(member, config)
            if config.get("card")
            else None
        )
        kwargs = {"embed": embed, "ephemeral": True}
        if content:
            kwargs["content"] = content
        if file is not None:
            kwargs["file"] = file
        await interaction.followup.send(**kwargs)

    # -- commands -------------------------------------------------------
    @commands.hybrid_group(name="welcome", fallback="panel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def welcome(self, ctx):
        """Open the welcome control panel."""

        if ctx.invoked_subcommand is not None:
            return

        config = await self.get_config(ctx.guild.id)
        view = WelcomePanel(self, ctx.guild, ctx.author.id, config)
        view.message = await ctx.send(view=view)

    @welcome.command(name="set")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        channel="Where to post the welcome message.",
        message="The message text (supports {mention} {user} {server} {count} {membercount}).",
    )
    async def welcome_set(self, ctx, channel: discord.TextChannel, *, message: str):
        """Set the welcome channel and message (a simple fallback).

        Placeholders: {mention}, {user}, {server}, {count}, {membercount}.
        """

        config = await self.get_config(ctx.guild.id)
        config["channel_id"] = channel.id
        config["enabled"] = True
        config["embed"]["description"] = message
        await self.save(ctx.guild.id, config)

        embed = discord.Embed(title=_("Welcome message"), colour=random_colour())
        embed.add_field(name=_("Channel"), value=channel.mention, inline=False)
        embed.add_field(
            name=_("Message"),
            value=(message if len(message) <= 1024 else message[:1021] + "..."),
            inline=False,
        )
        embed.set_footer(text=_("Use /welcome panel to open the full builder."))
        await ctx.send(embed=embed)

    @welcome.command(name="disable")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def welcome_disable(self, ctx):
        """Disable the welcome message for your guild."""

        config = await self.get_config(ctx.guild.id)
        config["enabled"] = False
        await self.save(ctx.guild.id, config)

        embed = discord.Embed(title=_("Welcome message"), colour=random_colour())
        embed.add_field(
            name=_("Disabled"),
            value=_("Welcome messages have been turned off."),
            inline=False,
        )
        await ctx.send(embed=embed)

    @welcome.command(name="status")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def welcome_status(self, ctx):
        """Show the current welcome configuration."""

        config = await self.get_config(ctx.guild.id)
        view = WelcomeStatusView(ctx.guild, config)
        view.message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    @welcome.command(name="test")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def welcome_test(self, ctx):
        """Simulate a join for yourself to preview the welcome."""

        config = await self.get_config(ctx.guild.id)

        # SLOW WORK past this point when the card is on: _render_card_file
        # downloads the avatar and hands a Pillow decode + encode to
        # rendering.run_image_job, which runs in the executor BEHIND a shared
        # image semaphore - so the wait is not just the render, it is the queue
        # in front of it. Every other card surface in the bot already defers for
        # exactly this (/rank, /rankcard, `levelconfig card background`); this
        # preview was the one that did not. The defer is public because the
        # answer is: this posts the greeting in the channel, as a real join
        # would. On the PREFIX path ctx.defer() is a documented no-op, so
        # ctx.typing() covers both - a real typing indicator there, an
        # already-answered defer on the slash side.
        await ctx.defer()
        async with ctx.typing():
            content, embed = self._compose(config, ctx.author)
            file = (
                await self._render_card_file(ctx.author, config)
                if config.get("card")
                else None
            )
            kwargs = {"embed": embed}
            if content:
                kwargs["content"] = content
            if file is not None:
                kwargs["file"] = file
            await ctx.send(**kwargs)

    # -- join listener --------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        try:
            if member.bot:
                return
            if member.id in self.bot.blacklist:
                return

            config = await self.get_config(member.guild.id)
            if not config.get("enabled"):
                return
            channel_id = config.get("channel_id")
            if not channel_id:
                return
            channel = member.guild.get_channel(channel_id)
            if channel is None:
                return

            content, embed = self._compose(config, member)
            file = (
                await self._render_card_file(member, config)
                if config.get("card")
                else None
            )
            kwargs = {"embed": embed}
            if content:
                kwargs["content"] = content
            if file is not None:
                kwargs["file"] = file
            await channel.send(**kwargs)
        except Exception:
            log.exception("Welcome on_member_join failed")
            # A join must never break: fall back to a minimal text welcome.
            try:
                config = await self.get_config(member.guild.id)
                channel = member.guild.get_channel(config.get("channel_id"))
                if channel is not None:
                    await channel.send(
                        _("Welcome {member}!").format(member=member.mention)
                    )
            except Exception:
                log.exception("Welcome fallback send failed")


async def setup(bot):
    await bot.add_cog(Welcome(bot))
