import asyncio
import copy
import dataclasses
import logging
import random
import time
import typing

import discord
from discord.ext import commands

from . import arrivals, welcome_card
from cogs.community.leveling import rank_card
from tools import (
    card_fonts,
    card_themes,
    channel_access,
    embed_creator,
    i18n,
    interactions,
    premium,
    premium_upsell,
    rendering,
    settings,
)
from tools.formats import public_echo, random_colour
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

# What a greeting is made of (the "mode" key, also written by the web dashboard):
# "embed" - the embed, plus the card image when "card" is on; "text" - the embed's
# description as a plain message; "card" - the card image alone.
MODE_EMBED = arrivals.MODE_EMBED
MODE_TEXT = arrivals.MODE_TEXT
MODE_CARD = "card"
MODES = (MODE_EMBED, MODE_TEXT, MODE_CARD)

# Discord's limit on a message's text (an embed description allows 4096).
MAX_CONTENT = arrivals.MAX_CONTENT

# The welcome DM goes out DM_DELAY seconds after the join, long enough for a burst to
# show itself, and one DM at a time for the whole bot, DM_INTERVAL seconds apart. When
# DM_BACKLOG members are already waiting, a new one gets none: it would come too late.
DM_DELAY = 5
DM_INTERVAL = 2
DM_BACKLOG = 30
# Discord's error code for "you are opening direct messages too fast", and how long no
# welcome DM is tried after it.
OPENING_DMS_TOO_FAST = 40003
DM_BACKOFF = 600


