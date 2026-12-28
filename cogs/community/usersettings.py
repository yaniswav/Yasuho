import logging

import discord
from discord.ext import commands

from cogs.community import votes
from cogs.community.profile import presence
from cogs.community.suggestions import store as suggestion_store
from tools import i18n, privacy, rendering, settings
from tools import mangadex as md
from tools.i18n import N_, _
from tools.interactions import notify_failure
from tools.views import AuthorView, LocaleLayoutView

log = logging.getLogger(__name__)

PANEL_COLOUR = 0x5865F2
ON_BADGE = "🟢"
OFF_BADGE = "⚪"

# Discord's Components V2 budget: 40 components per message, NESTED ones included
# (a Container, every Section, every TextDisplay, every accessory...). Going over is
# a 400 from Discord, i.e. no panel at all.
COMPONENT_CAP = 40


def _component_count(bool_prefs, choice_prefs):
    """Components :meth:`SettingsView._rerender` emits for that many preferences.

    Fixed cost 5: the Container itself, the header and intro TextDisplays, the
    Separator under them and the footer TextDisplay. Then 4 per boolean preference
    (its Section, the TextDisplay inside it, the toggle button accessory and the
    trailing Separator) and 4 per choice preference (a TextDisplay, its ActionRow,
    the select inside that row and the trailing Separator).
    """
    return 5 + 4 * bool_prefs + 4 * choice_prefs


class Preference:
    """A single boolean per-user preference rendered in the settings panel."""

    __slots__ = ("key", "label", "emoji", "description", "default")

    def __init__(self, key, label, emoji, description, default):
        self.key = key
        self.label = label
        self.emoji = emoji
        self.description = description
        self.default = default


class ChoicePreference:
    """A per-user preference picked from a fixed list, rendered as a select.

    The boolean :class:`Preference` above covers on/off settings; this covers the
    ones with more than two values. ``options`` is an ordered ``(value, label)``
    sequence - at most 25, Discord's select limit - whose labels are DATA supplied
    by the owning module (language names, identical in every catalog), so they carry
    no ``N_``; the preference's own label/description/placeholder are prose and do.
    """

    __slots__ = (
        "key",
        "label",
        "emoji",
        "description",
        "default",
        "options",
        "placeholder",
    )

    def __init__(self, key, label, emoji, description, default, options, placeholder):
        self.key = key
        self.label = label
        self.emoji = emoji
        self.description = description
        self.default = default
        self.options = tuple(options)
        self.placeholder = placeholder


