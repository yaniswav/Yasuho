import logging
import re
import types
import typing

import discord
from discord.ext import commands, tasks

from tools import channel_access, embed_creator, i18n, interactions, modchecks, role_audit, settings
from tools.cooldowns import Cooldowns
from tools.formats import random_colour
from tools.i18n import N_, _
from tools.members import load_presences
from tools.paginator import Paginator, paginate_lines
from tools.snowflake import coerce_id
from tools.views import AuthorLayoutView, LocaleModal

log = logging.getLogger(__name__)

# Twitch brand purple, used as the default embed colour.
TWITCH_PURPLE = 0x9146FF
# Members one server may watch. The dashboard holds to the same number.
MAX_WATCHED = 100

# Legacy "Live" role name (invisible-emote style) kept for backward compat when
# no role_id is configured. The trailing char is a red circle (U+1F534).
LEGACY_ROLE_NAME = "Live \U0001F534"

# Hint shown in modals so admins know what they can interpolate.
PLACEHOLDER_HINT = "{streamer} {mention} {url} {game} {title} {server}"
ASSET_HINT = "https://... or {avatar}"
_PLACEHOLDER_RE = re.compile(r"\{(streamer|mention|url|game|title|server|avatar)\}")
_USER_MENTION_RE = re.compile(r"<@!?(\d{15,20})>")

# Twitch's own colour palette (brand purple, aliased as "twitch" and "purple")
# lives on TwitchPanel.colour_names below, so the shared embed_creator palette
# stays cog-agnostic (we never mutate the shared global).

# Edit-menu option for the classic-text style. The embed style reuses
# embed_creator's default edit options through make_edit_select. The label is
# N_-marked for extraction and translated at the use site via _(label).
TEXT_EDIT_OPTIONS = [
    ("message", N_("Message"), "\U0001F4AC"),
]

# Placeholder tokens shown by the guide button, as (token, description) pairs.
# Descriptions are N_-marked for extraction and translated at the use site.
PLACEHOLDER_ENTRIES = [
    ("{streamer}", N_("The streamer's display name.")),
    ("{mention}", N_("Pings the streamer, e.g. @name.")),
    ("{url}", N_("A clickable link to the Twitch stream.")),
    ("{game}", N_("What they are playing (may be blank).")),
    ("{title}", N_("The stream's title.")),
    ("{server}", N_("Your server's name.")),
    (
        "{avatar}",
        N_("The streamer's avatar URL. Perfect for the Thumbnail or Image field."),
    ),
]

# Intro blurb for the placeholder guide (carries the old example + tip lines).
# N_-marked for extraction; translated at the use site via _(PLACEHOLDER_INTRO).
PLACEHOLDER_INTRO = N_(
    "Drop any of these into your message, or into the embed's title, "
    "description, fields, author, or footer. They are filled in automatically "
    "the moment a watched member goes live.\n\n"
    "Example: `{mention} is now live playing {game}! Watch: {url}`\n"
    "Tip: pop {avatar} into Thumbnail for a clean look."
)


def _default_config():
    """A fresh, fully-populated Twitch alert config blob (no shared refs)."""

    return {
        "enabled": False,
        "channel_id": None,
        "role_id": None,
        "style": "embed",
        "text": "{mention} just went live on Twitch! Come watch: {url}",
        "embed": {
            "title": "{streamer} is now live on Twitch!",
            "description": (
                "{mention} just went live - come hang out!\n\n"
                "[Watch the stream]({url})"
            ),
            "color": TWITCH_PURPLE,
            "author": {"name": "", "icon": ""},
            "footer": {"text": "Streaming in {server}", "icon": ""},
            "thumbnail": "{avatar}",
            "image": "",
            "fields": [
                {"name": "Playing", "value": "{game}", "inline": True},
                {"name": "Title", "value": "{title}", "inline": True},
            ],
        },
    }


def _merge_defaults(blob):
    """Return a fresh config merged over the defaults (fills missing keys).

    Every nested container is rebuilt so the result never aliases the settings
    cache; the panel can mutate it freely and persist with one set_guild call.
    The embed sub-blob is rebuilt by embed_creator.merge_embed.
    """

    config = _default_config()
    if not isinstance(blob, dict):
        return config

    for key in ("enabled", "channel_id", "role_id", "style", "text"):
        if key in blob:
            config[key] = blob[key]
    if config["style"] not in ("embed", "text"):
        config["style"] = "embed"
    # The dashboard (Node) serialises snowflakes as STRINGS, and
    # ``guild.get_channel("123")`` / ``guild.get_role("123")`` silently return
    # None - the alert would never post and the Live role never land. Coerce at
    # this single read seam (every reader goes through get_config).
    config["channel_id"] = coerce_id(config.get("channel_id"))
    config["role_id"] = coerce_id(config.get("role_id"))

    config["embed"] = embed_creator.merge_embed(blob.get("embed"))
    return config