def _default_config():
    """A fresh, fully-populated welcome config blob (no shared references).

    Its texts are in the active language: read it through ``Welcome.get_config``, which
    sets the server's. The first save stores them, and they no longer change after that.
    """

    return {
        "channel_id": None,
        "enabled": False,
        "mode": MODE_EMBED,
        "ping": True,
        "card": True,
        "gifs": [],
        "random_gif": False,
        # Yasuho+ card extras (None = the stock card). Kept when premium lapses.
        "card_greeting": None,
        "card_subtitle": None,
        "card_color": None,
        "embed": {
            "title": _("Welcome {user}!"),
            "description": _(
                "Welcome to {server}, {mention}! You are member #{count}."
            ),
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


def wants_card(config):
    """Whether a greeting sent with ``config`` carries the card image."""

    mode = config.get("mode")
    return mode == MODE_CARD or (mode != MODE_TEXT and bool(config.get("card")))


def _mode_label(mode):
    return {
        MODE_TEXT: _("Text only"),
        MODE_CARD: _("Card only"),
    }.get(mode) or _("Embed")


def _apply_changes(base, mine, fresh):
    """``fresh`` with what changed between ``base`` and ``mine`` applied to it.

    Dicts are taken key by key and lists by the items added and removed, so two
    people editing different things both keep their work. A single value both of
    them changed goes to ``mine``. Pure.
    """

    if mine == base:
        return fresh
    if fresh == base:
        return mine
    if all(isinstance(side, dict) for side in (base, mine, fresh)):
        changed = [key for key in mine if key not in base or mine[key] != base[key]]
        return {
            **fresh,
            **{
                key: _apply_changes(base.get(key), mine[key], fresh.get(key))
                for key in changed
            },
        }
    if all(isinstance(side, list) for side in (base, mine, fresh)):
        merged, added, removed = list(fresh), [], list(base)
        for item in mine:
            if item in removed:
                removed.remove(item)
            else:
                added.append(item)
        for item in removed:
            if item in merged:
                merged.remove(item)
        return merged + added
    return mine


def _merge_defaults(blob):
    """Return a fresh config merged over the defaults (fills missing keys).

    Every nested container is rebuilt so the result never aliases the settings
    cache; the panel can mutate it freely. Keys nobody here knows are kept
    (:func:`arrivals.keep_unknown`). The "embed" sub-blob is normalised by
    embed_creator.merge_embed, the shared spine for every embed-builder cog.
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
    if blob.get("mode") in MODES:
        config["mode"] = blob["mode"]
    config["gifs"] = list(blob.get("gifs") or [])
    config["card_greeting"] = _clean_line(blob.get("card_greeting"))
    config["card_subtitle"] = _clean_line(blob.get("card_subtitle"))
    config["card_color"] = _clean_colour(blob.get("card_color"))
    if isinstance(blob.get("embed"), dict):
        config["embed"] = embed_creator.merge_embed(blob["embed"])
    return arrivals.keep_unknown(blob, config)


# ----------------------------------------------------------------------
# GIF pool modal (welcome-specific; the embed modals come from embed_creator)
# ----------------------------------------------------------------------
class AddGifModal(LocaleModal):
    """Add a single GIF/image URL to the random pool."""

    needs = "manage_guild"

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
            await self.manage_view.panel.save()
            await self.manage_view.refresh(interaction)
        except Exception:
            log.exception("Welcome add-GIF modal failed")
            await embed_creator.notify_failure(interaction, _("Something went wrong."))


class CardModal(LocaleModal):
    """Yasuho+: the custom greeting, subtitle and text colour of the card."""

    needs = "manage_guild"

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
            await self.panel.save()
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
    """Pick the channel welcome (or goodbye) messages are sent to."""

    def __init__(self, panel, placeholder=None):
        self.panel = panel
        defaults = []
        cid = panel.config.get("channel_id")
        if cid:
            channel = panel.guild.get_channel(cid)
            if channel is not None:
                defaults = [channel]
        super().__init__(
            channel_types=[discord.ChannelType.text],
            placeholder=placeholder or _("Select the welcome channel..."),
            min_values=1,
            max_values=1,
            default_values=defaults,
        )

    async def callback(self, interaction):
        try:
            problem = channel_access.refusal(
                self.panel.guild, self.values[0].id, *self.panel.channel_needs(),
                actor=interaction.user,
            )
            if problem:
                return await interactions.reply(interaction, problem)
            self.panel.config["channel_id"] = self.values[0].id
            await self.panel.save()
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Welcome channel select failed")
            await self.panel._error(interaction)


class WelcomeModeSelect(discord.ui.Select):
    """Pick what the greeting is made of: the embed, plain text or the card.

    The goodbye panel offers its own modes: ``descriptions``, by mode.
    """

    def __init__(self, panel, descriptions=None):
        self.panel = panel
        placeholder = _("Message style") if descriptions else _("Greeting style")
        descriptions = descriptions or {
            MODE_EMBED: _("The embed, with the card image when Card is on"),
            MODE_TEXT: _("The embed's description as a plain message, no image"),
            MODE_CARD: _("The card image on its own"),
        }
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=_mode_label(mode),
                    value=mode,
                    description=descriptions[mode],
                    default=mode == panel.config.get("mode"),
                )
                for mode in descriptions
            ],
        )

    async def callback(self, interaction):
        try:
            self.panel.config["mode"] = self.values[0]
            await self.panel.save()
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Welcome mode select failed")
            await self.panel._error(interaction)


class _ToggleButton(discord.ui.Button):
    """A boolean config toggle, green when on and grey when off."""

    def __init__(self, panel, key, label, *, disabled=False):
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
            disabled=disabled,
        )

    async def callback(self, interaction):
        try:
            self.panel.config[self.key] = not bool(
                self.panel.config.get(self.key)
            )
            await self.panel.save()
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
            enabled = bool(self.panel.config.get("enabled"))
            problem = not enabled and channel_access.stored_refusal(
                self.panel.guild, self.panel.config.get("channel_id"), interaction.user
            )
            if problem:
                return await interactions.reply(interaction, problem)
            self.panel.config["enabled"] = not enabled
            await self.panel.save()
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
        # The pool as listed here: a save can bring in GIFs added from the web
        # dashboard, so the choice is resolved against this list, not the live one.
        self.shown = list((manage_view.config.get("gifs") or [])[:25])
        options = []
        for index, url in enumerate(self.shown):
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
            url = self.shown[int(self.values[0])]
            gifs = self.manage_view.config.get("gifs") or []
            if url in gifs:
                gifs.remove(url)
                await self.manage_view.panel.save()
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

    needs = "manage_guild"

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

    needs = "manage_guild"

    # Read by the embed_creator modals via getattr.
    placeholder_hint = PLACEHOLDER_HINT
    asset_hint = ASSET_HINT

    def __init__(self, cog, guild, author_id, config, timeout=180, *, base=None):
        super().__init__(author_id, timeout=timeout)
        self.cog = cog
        self.guild = guild
        self.config = config
        # The config as last read or saved: what differs from it is this panel's own
        # change. Like ``config``, the same dict follows every rebuilt panel.
        self.base = copy.deepcopy(config) if base is None else base
        self._build()

    def channel_needs(self):
        """Permissions a message needs besides writing: a refused welcome embed is
        sent again as plain text."""
        return ()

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

        await self.save()
        await self._rerender(interaction)

    async def save(self):
        """Save this panel's changes over whatever is stored now."""

        await self.cog.save_changes(self.guild.id, self.base, self.config)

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
            "**{style}:** {style_value}".format(
                style=_("Greeting style"),
                style_value=_mode_label(config.get("mode")),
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
        container.add_item(discord.ui.ActionRow(WelcomeModeSelect(self)))
        container.add_item(
            discord.ui.ActionRow(
                embed_creator.make_edit_select(
                    self, placeholder=_("Edit the welcome embed...")
                )
            )
        )
        # Neither choice changes anything outside the embed style.
        unused = config.get("mode") != MODE_EMBED
        container.add_item(
            discord.ui.ActionRow(
                _ToggleButton(self, "card", _("Card"), disabled=unused),
                _ToggleButton(self, "random_gif", _("Random GIF"), disabled=unused),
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
                + "\n-# "
                + _("See also: {commands}").format(
                    commands="`/welcome goodbye`, `/welcome dm`, `/welcome burst`"
                )
            )
        )
        self.add_item(container)

    async def _rerender(self, interaction):
        """Rebuild a fresh panel from current config and show it in place."""

        new = type(self)(
            self.cog, self.guild, self.author_id, self.config, base=self.base
        )
        new.message = self.message
        self.stop()
        await _refresh_layout(interaction, self.message, new)

    async def sync_message(self):
        """Re-render the stored panel message (used by the GIF sub-panel)."""

        if self.message is None:
            return
        new = type(self)(
            self.cog, self.guild, self.author_id, self.config, base=self.base
        )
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

    def __init__(self, guild, config, *, goodbye=None, dm=False, burst_pause=False, timeout=180):
        super().__init__(timeout=timeout)
        self.message = None
        self._build(guild, config, goodbye or {}, dm, burst_pause)

    def _build(self, guild, config, goodbye, dm, burst_pause):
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
            "**{style}:** {style_value}".format(
                style=_("Greeting style"),
                style_value=_mode_label(config.get("mode")),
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
        goodbye_value = _("Off")
        if goodbye.get("enabled"):
            goodbye_cid = goodbye.get("channel_id")
            goodbye_value = f"<#{goodbye_cid}>" if goodbye_cid else _("*Not set.*")
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                "**{goodbye}:** {goodbye_value}\n"
                "**{dm}:** {dm_value}   **{burst}:** {burst_value}".format(
                    goodbye=_("Goodbye message"),
                    goodbye_value=goodbye_value,
                    dm=_("Welcome DM"),
                    dm_value=_("On") if dm else _("Off"),
                    burst=_("Pause during a burst of joins"),
                    burst_value=_("On") if burst_pause else _("Off"),
                )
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
class PanelStore:
    """The save of a panel's config, for a cog with ``get_config`` and ``save``."""

    def __init__(self):
        # guild_id -> asyncio.Lock: one read-merge-write at a time per guild.
        self._save_locks = {}

    async def save_changes(self, guild_id, base, config):
        """Save what changed from ``base`` to ``config`` over the stored blob.

        The row is read again first, past the cache: a panel stays open for minutes,
        and the web dashboard may have saved in the meantime. Both dicts are updated
        in place to what is now stored.
        """

        async with self._save_locks.setdefault(guild_id, asyncio.Lock()):
            mine = copy.deepcopy(config)
            settings.invalidate_guild(guild_id)
            merged = _apply_changes(base, mine, await self.get_config(guild_id))
            fields = merged["embed"]["fields"]
            merged["embed"]["fields"] = fields[: embed_creator.LIMIT_FIELDS]
            await self.save(guild_id, merged)
            # Another control of the panel may have changed ``config`` meanwhile: its
            # change stays, for its own save.
            current = _apply_changes(mine, copy.deepcopy(config), copy.deepcopy(merged))
            base.clear()
            base.update(copy.deepcopy(merged))
            config.clear()
            config.update(current)


class Welcome(PanelStore, commands.Cog):
    """Greet new members with a configurable embed, card, and GIF pool."""

    def __init__(self, bot):
        super().__init__()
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
        self.joins = arrivals.Burst()
        self._dm_turn = asyncio.Lock()
        self._dm_waiting = 0
        self._dm_paused_until = 0

    # -- config storage (single JSONB blob per guild) -------------------
    async def get_config(self, guild_id):
        """Load the welcome blob, migrating the legacy table on first access."""

        pool = self.bot.db_pool
        blob = await settings.get_guild(pool, guild_id, "welcome", None)
        guild = self.bot.get_guild(guild_id)
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            config = _merge_defaults(blob)
        if blob is not None:
            return config

        # No blob yet: seed it from the legacy ``welcome`` table if present,
        # unless we already confirmed this guild has no legacy row.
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

    async def _setting(self, guild_id, key):
        """Whether one of the on/off keys of arrivals.py is on."""

        return await settings.get_guild(self.bot.db_pool, guild_id, key, None) is True

    # -- placeholder + embed building -----------------------------------
    def _substitution(self, member, *, markdown=True):
        """Build the token resolver of a greeting or a welcome DM.

        Folds every welcome placeholder ({mention}/{user}/{server}/{count}/
        {membercount}) and the asset token {avatar} into one callable, so the
        text parts and the thumbnail/image URLs all resolve through render.

        A display name is chosen by the member, in a message the bot signs, so it is
        made inert. ``markdown=False`` leaves it as is, for the parts of an embed that
        would show the backslashes.
        """

        guild = member.guild if member else None
        name = member.display_name if member else ""
        count = guild.member_count if guild else None
        count_text = str(count) if count is not None else ""
        avatar = member.display_avatar.url if member else ""
        return arrivals.substitution(
            {
                "{mention}": member.mention if member else "",
                "{user}": public_echo(name, links=False) if markdown else name,
                "{server}": guild.name if guild else "",
                "{count}": count_text,
                "{membercount}": count_text,
                "{avatar}": avatar,
            }
        )

    def _compose(self, config, member):
        """Build the (content, embed) of a greeting; either can be None."""

        substitute = self._substitution(member)
        embed_cfg = config.get("embed") or {}
        ping = bool(config.get("ping"))
        content = member.mention if ping else None
        mode = config.get("mode")
        if mode == MODE_CARD:
            return content, None
        if mode == MODE_TEXT:
            text = substitute(embed_cfg.get("description") or "").strip()
            text = (text or substitute(_("Welcome {mention}!")))[:MAX_CONTENT]
            if ping and member.mention not in text:
                text = f"{member.mention} {text}"[:MAX_CONTENT]
            return text, None

        embed = embed_creator.render(
            embed_cfg,
            substitute=self._substitution(member, markdown=False),
            markdown_substitute=substitute,
        )
        gifs = config.get("gifs") or []
        if config.get("random_gif") and gifs:
            embed.set_image(url=random.choice(gifs))

        if not embed_creator.embed_has_content(embed):
            embed.description = substitute(_("Welcome {mention}!"))
        return content, embed

    async def build_greeting(self, config, member):
        """The ``send`` keywords of the greeting ``member`` gets under ``config``.

        The one builder behind a real join, both previews and the dashboard's test, so
        what an admin is shown is what gets posted. A card that cannot be drawn is
        logged and left out (no "file" key while :func:`wants_card` says there should
        be one); a card-only greeting then falls back to a line of text.
        """

        language = await i18n.resolve_guild_locale(self.bot, member.guild)
        with i18n.locale(language):
            content, embed = self._compose(config, member)
        file = (
            await self._render_card_file(member, config)
            if wants_card(config)
            else None
        )
        if embed is None and file is None and config.get("mode") == MODE_CARD:
            with i18n.locale(language):
                content = self._substitution(member)(_("Welcome {mention}!"))
        kwargs = {
            # The text style posts the admin's own words as content, where a role or
            # @everyone mention would ping: only the member ever can.
            "allowed_mentions": discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=[member] if config.get("ping") else False,
            )
        }
        if content:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if file is not None:
            kwargs["file"] = file
        return kwargs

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
        display_name = card_fonts.name_of(member, welcome_card.FONT_PATH)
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

        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            stock = (_("Welcome {member}!"), _("Member #{count}"))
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
            stock,
        )

    async def _render_card_file(self, member, config=None):
        try:
            buf = await self.render_welcome_card(member, config)
            # What the picture says, for screen readers.
            with i18n.locale(await i18n.resolve_guild_locale(self.bot, member.guild)):
                text = _("Welcome {member}!").format(member=member.display_name)
            return discord.File(buf, filename="welcome.png", description=text)
        except Exception:
            log.exception("Failed to render welcome card")
            return None

    async def send_preview(self, interaction, config):
        """Render the welcome exactly as a real join would, shown to the admin."""

        kwargs = await self.build_greeting(config, interaction.user)
        await interaction.followup.send(**kwargs, ephemeral=True)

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
        """Set the welcome channel and message.

        Placeholders: {mention}, {user}, {server}, {count}, {membercount}.
        """

        problem = channel_access.refusal(ctx.guild, channel, actor=ctx.author)
        if problem:
            return await ctx.send(problem, ephemeral=True)
        config = await self.get_config(ctx.guild.id)
        base = copy.deepcopy(config)
        config["channel_id"] = channel.id
        config["enabled"] = True
        config["embed"]["description"] = message
        # A card-only greeting would never show the message just set.
        if config["mode"] == MODE_CARD:
            config["mode"] = MODE_EMBED
        await self.save_changes(ctx.guild.id, base, config)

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
        """Turn off the welcome message."""

        config = await self.get_config(ctx.guild.id)
        base = copy.deepcopy(config)
        config["enabled"] = False
        await self.save_changes(ctx.guild.id, base, config)

        embed = discord.Embed(title=_("Welcome message"), colour=random_colour())
        text = _("Welcome messages have been turned off.")
        if await self._setting(ctx.guild.id, arrivals.KEY_DM):  # its own switch
            text += "\n" + _(
                "New members still get the welcome DM. To turn it off, use "
                "`/welcome dm` with `enabled` set to False."
            )
        embed.add_field(name=_("Disabled"), value=text, inline=False)
        await ctx.send(embed=embed)

    @welcome.command(name="status")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def welcome_status(self, ctx):
        """Show the current welcome configuration."""

        config = await self.get_config(ctx.guild.id)
        view = WelcomeStatusView(
            ctx.guild,
            config,
            goodbye=await arrivals.load_goodbye(self.bot, ctx.guild.id),
            dm=await self._setting(ctx.guild.id, arrivals.KEY_DM),
            burst_pause=await self._setting(ctx.guild.id, arrivals.KEY_BURST_PAUSE),
        )
        view.message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    @welcome.command(name="test")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def welcome_test(self, ctx):
        """Simulate a join for yourself to preview the welcome."""

        config = await self.get_config(ctx.guild.id)

        # SLOW WORK past this point when a card is sent: _render_card_file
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
            await ctx.send(**await self.build_greeting(config, ctx.author))

    @welcome.command(name="goodbye")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def welcome_goodbye(self, ctx):
        """Open the goodbye panel: the message posted when a member leaves."""

        await self.bot.get_cog("Goodbye").open_panel(ctx)

    @welcome.command(name="dm")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        enabled="Send new members a direct message. Leave both empty to see the current one.",
        message="The message text (supports {mention} {user} {server} {count} {membercount}).",
    )
    async def welcome_dm(
        self,
        ctx,
        enabled: typing.Optional[bool] = None,
        *,
        message: commands.Range[str, 1, arrivals.DM_MAX_LENGTH] = None,
    ):
        """Show or set the direct message new members receive.

        Placeholders: {mention}, {user}, {server}, {count}, {membercount}.
        """

        pool, guild_id = self.bot.db_pool, ctx.guild.id
        if message is not None:
            await settings.set_guild(
                pool, guild_id, arrivals.KEY_DM_MESSAGE, arrivals.clean_dm(message)
            )
        if enabled is not None:
            await settings.set_guild(pool, guild_id, arrivals.KEY_DM, enabled)

        on = await self._setting(guild_id, arrivals.KEY_DM)
        embed = discord.Embed(
            title=_("Welcome DM"),
            description=await self.render_dm(ctx.author),
            colour=random_colour(),
        )
        embed.add_field(name=_("Status"), value=_("On") if on else _("Off"), inline=False)
        embed.set_footer(
            text=_(
                "Shown with you as the new member. Members with closed DMs do not "
                "receive it, and none is sent during a burst of joins."
            )
        )
        await ctx.send(embed=embed, ephemeral=True)

    @welcome.command(name="burst")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        enabled="Pause welcome messages during a burst. Leave empty to see the setting."
    )
    async def welcome_burst(self, ctx, enabled: bool = None):
        """Pause welcome messages while many members join at once."""

        guild_id = ctx.guild.id
        if enabled is not None:
            await settings.set_guild(
                self.bot.db_pool, guild_id, arrivals.KEY_BURST_PAUSE, enabled
            )
        on = await self._setting(guild_id, arrivals.KEY_BURST_PAUSE)
        embed = discord.Embed(
            title=_("Pause during a burst of joins"),
            description=_(
                "When on, no welcome message is posted while {count} or more members "
                "join within {seconds} seconds. The auto-roles are not affected, and the "
                "welcome DM always stops during a burst."
            ).format(count=arrivals.BURST_SIZE, seconds=arrivals.BURST_SECONDS),
            colour=random_colour(),
        )
        embed.add_field(name=_("Status"), value=_("On") if on else _("Off"), inline=False)
        await ctx.send(embed=embed, ephemeral=True)

    # -- join listener --------------------------------------------------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        try:
            if member.bot:
                return
            burst = self.joins.record(member.guild.id)
            if member.id in self.bot.blacklist:
                return

            config = await self.get_config(member.guild.id)
            if not config.get("enabled"):
                return
            if burst and await self._setting(member.guild.id, arrivals.KEY_BURST_PAUSE):
                return
            channel_id = config.get("channel_id")
            if not channel_id:
                return
            channel = member.guild.get_channel(channel_id)
            if channel is None:
                return

            await channel.send(**await self.build_greeting(config, member))
        except Exception:
            log.exception("Welcome on_member_join failed")
            # A join must never break: fall back to a minimal text welcome.
            try:
                config = await self.get_config(member.guild.id)
                channel = member.guild.get_channel(config.get("channel_id"))
                if channel is not None:
                    with i18n.locale(await i18n.resolve_guild_locale(self.bot, member.guild)):
                        text = _("Welcome {member}!").format(member=member.mention)
                    await channel.send(text)
            except Exception:
                log.exception("Welcome fallback send failed")

    # Its own listener: a greeting that fails must not cost the DM, nor the reverse.
    @commands.Cog.listener("on_member_join")
    async def send_welcome_dm(self, member: discord.Member):
        """Send the welcome DM, when the server turned it on and no burst is on."""

        guild = member.guild
        joined = time.monotonic()
        if member.bot or member.id in self.bot.blacklist:
            return
        try:
            if self.joins.active(guild.id):
                return
            if not await self._setting(guild.id, arrivals.KEY_DM):
                return
            if self._dm_waiting >= DM_BACKLOG:
                log.info("Welcome DM skipped in guild %s: too many waiting", guild.id)
                return
            self._dm_waiting += 1
            try:
                await asyncio.sleep(DM_DELAY)
                async with self._dm_turn:
                    if await self._deliver_dm(member, joined):
                        await asyncio.sleep(DM_INTERVAL)
            finally:
                self._dm_waiting -= 1
        except Exception:
            log.exception("Welcome DM failed in guild %s", guild.id)

    async def _deliver_dm(self, member, joined):
        """Send the DM if it is still wanted now; True when Discord was asked to."""

        guild = member.guild
        if not await self._setting(guild.id, arrivals.KEY_DM):
            return False
        text = await self.render_dm(member)
        # Nothing awaits between here and the send. The wait for a turn can outlast a
        # burst, so one that came and went since the join counts too.
        if (
            self.joins.seen_since(guild.id, joined)
            or time.monotonic() < self._dm_paused_until
            or guild.get_member(member.id) is None  # left while waiting
        ):
            return False
        try:
            await member.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            if exc.code == OPENING_DMS_TOO_FAST:
                self._dm_paused_until = time.monotonic() + DM_BACKOFF
                log.warning("Welcome DMs paused: Discord says they open too fast")
            elif not isinstance(exc, discord.Forbidden):  # closed DMs: their choice
                log.info("Welcome DM not delivered (HTTP %s)", exc.status)
        return True

    async def render_dm(self, member):
        """The DM ``member`` gets, in the server's language."""

        guild = member.guild
        message = await settings.get_guild(
            self.bot.db_pool, guild.id, arrivals.KEY_DM_MESSAGE, None
        )
        with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
            return arrivals.render_dm(message, guild, self._substitution(member))


async def setup(bot):
    await bot.add_cog(Welcome(bot))