# Ordered list of preferences. Drop a new ``Preference`` in here and it gets its
# own Section (TextDisplay + toggle button accessory) automatically. The label
# and description are N_-marked for extraction and translated at the use site via
# _(pref.label) / _(pref.description).
PREFS = [
    Preference(
        key="levelup_announce",
        label=N_("Level-up announcements"),
        emoji="🔔",
        description=N_("Post a message in chat when you reach a new level."),
        default=True,
    ),
    # Only affects HOW you're referenced in a level-up announce (a mention vs
    # your plain name) - it never silences the announce itself, that's the
    # preference above. The key MUST match cogs/community/leveling/leveling.py's
    # _announce_levelup read (by literal, like every other preference here).
    Preference(
        key="levelup_ping",
        label=N_("Level-up ping"),
        emoji="📣",
        description=N_(
            "Ping you by mention in level-up announcements. Turn off to be "
            "named without a ping."
        ),
        default=True,
    ),
    Preference(
        key="help_expand",
        label=N_("Expanded help"),
        emoji="📖",
        description=N_("Show every subcommand inline when you browse help."),
        default=False,
    ),
    # Seeds a new music session's autoplay mode. The key MUST match
    # cogs/music/music.py's AUTOPLAY_PREF_KEY; the music cog reads it (by literal,
    # like leveling/help read their keys) when a session starts, and only then -
    # changing it here never flips a session that is already playing.
    #
    # This is the ONE preference whose stored value is a TRI-STATE downstream:
    # music.resolve_session_autoplay reads absent / on / off and lets a server's
    # own guild-level default (guild_settings' music_autoplay, see
    # cogs/music/guild_config.py) fill in for members who never chose. This panel
    # is deliberately global ("everywhere I'm used") and cannot show one server's
    # default, so an unset key renders as the bot default (ON) and the
    # description says out loud that a server default may be what actually
    # applies until the member picks - rather than the badge quietly claiming a
    # choice nobody made. Pressing the toggle always writes an explicit value,
    # which by that precedence wins over the server default from then on.
    Preference(
        key="music_autoplay",
        label=N_("Music autoplay"),
        emoji="✨",
        description=N_(
            "Keep playing recommended tracks when your music queue runs out. "
            "Servers can set their own default, which applies until you pick "
            "here."
        ),
        default=True,
    ),
    # Opt-in /play picker. The key MUST match cogs/music/search.py's
    # SEARCH_PICKER_PREF_KEY; the music cog reads it (by literal, like the keys
    # above) when /play gets a plain text query. Default OFF so /play is
    # unchanged until a member turns this on.
    Preference(
        key="music_search_picker",
        label=N_("Play search picker"),
        emoji="🔎",
        description=N_(
            "On /play, choose from the top matches instead of instantly queuing "
            "the first."
        ),
        default=False,
    ),
    Preference(
        key="avatar_history_tracking",
        label=N_("Avatar history tracking"),
        emoji="🖼️",
        description=N_(
            "Let Yasuho save future avatar and banner changes for public history."
        ),
        default=True,
    ),
    # The 7th and LAST slot MAX_PREFS has room for (see MAX_PREFS' arithmetic
    # above) - an 8th toggle needs pagination, not a raised cap. The key MUST
    # match cogs/community/votes.VOTE_REMINDER_PREF_KEY; votes.py reads it (by
    # literal, like every other preference here) after a real vote, and again
    # at the reminder's fire time. Default OFF: the additive rule says a
    # member who never opts in gets zero DMs about voting again, ever.
    Preference(
        key="vote_reminder",
        label=N_("Vote-again reminder"),
        emoji="🗳️",
        description=N_(
            "DM you once you can vote for Yasuho again (about 12h after your "
            "last vote)."
        ),
        default=False,
    ),
]

# Non-boolean preferences, rendered under the toggles as one select each. The
# language key MUST match cogs/anilist/chapters.py's MANGADEX_LANGUAGE_KEY (read by
# literal there, like leveling and music read theirs). It steers the chapter alerts
# YOU are DMed; a channel post follows its server's language instead, which is why
# the description says so rather than promising it everywhere.
CHOICE_PREFS = [
    ChoicePreference(
        key="mangadex_language",
        label=N_("Chapter alert language"),
        emoji="\N{BOOKS}",
        description=N_(
            "Which translation your new-chapter DMs link to, when it is out. "
            "Server posts follow the server language."
        ),
        default=md.DEFAULT_LANGUAGE,
        options=md.LANGUAGES,
        placeholder=N_("Pick a chapter language..."),
    ),
]

# Most boolean preferences the panel can render and still fit COMPONENT_CAP, given
# the choice preferences above:
#   5 + 4*MAX_PREFS + 4*len(CHOICE_PREFS) <= 40  ->  MAX_PREFS = 7 with one select.
# The previous value (10) was a fiction: 10 toggles plus one select is 49 components,
# so the panel would simply 400. An eighth toggle (or a second select) means
# paginating this panel, NOT raising the cap.
MAX_PREFS = (COMPONENT_CAP - _component_count(0, len(CHOICE_PREFS))) // 4


def _style(value):
    """Green when a preference is on, grey when off."""
    return discord.ButtonStyle.success if value else discord.ButtonStyle.secondary


def _human_bytes(value):
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if amount < 1024 or unit == "GiB":
            return (
                f"{int(amount)} {unit}"
                if unit == "B"
                else f"{amount:.1f} {unit}"
            )
        amount /= 1024
    return f"{value} B"