# ----------------------------------------------------------------------
# Text-style modal (the cog's own concern; embed parts come from embed_creator)
# ----------------------------------------------------------------------
class MessageModal(LocaleModal):
    """Edit the classic-text alert message (used when style == 'text')."""

    needs = "manage_guild"

    def __init__(self, panel):
        super().__init__(title=_("Edit message"))
        self.panel = panel
        self.field = discord.ui.TextInput(
            label=_("Alert message"),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=2000,
            default=panel.config.get("text") or None,
            placeholder=PLACEHOLDER_HINT,
        )
        self.add_item(self.field)

    async def on_submit(self, interaction):
        try:
            self.panel.config["text"] = self.field.value.strip()
            await self.panel.on_embed_changed(interaction)
        except Exception:
            log.exception("Twitch message modal failed")
            await embed_creator.notify_failure(interaction)


# ----------------------------------------------------------------------
# Panel components
# ----------------------------------------------------------------------
def _needs(config):
    """What an alert needs in its channel, besides being able to write there."""
    return ("embed_links",) if config.get("style", "embed") == "embed" else ()


class TwitchChannelSelect(discord.ui.ChannelSelect):
    """Pick the channel live alerts are posted to."""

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
            placeholder=_("Select the alert channel..."),
            min_values=1,
            max_values=1,
            default_values=defaults,
        )

    async def callback(self, interaction):
        try:
            problem = channel_access.refusal(
                self.panel.guild, self.values[0].id, *_needs(self.panel.config),
                actor=interaction.user,
            )
            if problem:
                return await interactions.reply(interaction, problem)
            self.panel.config["channel_id"] = self.values[0].id
            await self.panel.cog.save(self.panel.guild.id, self.panel.config)
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Twitch channel select failed")
            await self.panel._error(interaction)


class TwitchRoleSelect(discord.ui.RoleSelect):
    """Pick the role assigned to a member while they are live (optional)."""

    def __init__(self, panel):
        self.panel = panel
        defaults = []
        rid = panel.config.get("role_id")
        if rid:
            role = panel.guild.get_role(rid)
            if role is not None:
                defaults = [role]
        super().__init__(
            placeholder=_("Select the Live role (optional)..."),
            min_values=0,
            max_values=1,
            default_values=defaults,
        )

    async def callback(self, interaction):
        try:
            role = self.values[0] if self.values else None
            if role is not None:
                # The Live role is handed out by Yasuho to whoever goes live, so
                # storing it unvalidated turns the panel (manage_guild) into a
                # self-grant: point it at a staff role, start a stream, collect.
                # Same shared helper as the reaction-role / autorole publishers -
                # the configurer must outrank it and Yasuho must be able to
                # assign it, or every go-live grant would 403 in silence.
                err = role_audit.automatic_role_error(
                    interaction.user, self.panel.guild, role, surface="twitch_live_set"
                )
                if err:
                    # Drawn again first: the menu would keep showing the refused role.
                    await self.panel._rerender(interaction)
                    return await interactions.reply(interaction, err)
            self.panel.config["role_id"] = role.id if role is not None else None
            await self.panel.cog.save(self.panel.guild.id, self.panel.config)
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Twitch role select failed")
            await self.panel._error(interaction)


class _MessageSelect(discord.ui.Select):
    """Single 'Message' option that edits the classic-text alert (text style).

    The embed style uses embed_creator.make_edit_select instead; only the
    text-style message editing stays the cog's own concern.
    """

    def __init__(self, panel):
        self.panel = panel
        options = [
            discord.SelectOption(label=_(label), value=value, emoji=emoji)
            for value, label, emoji in TEXT_EDIT_OPTIONS
        ]
        super().__init__(
            placeholder=_("Edit the alert message..."),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction):
        try:
            if self.values[0] == "message":
                await interaction.response.send_modal(MessageModal(self.panel))
        except Exception:
            log.exception("Twitch message select failed")
            await self.panel._error(interaction)


class _StyleButton(discord.ui.Button):
    """Switch the notification between an embed and a classic message."""

    def __init__(self, panel):
        self.panel = panel
        style = panel.config.get("style", "embed")
        label = _("Style: Embed") if style == "embed" else _("Style: Classic")
        super().__init__(label=label, style=discord.ButtonStyle.secondary)

    async def callback(self, interaction):
        try:
            current = self.panel.config.get("style", "embed")
            self.panel.config["style"] = (
                "text" if current == "embed" else "embed"
            )
            await self.panel.cog.save(self.panel.guild.id, self.panel.config)
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Twitch style button failed")
            await self.panel._error(interaction)