class ProfileDeletionView(AuthorView):
    """One-shot destructive confirmation for the social profile.

    The same erase `profile clear` performs, offered from the privacy surface
    that exports it: /mydata must not disclose a profile it cannot delete.
    """

    def __init__(self, cog, author_id):
        super().__init__(
            author_id,
            timeout=60,
            # A registered N_ literal (see tools.views._DENY_STRINGS).
            deny_message="This prompt isn't for you.",
        )
        self.cog = cog
        self._running = False
        self.confirm.label = _("Delete my profile")
        self.cancel.label = _("Cancel")

    @discord.ui.button(label=N_("Delete my profile"), style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self._running:
            return
        self._running = True
        await interaction.response.defer()
        try:
            # The WIDE erasure (privacy.USER_DELETE_QUERIES), not the narrow one
            # `/profile clear` runs: this is the confirmed, one-way verb, and
            # the message above it names the vote record and the rank card it
            # also destroys.
            # Where the suggestion messages live must be read BEFORE the rows go.
            # Best effort: a failure here must never block the erasure itself.
            try:
                posted = await suggestion_store.message_refs(
                    self.cog.bot.db_pool, self.author_id
                )
            except Exception:
                log.warning("Could not list suggestion messages for erasure", exc_info=True)
                posted = []
            await privacy.delete_user_data(
                self.cog.bot.db_pool, self.author_id
            )
            # The marker row that armed presence collection died with the rest
            # of the profile, but the collector keeps its opt-in set IN MEMORY:
            # without this it would go on recording someone who just erased
            # themselves. Best effort, and the presence flush re-checks the row
            # anyway - see presence.forget_collected_presence.
            presence.forget_collected_presence(self.cog.bot, self.author_id)
            # Same shape, same reason, for the top.gg vote boost: the ledger row
            # died with the rest, but the boost the XP hot path reads is an
            # in-memory entry on the Leveling cog and would otherwise keep
            # boosting someone who just erased themselves.
            votes.forget_vote_boost(self.cog.bot, self.author_id)
            # Last and isolated: one HTTP call per message, none may fail the erasure.
            try:
                await suggestion_store.delete_posted(self.cog.bot, posted)
            except Exception:
                log.warning("Could not remove posted suggestions", exc_info=True)
            self.stop()
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(
                content=_(
                    "Your profile is gone: fields, gaming IDs and every "
                    "visibility choice."
                )
                + "\n"
                + _("Your scheduled announcements and their pending deliveries are gone.")
                + "\n"
                + _("Your suggestions and votes are gone, and I removed what I could of the posted messages.")
                + "\n"
                + _("Your shared birthdays are gone, in every server.")
                + "\n"
                + _("Your temporary-role records are gone.")
                + "\n"
                + _("Your remembered voice room settings are gone.")
                + "\n"
                + _("Your ticket ratings and comments are gone.")
                + "\n"
                + _("Your top.gg vote record is gone too.")
                + "\n"
                + _("So is your personal rank card.")
                + "\n"
                + _(
                    "Your AniList link is gone as well, and your episode and "
                    "chapter alert opt-ins with it."
                )
                + "\n"
                + _(
                    "Your Pack Confort purchase record is gone from our "
                    "database too (it comes back automatically if you still "
                    "hold that purchase), and so is the note of your last "
                    "premium offer reminder."
                ),
                view=self,
            )
        except Exception:
            self._running = False
            log.exception("Failed to delete profile for %s", self.author_id)
            await interaction.followup.send(
                _("Something went wrong deleting your profile."),
                ephemeral=True,
            )

    @discord.ui.button(label=N_("Cancel"), style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content=_("Profile deletion cancelled."), view=self
        )


class AvatarDeletionView(AuthorView):
    """One-shot destructive confirmation for personal avatar history."""

    def __init__(self, cog, author_id):
        super().__init__(
            author_id,
            timeout=60,
            # A registered N_ literal (see tools.views._DENY_STRINGS); the base
            # AuthorView.interaction_check translates it at click time.
            deny_message="This prompt isn't for you.",
        )
        self.cog = cog
        self._running = False
        # Localize the labels at send time (the command context set the
        # invoker's locale), the way RemindLauncherView builds its labels in
        # __init__. The decorator labels below are construction-time
        # placeholders discord.py requires; these overrides are what render.
        self.confirm.label = _("Delete my avatar history")
        self.cancel.label = _("Cancel")

    @discord.ui.button(
        label=N_("Delete my avatar history"),
        style=discord.ButtonStyle.danger,
    )
    async def confirm(self, interaction, button):
        if self._running:
            return
        self._running = True
        await interaction.response.defer()
        try:
            count, size = await privacy.delete_user_avatar_history(
                self.cog.bot.db_pool, self.author_id
            )
            self.stop()
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(
                content=_(
                    "Deleted {count} saved image(s) ({size}). Future avatar "
                    "tracking is now turned off."
                ).format(count=count, size=_human_bytes(size)),
                view=self,
            )
        except Exception:
            self._running = False
            log.exception(
                "Failed to delete avatar history for %s", self.author_id
            )
            await interaction.followup.send(
                _("Something went wrong deleting your avatar history."),
                ephemeral=True,
            )

    @discord.ui.button(label=N_("Cancel"), style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content=_("Avatar history deletion cancelled."), view=self
        )


class PrefButton(discord.ui.Button):
    """Toggle button bound to a single boolean preference.

    Used as the ACCESSORY of a Components V2 Section. Layout views cannot use the
    ``@discord.ui.button`` decorator, so the button forwards its click to the
    owning panel, which flips the value, persists it and re-renders in place.
    """

    def __init__(self, panel, pref, value):
        # The label states the action the click performs, so the button reads
        # naturally next to the current ON/OFF state shown in the Section text.
        label = _("Turn off") if value else _("Turn on")
        super().__init__(label=label, emoji=pref.emoji, style=_style(value))
        self._panel = panel
        self.pref = pref

    async def callback(self, interaction):
        await self._panel.toggle(interaction, self.pref)


class ChoiceSelect(discord.ui.Select):
    """Select bound to a single :class:`ChoicePreference`.

    Lives in its own ActionRow inside the panel's Container (a Section accessory
    only takes a button). Like :class:`PrefButton` it forwards the click to the
    owning panel, which persists the value and re-renders in place - and it holds
    that panel as ``_panel``, never ``parent``/``view``, which are discord.py's own
    Item attributes.
    """

    def __init__(self, panel, pref, value):
        super().__init__(
            placeholder=_(pref.placeholder),
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=label, value=value_code, default=(value_code == value)
                )
                for value_code, label in pref.options
            ],
        )
        self._panel = panel
        self.pref = pref

    async def callback(self, interaction):
        # The RAW payload is handed over unread: the panel does the indexing inside
        # its handled path, so a malformed (empty) payload cannot raise an
        # IndexError here that would leave the interaction unanswered.
        await self._panel.choose(interaction, self.pref, self.values)