class _PlaceholdersButton(discord.ui.Button):
    def __init__(self, panel):
        self.panel = panel
        super().__init__(
            label=_("Placeholders"), style=discord.ButtonStyle.secondary
        )

    async def callback(self, interaction):
        try:
            entries = [
                (token, _(desc)) for token, desc in PLACEHOLDER_ENTRIES
            ]
            await interaction.response.send_message(
                embed=embed_creator.placeholder_guide(
                    entries,
                    title=_("Twitch alert placeholders"),
                    intro=_(PLACEHOLDER_INTRO),
                    colour=TWITCH_PURPLE,
                ),
                ephemeral=True,
            )
        except Exception:
            log.exception("Twitch placeholders button failed")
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
            log.exception("Twitch preview failed")
            await embed_creator.notify_failure(
                interaction, _("Could not render the preview.")
            )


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
            problem = not enabled and await self.panel.cog.enable_refusal(
                self.panel.guild, self.panel.config, interaction.user
            )
            if problem:
                return await interactions.reply(interaction, problem)
            self.panel.config["enabled"] = not enabled
            await self.panel.cog.save(self.panel.guild.id, self.panel.config)
            await self.panel._rerender(interaction)
        except Exception:
            log.exception("Twitch enable button failed")
            await self.panel._error(interaction)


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
        interaction, message, view, surface="twitch panel"
    )


# ----------------------------------------------------------------------
# Main control panel
# ----------------------------------------------------------------------
class TwitchPanel(AuthorLayoutView):
    """Author-restricted Twitch live-alert builder (the single entry point).

    A single Components V2 :class:`~discord.ui.Container` whose accent tracks
    the configured alert embed's own colour (falling back to Twitch's brand
    purple), in the house style established by the AniList feed panel.
    Satisfies the embed_creator.EmbedEditorHost protocol: it exposes the
    ``embed_config`` sub-blob the shared modals/edit-select mutate, plus an
    async ``on_embed_changed`` that persists and refreshes. ``placeholder_hint``
    and ``asset_hint`` are read by the shared modals via getattr.
    """

    needs = "manage_guild"

    # Surfaced to the shared embed_creator modals (read via getattr).
    placeholder_hint = PLACEHOLDER_HINT
    asset_hint = ASSET_HINT
    # Per-cog colour palette: a copy of the shared names plus the Twitch brand
    # purple ("twitch"/"purple"). The shared embed_creator.COLOUR_NAMES is never
    # mutated, so other cogs keep their own vocabulary.
    colour_names = {**embed_creator.COLOUR_NAMES, "twitch": TWITCH_PURPLE, "purple": TWITCH_PURPLE}

    def __init__(self, cog, guild, author_id, config, timeout=180):
        super().__init__(author_id, timeout=timeout)
        self.cog = cog
        self.guild = guild
        self.config = config
        self._build()

    # -- EmbedEditorHost contract ---------------------------------------
    @property
    def embed_config(self):
        """The embed sub-blob the shared embed_creator modals mutate."""

        return self.config["embed"]

    async def on_embed_changed(self, interaction):
        """Persist the whole config blob and refresh the panel in place.

        This is the EmbedEditorHost hook the shared modals and edit-select call
        after mutating embed_config. MessageModal reuses it too, since persist +
        refresh is identical for the classic-text style.
        """

        await self.cog.save(self.guild.id, self.config)
        await self._rerender(interaction)

    def _build(self):
        """(Re)assemble the layout from the current config."""

        config = self.config
        embed_cfg = config.get("embed") or {}
        enabled = bool(config.get("enabled"))
        style = config.get("style", "embed")
        colour = embed_cfg.get("color")

        container = discord.ui.Container(
            accent_colour=colour if isinstance(colour, int) else TWITCH_PURPLE
        )

        cid = config.get("channel_id")
        channel_value = f"<#{cid}>" if cid else _("*Not set.*")
        rid = config.get("role_id")
        role_value = f"<@&{rid}>" if rid else _("*None (legacy lookup).*")
        status_value = (
            ("\U0001F7E2 " + _("Enabled"))
            if enabled
            else ("\U0001F534 " + _("Disabled"))
        )
        style_value = _("Embed") if style == "embed" else _("Classic message")

        header_lines = [
            "### " + _("Twitch live alerts"),
            _(
                "Design the alert that fires when a watched member goes live "
                "on Twitch. Every change saves instantly - hit **Preview** to "
                "see it, and add streamers with `/twitch watch`."
            ),
            "**{status}:** {status_value}   **{channel}:** {channel_value}   "
            "**{style}:** {style_value}".format(
                status=_("Status"),
                status_value=status_value,
                channel=_("Channel"),
                channel_value=channel_value,
                style=_("Style"),
                style_value=style_value,
            ),
            "**{role}:** {role_value}".format(
                role=_("Live role"), role_value=role_value
            ),
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(header_lines)))
        container.add_item(discord.ui.Separator())

        if style == "text":
            text = config.get("text") or _("*none*")
            if len(text) > 200:
                text = text[:197] + "..."
            container.add_item(
                discord.ui.TextDisplay("**" + _("Message") + "**\n" + text)
            )
        else:
            summary = embed_creator.summarise(embed_cfg)
            content_line = config.get("text")
            if content_line:
                preview = content_line
                if len(preview) > 80:
                    preview = preview[:77] + "..."
                summary += "\n" + _("**Content line:** {preview}").format(
                    preview=preview
                )
            container.add_item(
                discord.ui.TextDisplay("**" + _("Embed") + "**\n" + summary)
            )

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(TwitchChannelSelect(self)))
        container.add_item(discord.ui.ActionRow(TwitchRoleSelect(self)))
        if style == "text":
            container.add_item(discord.ui.ActionRow(_MessageSelect(self)))
        else:
            container.add_item(
                discord.ui.ActionRow(
                    embed_creator.make_edit_select(
                        self, placeholder=_("Edit the alert embed...")
                    )
                )
            )
        container.add_item(
            discord.ui.ActionRow(
                _StyleButton(self), _PlaceholdersButton(self), _PreviewButton(self)
            )
        )
        container.add_item(discord.ui.ActionRow(_EnableButton(self)))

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

        new = TwitchPanel(self.cog, self.guild, self.author_id, self.config)
        new.message = self.message
        self.stop()
        await _refresh_layout(interaction, self.message, new)

    async def _error(self, interaction):
        await embed_creator.notify_failure(interaction)


# ----------------------------------------------------------------------
# Cog
# ----------------------------------------------------------------------
class Twitch(commands.Cog):
    """Announce when watched members go live on Twitch, with a Live role."""

    def __init__(self, bot):
        self.bot = bot
        # guild_id -> bool: can on_presence_update DO anything in this guild?
        # The presence gate, memoised once per guild. See _probe_acts_in for
        # what the bool means and :meth:`on_presence_update` for why it exists.
        self._acts_in = {}
        # (guild id, member id) alerted lately.
        self._told = Cooldowns(30 * 60)

    # -- config storage (single JSONB blob per guild) -------------------
    async def get_config(self, guild_id):
        """Load the Twitch alert blob, merged over the defaults."""

        blob = await settings.get_guild(self.bot.db_pool, guild_id, "twitch", None)
        return _merge_defaults(blob)

    async def save(self, guild_id, config):
        await settings.set_guild(self.bot.db_pool, guild_id, "twitch", config)
        # The guild now HAS a twitch blob, so the presence gate must let it
        # through from here on. Recorded rather than dropped: a save is the one
        # write whose outcome the gate already knows, and dropping would make
        # the next presence update in this guild re-read the blob for nothing.
        self._acts_in[guild_id] = True

    async def enable_refusal(self, guild, config, member):
        """Why ``member`` may not turn the alerts on, or None when they may.

        They must be able to write everywhere an alert may go: the server's channel
        and those chosen for one watched member (0 means none).
        """
        rows = await self.bot.db_pool.fetch(
            "SELECT DISTINCT channel_id FROM twitch_alert "
            "WHERE guild_id = $1 AND channel_id <> 0 ORDER BY channel_id;",
            guild.id,
        )
        for channel_id in (config.get("channel_id"), *(row["channel_id"] for row in rows)):
            problem = channel_access.stored_refusal(guild, channel_id, member)
            if problem:
                return problem
        return None

    # -- placeholder + embed building -----------------------------------
    def _apply(self, text, member, activity=None):
        if not text:
            return text
        guild = member.guild if member else None
        replacements = {
            "streamer": member.display_name if member else "",
            "mention": member.mention if member else "",
            "url": (getattr(activity, "url", "") or "") if activity else "",
            "game": (getattr(activity, "game", "") or "") if activity else "",
            "title": (getattr(activity, "name", "") or "") if activity else "",
            "server": guild.name if guild else "",
            "avatar": member.display_avatar.url if member else "",
        }
        # In one pass: a stream title is not a template.
        return _PLACEHOLDER_RE.sub(lambda match: replacements[match[1]], text)

    def _compose(self, config, member, activity=None):
        """Build (content, embed) exactly as a real go-live would render."""

        style = config.get("style", "embed")
        text = self._apply(config.get("text"), member, activity)
        if style == "text":
            return text or None, None

        embed = embed_creator.render(
            config.get("embed") or {},
            substitute=lambda value: self._apply(value, member, activity),
        )
        if not embed_creator.embed_has_content(embed):
            embed.description = self._apply(
                _("{mention} is now live! {url}"), member, activity
            )
        return (text or None), embed

    async def send_preview(self, interaction, config):
        """Render the alert as a real go-live would, shown to the admin."""

        member = interaction.user
        activity = types.SimpleNamespace(
            url="https://twitch.tv/yourchannel",
            game="Just Chatting",
            name="Live now: come hang out!",
            platform="Twitch",
        )
        content, embed = self._compose(config, member, activity)
        kwargs = {"ephemeral": True}
        if content:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if not content and embed is None:
            kwargs["content"] = _(
                "Nothing to preview yet - add a message or some embed content."
            )
        await interaction.followup.send(**kwargs)

    # -- live role helpers ----------------------------------------------
    def _resolve_role(self, guild, config):
        """The configured Live role, falling back to the legacy name."""

        rid = config.get("role_id")
        if rid:
            return guild.get_role(rid)
        return discord.utils.get(guild.roles, name=LEGACY_ROLE_NAME)

    async def _assign_role(self, member, config):
        try:
            role = self._resolve_role(member.guild, config)
            if (
                role is not None
                and role not in member.roles
                and modchecks.bot_can_assign_role(role, member.guild)
                and not role_audit.refuse_dangerous_role(
                    role,
                    surface=role_audit.SURFACE_TWITCH_LIVE,
                    guild_id=member.guild.id,
                )
            ):
                await member.add_roles(role, reason="Twitch live alert")
        except Exception:
            log.exception("Twitch role assign failed")

    async def _remove_role(self, member, config):
        try:
            role = self._resolve_role(member.guild, config)
            if (
                role is not None
                and role in member.roles
                and modchecks.bot_can_assign_role(role, member.guild)
            ):
                await member.remove_roles(role, reason="Twitch live ended")
        except Exception:
            log.exception("Twitch role removal failed")

    # -- the presence gate ----------------------------------------------
    async def _probe_acts_in(self, guild):
        """Decide ONCE per guild whether this listener can act here at all.

        True iff something below could observably happen. There are exactly two
        ways, and this is the full case analysis - the gate is only allowed to
        be a superset, never a subset:

        * the GO-LIVE branch needs ``config['enabled']`` to be truthy, and
          ``_default_config`` ships ``enabled = False``, so it needs a stored
          ``twitch`` blob. No blob, no alert - ever;
        * the LIVE-ENDED branch needs :meth:`_resolve_role` to resolve. That is
          ``config['role_id']`` (again a stored blob) OR the legacy fallback: a
          role literally named :data:`LEGACY_ROLE_NAME`. So a guild with no blob
          can still act, but only if that role EXISTS - which is why the scan
          below is part of the verdict rather than an afterthought.

        Gate False therefore means: ``get_config`` returns the untouched
        defaults, ``_on_go_live`` returns at its ``enabled`` check, and
        ``_remove_role`` returns at ``role is None``. Nothing observable, in
        either branch - so skipping the whole body is a cost change and not a
        behaviour one.

        The blob read is the ordinary ``settings.get_guild``, i.e. free on the
        shared guild LRU that locale / welcome / automod already keep warm, and
        it happens at most once per guild per invalidation. The role scan is
        O(roles) and only runs for a guild that has no blob at all.
        """
        blob = await settings.get_guild(
            self.bot.db_pool, guild.id, "twitch", None
        )
        acts = blob is not None or (
            discord.utils.get(guild.roles, name=LEGACY_ROLE_NAME) is not None
        )
        self._acts_in[guild.id] = acts
        return acts

    def _forget_acts_in(self, guild_id):
        """Drop one guild's memoised gate verdict; it re-probes on demand."""

        self._acts_in.pop(guild_id, None)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role):
        """A new role may BE the legacy Live role, which opens the gate."""

        self._forget_acts_in(role.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        """...and deleting the last one closes it again."""

        self._forget_acts_in(role.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before, after):
        """A RENAME moves a role in or out of the legacy name; nothing else can.

        Guarded on the name so the ordinary role edit (colour, permissions,
        position - by far the common one) costs a single string comparison and
        leaves the memo alone.
        """
        if before.name != after.name:
            self._forget_acts_in(after.guild.id)

    # -- watched members ------------------------------------------------
    async def _load_watched(self, guild, user_ids):
        """Cache the watched members, then set right their Live role.

        discord.py drops the presence updates of a member it has not cached, so
        without this a streamer offline at start-up was never announced. A stream
        that ended while the bot was away left the role on. Never posts an alert.
        """
        members = await load_presences(guild, user_ids)
        config = await self.get_config(guild.id)
        if not config.get("enabled"):
            return
        for member in members:
            if any(isinstance(a, discord.Streaming) for a in member.activities):
                await self._assign_role(member, config)
            else:
                await self._remove_role(member, config)

    async def _load_all(self, *, start_up):
        try:
            rows = await self.bot.db_pool.fetch(
                "SELECT guild_id, array_agg(DISTINCT user_id) AS user_ids "
                "FROM twitch_alert GROUP BY guild_id;"
            )
        except Exception:
            log.exception("Twitch watchlists could not be read")
            return
        for row in rows:
            guild = self.bot.get_guild(row["guild_id"])
            if guild is None or guild.unavailable:
                continue
            try:
                if start_up:
                    await self._load_watched(guild, row["user_ids"])
                else:
                    await load_presences(
                        guild, [i for i in row["user_ids"] if guild.get_member(i) is None]
                    )
            except Exception:
                log.exception("Twitch watched members of guild %s not loaded", guild.id)

    @commands.Cog.listener()
    async def on_ready(self):
        """Every READY: a new session starts with an empty member cache."""
        await self._load_all(start_up=True)

    @tasks.loop(minutes=10)
    async def _load_new(self):
        """Those added on the website, or of a server that has just come back.

        Only cached: no role is changed outside of start-up.
        """
        if self.bot.is_ready():
            await self._load_all(start_up=False)

    async def cog_load(self):
        self._load_new.start()

    async def cog_unload(self):
        self._load_new.cancel()

    # -- streaming listener ---------------------------------------------
    @commands.Cog.listener()
    async def on_presence_update(
        self, before: discord.Member, after: discord.Member
    ):
        # THE GUILD GATE, FIRST AND SYNCHRONOUS. After on_message this is the
        # most frequent event this bot receives: discord.py dispatches one
        # presence update PER GUILD the member shares with the bot, for every
        # status flip, every custom-status edit and every game start. The body
        # below used to open with an any() over before.activities and a next()
        # over after.activities - two generator frames per event, in every
        # guild, before anything had asked whether the guild uses Twitch at all.
        # One dict lookup answers that (cogs/community/profile/presence.py makes
        # the same move with a set), and _probe_acts_in proves the verdict is a
        # superset of "this listener could act here".
        acts = self._acts_in.get(after.guild.id)
        if acts is None:
            try:
                acts = await self._probe_acts_in(after.guild)
            except Exception:
                # Fail OPEN and do NOT memoise: a pool blip must cost a wasted
                # scan, never a missed go-live.
                log.exception("Twitch presence gate probe failed")
                acts = True
        if not acts:
            return

        # Streaming/activity changes arrive on presence_update, NOT member_update
        # (which only fires for nick/roles/timeout). Reading before/after
        # activities here is what actually catches the go-live edge.
        try:
            was_live = any(
                isinstance(a, discord.Streaming) for a in before.activities
            )
            now_activity = next(
                (a for a in after.activities if isinstance(a, discord.Streaming)),
                None,
            )

            if now_activity is not None and not was_live:
                await self._on_go_live(after, now_activity)
            elif now_activity is None and was_live:
                config = await self.get_config(after.guild.id)
                await self._remove_role(after, config)
        except Exception:
            log.exception("Twitch on_presence_update failed")

    async def _on_go_live(self, member, activity):
        """Post the alert and assign the Live role when a watched member goes live."""

        guild = member.guild

        # Cheap cached check first: presence_update is high-frequency, so bail
        # out before touching the DB when alerts are disabled for the guild.
        config = await self.get_config(guild.id)
        if not config.get("enabled"):
            return

        try:
            row = await self.bot.db_pool.fetchrow(
                "SELECT channel_id FROM twitch_alert "
                "WHERE guild_id = $1 AND user_id = $2;",
                guild.id,
                member.id,
            )
        except Exception:
            log.exception("Twitch watchlist lookup failed")
            return
        if row is None:
            return

        # Per-member override (0 == no override) else the guild channel.
        channel_id = row["channel_id"] or config.get("channel_id")
        channel = guild.get_channel(channel_id) if channel_id else None
        # A cut connection or a restart of Discord ends and starts the same stream.
        told = self._told.is_active((guild.id, member.id))
        if channel is not None and not told:
            self._told.touch((guild.id, member.id))
            try:
                with i18n.locale(await i18n.resolve_guild_locale(self.bot, guild)):
                    content, embed = self._compose(config, member, activity)
                kwargs = {}
                if content:
                    kwargs["content"] = content
                if embed is not None:
                    kwargs["embed"] = embed
                if kwargs:
                    # The member and whoever the template names, nobody the title names.
                    named = map(int, _USER_MENTION_RE.findall(config.get("text") or ""))
                    ids = list(dict.fromkeys((member.id, *named)))[:100]  # Discord's limit
                    users = [discord.Object(each) for each in ids]
                    await channel.send(
                        **kwargs,
                        allowed_mentions=discord.AllowedMentions(
                            everyone=False, roles=False, users=users
                        ),
                    )
            except Exception:
                self._told.forget((guild.id, member.id))
                log.exception("Twitch alert send failed")

        await self._assign_role(member, config)

    # -- commands -------------------------------------------------------
    @commands.hybrid_group(name="twitch", aliases=["stream"], fallback="panel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def twitch(self, ctx: commands.Context):
        """Open the Twitch live-alert builder."""

        if ctx.invoked_subcommand is not None:
            return

        config = await self.get_config(ctx.guild.id)
        view = TwitchPanel(self, ctx.guild, ctx.author.id, config)
        view.message = await ctx.send(view=view)

    @twitch.command(name="watch", aliases=["add"])
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        member="The member to watch for going live.",
        channel="Where to post their alert (defaults to the configured channel).",
    )
    async def twitch_watch(
        self,
        ctx: commands.Context,
        member: discord.Member,
        channel: typing.Optional[discord.TextChannel] = None,
    ):
        """Add a member to the live-alert watchlist (channel is an optional override)."""

        config = await self.get_config(ctx.guild.id)
        if channel:
            problem = channel_access.refusal(
                ctx.guild, channel, *_needs(config), actor=ctx.author
            )
        else:  # their alerts go to the server's channel
            problem = channel_access.stored_refusal(
                ctx.guild, config.get("channel_id"), ctx.author
            )
        if problem:
            return await ctx.send(problem, ephemeral=True)
        override = channel.id if channel else 0
        try:
            # A server already above keeps its members, and moving one still works.
            full = await self.bot.db_pool.fetchval(
                "SELECT count(DISTINCT user_id) >= $3 AND NOT bool_or(user_id = $2) "
                "FROM twitch_alert WHERE guild_id = $1;",
                ctx.guild.id,
                member.id,
                MAX_WATCHED,
            )
            if full:
                return await ctx.send(
                    _(
                        "This server already watches the maximum of {n} members."
                        " Remove one with `/twitch unwatch` first."
                    ).format(n=MAX_WATCHED),
                    ephemeral=True,
                )
            # One watch entry per member: wipe any prior channel variants and
            # insert the new one atomically, so a failure between the two can
            # never leave the member un-watched.
            async with self.bot.db_pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM twitch_alert "
                        "WHERE guild_id = $1 AND user_id = $2;",
                        ctx.guild.id,
                        member.id,
                    )
                    await conn.execute(
                        "INSERT INTO twitch_alert"
                        "(guild_id, user_id, channel_id, message) "
                        "VALUES($1, $2, $3, NULL);",
                        ctx.guild.id,
                        member.id,
                        override,
                    )
        except Exception:
            log.exception("Twitch watch failed")
            return await ctx.send(
                _("Could not add that member to the watchlist.")
            )

        where = (
            channel.mention if channel else _("the configured alert channel")
        )
        embed = discord.Embed(title=_("Twitch watchlist"), colour=random_colour())
        embed.add_field(name=_("Now watching"), value=member.mention, inline=True)
        embed.add_field(name=_("Alerts in"), value=where, inline=True)
        embed.set_footer(text=_("Use /twitch panel to open the builder."))
        await ctx.send(embed=embed)
        await load_presences(ctx.guild, [member.id])

    @twitch.command(name="unwatch", aliases=["remove", "del"])
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(member="The member to stop watching.")
    async def twitch_unwatch(
        self,
        ctx: commands.Context,
        # A user too: somebody who left the server stays on the list until removed.
        member: typing.Union[discord.Member, discord.User],
    ):
        """Remove a member from the live-alert watchlist."""

        try:
            await self.bot.db_pool.execute(
                "DELETE FROM twitch_alert WHERE guild_id = $1 AND user_id = $2;",
                ctx.guild.id,
                member.id,
            )
        except Exception:
            log.exception("Twitch unwatch failed")
            return await ctx.send(_("Could not remove that member."))

        embed = discord.Embed(title=_("Twitch watchlist"), colour=random_colour())
        embed.add_field(name=_("Removed"), value=member.mention, inline=False)
        await ctx.send(embed=embed)

    @twitch.command(name="list")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def twitch_list(self, ctx: commands.Context):
        """Show every member on the live-alert watchlist."""

        try:
            rows = await self.bot.db_pool.fetch(
                "SELECT user_id, channel_id FROM twitch_alert "
                "WHERE guild_id = $1 ORDER BY user_id;",
                ctx.guild.id,
            )
        except Exception:
            log.exception("Twitch list failed")
            return await ctx.send(_("Could not load the watchlist."))

        lines = []
        for row in rows:
            cid = row["channel_id"]
            target = f"<#{cid}>" if cid else _("default alert channel")
            lines.append(f"<@{row['user_id']}> -> {target}")

        embeds = paginate_lines(
            lines, title=_("Twitch watchlist"), colour=TWITCH_PURPLE, per_page=10
        )
        await Paginator(embeds, author_id=ctx.author.id).start(ctx)

    @twitch.command(name="addrole", aliases=["createrole", "setup-role"])
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.bot_has_permissions(manage_roles=True)
    async def twitch_addrole(self, ctx: commands.Context):
        """Create a Live streamer role and link it to the alert config."""

        problem = modchecks.permission_error(ctx.author, "manage_roles")
        if problem:
            return await ctx.send(problem)
        existing = discord.utils.get(ctx.guild.roles, name=LEGACY_ROLE_NAME)
        if existing is not None:
            config = await self.get_config(ctx.guild.id)
            if not config.get("role_id"):
                problem = role_audit.automatic_role_error(
                    ctx.author, ctx.guild, existing, surface="twitch_live_set"
                )
                if problem:
                    return await ctx.send(problem)
                config["role_id"] = existing.id
                await self.save(ctx.guild.id, config)
            return await ctx.send(
                _(
                    "Your guild already has a Live streamer role - it is now "
                    "linked."
                )
            )

        try:
            role = await ctx.guild.create_role(
                name=LEGACY_ROLE_NAME, hoist=True, reason="Twitch live role"
            )
        except discord.HTTPException as e:
            return await ctx.send(
                _("Could not create the Live streamer role.") + f"\n\n{e}"
            )

        config = await self.get_config(ctx.guild.id)
        config["role_id"] = role.id
        await self.save(ctx.guild.id, config)
        await ctx.send(
            _(
                "Live streamer role created and linked. Move it to your preferred "
                "position in the role list."
            )
        )

    @twitch.command(name="removerole", aliases=["delete-role", "del-role"])
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @commands.bot_has_permissions(manage_roles=True)
    async def twitch_removerole(self, ctx: commands.Context):
        """Delete the Live streamer role and unlink it from the config."""

        config = await self.get_config(ctx.guild.id)
        role = self._resolve_role(ctx.guild, config)
        if role is None:
            return await ctx.send(_("No Live streamer role is set up."))

        # This DELETES a real role, and the role it deletes is whatever the
        # config names - which may have been set long ago, or resolved from the
        # legacy name. manage_guild is not a licence to destroy a role above the
        # invoker's own head, so run the shared role-management guard (invoker
        # outranks it, Yasuho outranks it) before touching Discord. Discord also
        # asks for Manage Roles to delete one.
        err = modchecks.permission_error(
            ctx.author, "manage_roles"
        ) or modchecks.role_hierarchy_error(ctx, role)
        if err:
            # The refusal covers the DELETION only, but this command also
            # unlinks, so a flat "no" would leave someone unable to do either.
            # Name the escape hatch: clearing the panel's role select writes
            # role_id = None and touches no role, which is exactly the unlink
            # half and is safe for anyone with manage_guild.
            return await ctx.send(
                err
                + "\n\n"
                + _(
                    "To just unlink it without deleting it, open `/twitch panel` and "
                    "clear the Live role select."
                )
            )

        try:
            await role.delete(reason="Twitch live role removed")
        except discord.HTTPException as e:
            return await ctx.send(
                _("Could not delete the Live streamer role.") + f"\n\n{e}"
            )

        if config.get("role_id"):
            config["role_id"] = None
            await self.save(ctx.guild.id, config)
        await ctx.send(_("Live streamer role removed."))


async def setup(bot):
    await bot.add_cog(Twitch(bot))