class SettingsView(LocaleLayoutView):
    """Author-restricted Components V2 panel of per-user preference toggles.

    Rendered as a Container holding one Section per boolean preference: a
    TextDisplay with the label, current ON/OFF state and description, plus the
    toggle button as the Section accessory, with Separators between sections. Each
    :data:`CHOICE_PREFS` entry follows as a TextDisplay plus its own ActionRow
    select - a Section accessory can only hold a button, never a select.

    A LayoutView is not a plain ``discord.ui.View``, so it cannot subclass
    ``AuthorView``; the author gating, locale resolution and timeout cleanup are
    mirrored here.
    """

    def __init__(self, bot, author, states, choices=None, *, timeout=180):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.author = author
        self.author_id = author.id
        self.states = states
        self.choices = choices if choices is not None else {}
        self.message = None
        # Registered in tools.views._DENY_STRINGS; translated at check time.
        self._deny_message = N_("This panel isn't for you.")
        self._rerender()

    def _rerender(self):
        """(Re)assemble the layout from the current ``{key: bool}`` state map."""
        self.clear_items()

        # Fail fast and say why, rather than shipping a payload Discord answers with
        # an opaque 400 (the panel is built from module-level lists, so this trips
        # for whoever adds the preference, in tests, not for a member at runtime).
        shown = PREFS[:MAX_PREFS]
        total = _component_count(len(shown), len(CHOICE_PREFS))
        if total > COMPONENT_CAP:
            raise RuntimeError(
                f"settings panel would emit {total} components, over Discord's "
                f"cap of {COMPONENT_CAP}: paginate the panel instead of adding "
                f"preferences to it"
            )

        container = discord.ui.Container(accent_colour=PANEL_COLOUR)
        container.add_item(discord.ui.TextDisplay(_("## Your preferences")))
        container.add_item(
            discord.ui.TextDisplay(
                _(
                    "These settings only affect **you**, everywhere I'm used.\n"
                    "Use the button beside a preference to toggle it on or off."
                )
            )
        )
        container.add_item(discord.ui.Separator())

        for pref in shown:
            on = bool(self.states.get(pref.key, pref.default))
            badge = ON_BADGE if on else OFF_BADGE
            state = _("ON") if on else _("OFF")
            text = _("{emoji} **{label}** - {badge} {state}\n{description}").format(
                emoji=pref.emoji,
                label=_(pref.label),
                badge=badge,
                state=state,
                description=_(pref.description),
            )
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(text),
                    accessory=PrefButton(self, pref, on),
                )
            )
            container.add_item(discord.ui.Separator())

        for pref in CHOICE_PREFS:
            value = self.choices.get(pref.key, pref.default)
            # The current value is shown as its option label (the raw stored code is
            # the fallback, so a value we no longer offer still reads as something).
            current = dict(pref.options).get(value, value)
            container.add_item(
                discord.ui.TextDisplay(
                    _("{emoji} **{label}** - {value}\n{description}").format(
                        emoji=pref.emoji,
                        label=_(pref.label),
                        value=current,
                        description=_(pref.description),
                    )
                )
            )
            container.add_item(
                discord.ui.ActionRow(ChoiceSelect(self, pref, value))
            )
            container.add_item(discord.ui.Separator())

        container.add_item(
            # The panel is posted in public, so the zone itself is not shown.
            discord.ui.TextDisplay(
                _("-# Your time zone, for reminders: `/language timezone`.")
                + "\n"
                + _("-# Only you can use these controls.")
            )
        )
        self.add_item(container)

    async def toggle(self, interaction, pref):
        """Flip a preference, persist it and re-render the panel in place."""
        try:
            new_value = not self.states.get(pref.key, pref.default)
            if pref.key == privacy.AVATAR_TRACKING_KEY:
                await privacy.set_avatar_tracking(
                    self.bot.db_pool, self.author_id, new_value
                )
            else:
                await settings.set_user(
                    self.bot.db_pool, self.author_id, pref.key, new_value
                )
            self.states[pref.key] = new_value
            self._rerender()
            await interaction.response.edit_message(view=self)
        except Exception:
            log.exception(
                "Failed to toggle user setting %s for %s",
                pref.key,
                self.author_id,
            )
            await notify_failure(
                interaction, _("Something went wrong updating that setting.")
            )

    async def choose(self, interaction, pref, values):
        """Persist a picked value for a choice preference and re-render in place.

        ``values`` is the select's RAW payload, read HERE rather than in the select
        callback so that an empty one lands on the same handled path as any other
        failure instead of raising an IndexError that answers nothing.
        """
        try:
            if not values:
                # ``min_values=1`` means Discord always sends exactly one value; an
                # empty payload is malformed, so nothing is written or re-rendered.
                log.warning(
                    "Empty select payload for user setting %s from %s",
                    pref.key,
                    self.author_id,
                )
                await notify_failure(
                    interaction, _("Something went wrong updating that setting.")
                )
                return
            value = values[0]
            # Discord only sends back values we offered, but the stored value ends
            # up in an API request downstream, so an unknown one falls back to the
            # default rather than being written through.
            if value not in {code for code, _label in pref.options}:
                value = pref.default
            await settings.set_user(
                self.bot.db_pool, self.author_id, pref.key, value
            )
            self.choices[pref.key] = value
            self._rerender()
            await interaction.response.edit_message(view=self)
        except Exception:
            log.exception(
                "Failed to set user setting %s for %s", pref.key, self.author_id
            )
            await notify_failure(
                interaction, _("Something went wrong updating that setting.")
            )

    async def interaction_check(self, interaction):
        # Component callbacks run in their own task where get_context never set
        # the locale; resolve it here so this check AND the callback localize.
        await i18n.apply_interaction_locale(interaction)
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                _(self._deny_message), ephemeral=True
            )
            return False
        return True

    async def on_timeout(self):
        # Selects too, not just buttons: a still-clickable select outlives the view
        # and fails silently (its callback has nowhere to go) once this fires.
        for child in self.walk_children():
            if isinstance(child, (discord.ui.Button, discord.ui.Select)):
                child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class UserSettings(commands.Cog):
    """Per-user preference panel that works in guilds and DMs."""

    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="preferences", aliases=["settings"])
    async def preferences_cmd(self, ctx):
        """Open your personal preferences panel."""
        states = {}
        for pref in PREFS:
            states[pref.key] = await settings.get_user(
                self.bot.db_pool, ctx.author.id, pref.key, pref.default
            )
        choices = {}
        for pref in CHOICE_PREFS:
            choices[pref.key] = await settings.get_user(
                self.bot.db_pool, ctx.author.id, pref.key, pref.default
            )
        view = SettingsView(self.bot, ctx.author, states, choices)
        # A LayoutView carries its own content, so it is sent with view= only
        # (no embed, no content) and with mentions suppressed for safety.
        view.message = await ctx.send(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    @commands.hybrid_group(name="mydata", invoke_without_command=True)
    async def mydata(self, ctx):
        """Export your personal data, or delete your profile or avatar history."""
        if ctx.invoked_subcommand is None:
            await ctx.send(
                _(
                    "Use `{prefix}mydata export` to receive your data, "
                    "`{prefix}mydata deleteprofile` to erase your profile, or "
                    "`{prefix}mydata deleteavatars` to erase saved avatars."
                ).format(prefix=ctx.clean_prefix)
            )

    @mydata.command(name="export")
    async def mydata_export(self, ctx):
        """Export your Yasuho personal data without OAuth secrets."""
        # The rate limit is a DB clock, NOT the @commands.cooldown bucket this
        # replaces: that bucket lived in this process only, so the dashboard's
        # mydata_export action could not see it and a restart handed out a free
        # export. privacy.claim_export_slot is the one both callers share.
        #
        # Claimed BEFORE ctx.defer and before a single row is read, for two
        # reasons: nothing expensive may run for a request the limiter is about
        # to refuse, and raising here - rather than after a defer - keeps the
        # refusal on the same code path the decorator used, so the user sees the
        # very same "Remaining time" embed as before. CommandOnCooldown is a
        # CommandError, which both the prefix path and the hybrid slash path
        # deliver to the global handler unwrapped.
        granted, retry_after = await privacy.claim_export_slot(
            self.bot.db_pool, ctx.author.id
        )
        if not granted:
            raise commands.CommandOnCooldown(
                commands.Cooldown(1, privacy.EXPORT_COOLDOWN_SECONDS),
                retry_after,
                commands.BucketType.user,
            )

        async def _build():
            data, avatar_rows = await privacy.collect_user_export(
                self.bot.db_pool, ctx.author.id
            )
            return await rendering.run_image_job(
                self.bot,
                privacy.build_export_archives,
                data,
                avatar_rows,
                # The one caller that must NOT give up on the queue. Every other
                # user of the image ceiling degrades to a fallback it can send
                # instead; this one already CLAIMED its once-an-hour slot above
                # and never gives it back, so an acquire timeout would not cost
                # a render, it would cost the user an hour of their data-rights
                # path for a queue somebody else caused. It is also the longest
                # job in the pool and the one most likely to be queued behind
                # another of its own kind, which is exactly the wait the default
                # bound would cut short.
                timeout=None,
            )

        try:
            if ctx.interaction is not None:
                await ctx.defer(ephemeral=True)
                archives = await _build()
            else:
                async with ctx.typing():
                    archives = await _build()

            if ctx.interaction is not None:
                for filename, archive in archives:
                    await ctx.send(
                        file=discord.File(archive, filename=filename),
                        ephemeral=True,
                    )
                return

            for filename, archive in archives:
                await ctx.author.send(
                    file=discord.File(archive, filename=filename)
                )
            await ctx.send(
                _("I sent your data export to you by direct message.")
            )
        except discord.Forbidden:
            await ctx.send(
                _("I couldn't send you a direct message. Please enable DMs.")
            )
        except Exception:
            log.exception("Failed to export personal data for %s", ctx.author.id)
            await ctx.send(
                _("Something went wrong building your data export."),
                ephemeral=ctx.interaction is not None,
            )

    @mydata.command(name="deleteprofile")
    @commands.cooldown(1, 60, commands.BucketType.user)
    async def mydata_deleteprofile(self, ctx):
        """Permanently delete your profile, gaming IDs and visibility choices."""
        view = ProfileDeletionView(self, ctx.author.id)
        # Strings appended rather than one rewritten: the first is the
        # long-standing warning (already translated in every locale), and each
        # one after it names something this verb destroys that the user cannot
        # recreate by typing it again - the vote record; the rank-card
        # background, which is an IMAGE FILE they may no longer hold; and the
        # AniList link, which is a LIVE OAuth credential that only exists again
        # after a fresh round trip through AniList, not by typing anything. A
        # confirmation that does not name them is not a confirmation, which is
        # the whole reason those tables are on the wide list and not the
        # unconfirmed one - see privacy.USER_DELETE_QUERIES. The guard in
        # tests/tools/test_privacy.py derives the required phrases FROM that
        # list, so it cannot grow again without this screen growing with it.
        view.message = await ctx.send(
            _(
                "This permanently deletes your bio, pronouns, accent colour, "
                "custom fields, gaming IDs and every choice you made about who "
                "could see them. This cannot be undone."
            )
            + "\n"
            + _(
                "It also deletes your top.gg vote record: your vote streak and "
                "your lifetime vote count start over from zero."
            )
            + "\n"
            + _(
                "Your scheduled announcements and their pending deliveries will be deleted."
            )
            + "\n"
            + _(
                "It also deletes your suggestions and your votes, and removes the "
                "posted suggestion messages where I can. Their discussion threads "
                "stay for the other members, renamed and locked."
            )
            + "\n"
            + _("It also deletes your shared birthdays, in every server.")
            + "\n"
            + _(
                "It also forgets your temporary roles; the scheduled removal "
                "is kept until it runs (at most 90 days)."
            )
            + "\n"
            + _("It also forgets your remembered voice room settings, in every server.")
            + "\n"
            + _("It also erases the ratings and comments you left on support tickets, in every server.")
            + "\n"
            + _(
                "And your personal rank card: the background image you "
                "uploaded and the accent colour you picked."
            )
            + "\n"
            + _(
                "And your AniList link: the stored login is deleted, so "
                "relinking needs a fresh sign-in with AniList. Your episode "
                "and chapter alert opt-ins go with it."
            )
            + "\n"
            + _(
                "And your Pack Confort purchase record: it comes back on its "
                "own if you still hold that purchase, the next time we check "
                "with Discord. Also the note of when you last saw a "
                "premium offer reminder, so you may see one again sooner than "
                "usual."
            ),
            view=view,
            ephemeral=ctx.interaction is not None,
        )

    @mydata.command(name="deleteavatars")
    @commands.cooldown(1, 60, commands.BucketType.user)
    async def mydata_deleteavatars(self, ctx):
        """Permanently delete your saved avatars and disable future tracking."""
        view = AvatarDeletionView(self, ctx.author.id)
        view.message = await ctx.send(
            _(
                "This permanently deletes every saved global avatar, server "
                "avatar and banner for your account. It also turns future "
                "tracking off. This cannot be undone."
            ),
            view=view,
            ephemeral=ctx.interaction is not None,
        )


async def setup(bot):
    await bot.add_cog(UserSettings(bot))
