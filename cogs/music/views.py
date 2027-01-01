"""Discord UI layer for the music cog.

This module owns every interactive surface the music feature presents: the
now-playing controller, the queue view, the vibe / join cards, and the modals,
selects, buttons and small render / gate helpers they use. The layering rule for
the ``cogs/music`` package:

* ``views.py`` (here) - the Discord UI. ``LayoutView`` / ``Modal`` / ``Select`` /
  ``Button`` subclasses and the helpers that build or gate them. It never talks
  to Lavalink, the database or the gateway itself; it drives playback only
  through the cog it is handed (duck-typed as ``self.cog``).
* ``music.py`` - the engine. The ``Music`` cog (commands, listeners, poller /
  idle loops, snapshot / restore), the sonolink ``Player`` subclass and autoplay
  handler, and the pure playback / queue helper functions.
* ``vibes.py`` - pure, side-effect-free domain logic (the genre catalog, mix
  detection, seek parsing, the bounded watch / played-track maps).
* ``playerinfo.py`` - the package's lowest leaf (no imports of its own, so every
  layer may use it): how to read a sonolink ``Player``'s guild without tripping
  the property that raises on an unattached player.

The UI classes reference the cog only through ``self.cog`` and string
annotations, and take the engine's pure helpers by import, so this module
depends on ``music.py`` but ``music.py`` does not need any UI name until run
time. ``music.py`` imports this module at its very bottom, after its own helpers
are defined, and it is always the package's import entry point (the loaded
extension), so the import cycle resolves music-first without a partial-import
error. ``sonolink`` is imported the same lazy-safe way as in ``music.py`` so the
stub-sonolink dev box keeps importing this module.
"""


import asyncio
import datetime
import logging
import time
import typing

import discord
import sonolink
import sonolink.models

from cogs.music import (
    actions,
    bar,
    blocks,
    controls,
    effects,
    playerinfo,
    safetext,
    vibes,
    voteskip,
)
from cogs.music.music import (
    Player,
    _autoplay_on,
    _first_track,
    add_song,
    can_go_previous,
    classify_favourites,
    effect_select_options,
    format_clock,
    format_duration,
    history_entries,
    history_entry_at,
    is_autoplay_track,
    may_start,
    next_requested,
    play_queued,
    queue_full_message,
    queue_page,
    queue_room_left,
    queued_track_at,
    queued_track_count,
    refresh_panel,
    should_start_now,
    slow_down,
    start_now,
    station_select_options,
)
from cogs.music.search import truncate
from tools import i18n, interactions, music_usage, premium, premium_upsell
from tools.config_loader import config_loader
from tools.cooldowns import Cooldowns
from tools.formats import random_colour
from tools.i18n import _, ngettext
from tools.views import (
    AuthorLayoutView,
    LocaleLayoutView,
    LocaleModal,
    PinnedRenderLocale,
    PrivateView,
)

if typing.TYPE_CHECKING:  # the cog type is used only in string annotations here
    from cogs.music.music import Music

log = logging.getLogger(__name__)


E_VOICE = config_loader.getstr("Emojis", "voice")


# Short per-user debounce on the station select: a zap runs two searches and
# replaces playback, so a double-click would fire two competing replace
# sequences. Touched only on an allowed click, so a burst collapses to one.
_STATION_DEBOUNCE = Cooldowns(2.0)


# How far the panel's two arrows move within a song.
SEEK_STEP_MS = 15_000
# Where its volume button stops, to spare ears.
VOLUME_BUTTON_MAX = 150
# Discord's limit for the text of a picture.
COVER_TEXT_MAX = 256

_GREY = discord.ButtonStyle.secondary
_GREEN = discord.ButtonStyle.success

# Discord's hard cap on the options of one select.
SELECT_OPTIONS_MAX = 25
# Discord's hard cap on a select option's label and description.
SELECT_TEXT_MAX = 100


def progress_state(
    position_ms: typing.Optional[int], duration_ms: typing.Optional[int]
) -> typing.Tuple[int, int]:
    """The two numbers the rendered progress line can show, as a comparison key.

    Returns ``(filled_segments, elapsed_minutes)``. A live stream (duration
    ``None`` or non-positive) renders a static badge with nothing that can move,
    so it collapses to the constant ``(-1, -1)``.

    This is the anti-noop half of the feature: the 60s idle tick re-renders the
    controller only when this key actually changes, so a player whose bar has not
    moved a segment (and whose displayed minute is unchanged) posts NO edit. Pure
    and total over None / negative / past-the-end input, so it is unit-tested
    without a node.
    """
    if not duration_ms or duration_ms <= 0:
        return (-1, -1)
    position = min(max(position_ms or 0, 0), duration_ms)
    filled = position * bar.SEGMENTS // duration_ms
    return (filled, position // 60000)


def render_progress_line(
    position_ms: typing.Optional[int], duration_ms: typing.Optional[int]
) -> str:
    """The bar of the now-playing panel, with ``elapsed / total`` under it.

    A live stream (duration ``None`` or non-positive) has no end to fill towards,
    so it gets the LIVE badge instead of a bar. Timestamps use :func:`format_clock`,
    so ``mm:ss`` rolls into ``h:mm:ss`` past an hour; the total under the bar is the
    ONLY place the panel states the track's length. Positions past the
    end (or below zero) are clamped rather than overflowing the bar. Pure: the
    caller supplies the position, so the render never reaches into the player.

    The badge keeps the emoji OUT of the msgid (the onboarding-card pattern), so
    translators get a short, decoration-free string to work with.
    """
    if not duration_ms or duration_ms <= 0:
        return "🔴 " + _("**LIVE**")
    position = min(max(position_ms or 0, 0), duration_ms)
    filled = progress_state(position, duration_ms)[0]
    return (
        f"{bar.draw(filled)}\n`{format_clock(position)} / {format_clock(duration_ms)}`"
    )


def track_duration_ms(
    track: typing.Optional[sonolink.models.Playable],
) -> typing.Optional[int]:
    """A track's playable length in ms, or ``None`` when it cannot be filled.

    Streams and length-less tracks both return ``None`` - the two cases the
    progress line renders as LIVE. Attribute-tolerant so a partially built track
    (the cold-restore race) degrades to the badge instead of raising.
    """
    if track is None or getattr(track, "is_stream", False):
        return None
    length = getattr(track, "length", None)
    return length if isinstance(length, int) and length > 0 else None


async def _ensure_in_voice(
    player: "Player", interaction: discord.Interaction
) -> bool:
    """Reject anyone not currently in ``player``'s voice channel.

    Shared by the now-playing controller and the queue view: both are room
    surfaces (any listener who is not blocked may use them), not author-gated
    panels. Sends the refusal ephemerally and returns ``False`` when the player
    is gone or the clicker is not in its channel.

    A surface left over from an ended session is bound to a dead Player, which keeps
    its channel, and Lavalink addresses players by guild: it would drive (or destroy)
    whatever session the guild runs NOW. Only the live voice client's surfaces act.
    """
    channel = getattr(player, "channel", None)
    guild = getattr(interaction, "guild", None)
    if channel is None or getattr(guild, "voice_client", None) is not player:
        await interactions.reply(interaction, _("The player is no longer active."))
        return False

    user = interaction.user
    if (
        not isinstance(user, discord.Member)
        or user.voice is None
        or user.voice.channel != channel
    ):
        await interactions.reply(
            interaction, _("You must be in my voice channel to use these controls.")
        )
        return False
    if blocks.is_blocked(player, user):
        await interactions.reply(interaction, blocks.refusal())
        return False

    return True


def control_refusal(player: "Player") -> str:
    """The words for a member :meth:`Music._can_control` just refused.

    A session without a DJ is refused only under 24/7, where the server set a DJ
    role, so there is nobody to name.
    """
    dj = getattr(player, "dj", None)
    if dj is None:
        return _("Only a DJ or a moderator can control playback.")
    return _("Only the DJ ({dj}) or a moderator can control playback.").format(
        dj=dj.mention
    )


async def _ensure_can_control(
    cog: "Music", player: "Player", interaction: discord.Interaction
) -> bool:
    """DJ/mod gate for a playback-control surface; same-voice is checked separately.

    Returns True when the clicker may drive playback: the session DJ, a
    Manage-Server member, or anyone when the session has no DJ (under 24/7, only
    if the server set no DJ role). Otherwise sends the ephemeral refusal and returns
    False. Reuses the cog's single :meth:`Music._can_control` predicate so a button
    gate can never drift from its mirror command, and the message matches the
    ``control=True`` command refusal verbatim.
    """
    if await cog._can_control(player, interaction.user):
        return True
    await interaction.response.send_message(control_refusal(player), ephemeral=True)
    return False


class AddSongModal(LocaleModal):
    """Modal that queues a track from a search query or a full URL.

    A modal is used instead of listening for a follow-up chat message so the
    flow stays self-contained and does not leak extra messages into the channel.
    """

    def __init__(
        self, cog: "Music", owner: 'typing.Union["MusicController", "QueueView"]'
    ) -> None:
        super().__init__(title=_("Add a song"))
        self.song: discord.ui.TextInput = discord.ui.TextInput(
            label=_("Song or URL"),
            placeholder=_("A song name to search, or a full URL"),
            style=discord.TextStyle.short,
            required=True,
            max_length=400,
        )
        self.add_item(self.song)
        self.cog = cog
        # The surface that opened this modal: the now-playing controller or the
        # queue view. Both expose ``.player`` and a no-arg async ``_rerender()``
        # that edits their own bound message, so the add flow works from either.
        self.owner = owner

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            player = self.owner.player
            # The form can stay open while the session ends, or its opener leaves.
            if not await _ensure_in_voice(player, interaction):
                return

            query = self.song.value.strip()
            if not query:
                await interactions.reply(
                    interaction, _("Give me a song name or URL to add.")
                )
                return

            # Refuse BEFORE the search: a full queue has no slot for whatever
            # comes back, and the round trip would be spent for nothing.
            if queue_room_left(player.queue) <= 0:
                await interactions.reply(interaction, queue_full_message())
                return

            if not self.cog.quotas.search_user.hit(interaction.user.id):
                await interactions.reply(interaction, slow_down())
                return

            # A long playlist link takes more than the 3 seconds Discord allows.
            await interactions.defer(
                interaction, ephemeral=True, thinking=True, surface="add a song"
            )
            track = _first_track(
                await self.cog._search(query, asker=interaction.user.id)
            )
            if track is None:
                await interactions.reply(
                    interaction,
                    _("Could not find anything for `{query}`.").format(query=query),
                )
                return

            # Both re-checked at the put itself: the search above is an await, so the
            # session can have ended and a bulk load can have filled the queue.
            if not await _ensure_in_voice(player, interaction):
                return
            if queue_room_left(player.queue) <= 0:
                await interactions.reply(interaction, queue_full_message())
                return

            placed = await add_song(self.cog, player, track, interaction.user)
            if not placed.accepted:
                await interactions.reply(
                    interaction,
                    placed.refusal(),
                )
                return

            await interactions.reply(
                interaction, _("Queued **{title}**.").format(title=track.title)
            )
            await self.owner._rerender()
            if self.owner is not player.controller:
                await refresh_panel(player)
        except Exception:
            log.exception("Add-song modal submit failed")
            await interactions.notify_failure(
                interaction, _("Something went wrong adding that song.")
            )


def _cover_url(player: "Player", track: typing.Any) -> typing.Optional[str]:
    """The picture shown beside ``track``, or None.

    Discord fetches it, never this bot. A file anybody hosts (source ``http``)
    gets none: no site moderates its picture.
    """
    url = getattr(track, "artwork", None)
    if (
        not isinstance(url, str)
        or not url.startswith("https://")
        or len(url) > 2048
        or url in getattr(player, "refused_covers", ())
        or getattr(track, "source_name", None) in ("http", "local")
    ):
        return None
    return url


def _is_wide(cover: str) -> bool:
    """Whether a cover can be shown large: a square one would fill the screen."""
    return cover.startswith("https://i.ytimg.com/")


# The buttons of the panel that mean the song on screen, and no other.
_ON_THIS_SONG = frozenset({"_skip", "_back", "_favorite", "_rewind", "_forward"})


class _ControllerButton(discord.ui.Button):
    """A controller button whose callback delegates to a bound handler.

    Components V2 layouts cannot use the ``@discord.ui.button`` decorator (buttons
    live inside :class:`discord.ui.ActionRow` children), so each button is a plain
    instance that forwards its click to a coroutine on the owning view.
    """

    def __init__(
        self,
        handler: typing.Callable[
            [discord.Interaction], typing.Awaitable[None]
        ],
        **kwargs: typing.Any,
    ) -> None:
        super().__init__(**kwargs)
        self._handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction)


class MusicController(PinnedRenderLocale, LocaleLayoutView):
    """Interactive now-playing controls as a Components V2 layout.

    A coloured container holds the track details and the playback buttons. The
    view is restricted to listeners currently in the player's voice channel.

    :class:`~tools.views.PinnedRenderLocale` first in the bases, so the panel's
    BODY keeps the language it was built in no matter who re-renders it: this one
    public message is edited by every listener's clicks, by the 60s progress tick
    and by the track-change repost, and those carry three different locales (the
    clicker's, none, none). ``Music._send_controller`` builds it inside the guild
    locale; the clicker's own locale still applies to the EPHEMERAL replies the
    button callbacks send, which is the only text only they read.

    The one thing that DOES move the pin is a track change
    (:meth:`_repin_to_guild_locale`, called only from
    :meth:`_rerender_for_track`): this is an event surface, so its language is
    the guild's, and an admin running ``/language`` has to reach a panel that is
    never reposted. Between two tracks the pin holds, so no click and no tick can
    reintroduce the flip-flop.
    """

    def __init__(
        self,
        cog: "Music",
        player: Player,
        *,
        track: typing.Optional[sonolink.models.Playable] = None,
        timeout=None,
    ) -> None:
        # timeout=None so the controls never die mid-track (a long song or a
        # livestream fires no track_start to refresh the timer). The controller
        # is explicitly stopped + deleted on track change, idle teardown and
        # disconnect, so it never lingers.
        super().__init__(timeout=timeout)
        self.cog = cog
        self.player = player
        # Fallback track for the first render only. sonolink's Player.play() sets
        # player.current after its REST update returns, but Lavalink's track_start
        # arrives over the websocket first, so a controller built straight off
        # that event would see player.current is None. Render from the event's
        # track until player.current catches up (see _build).
        self._track = track
        self.message: typing.Optional[discord.Message] = None
        # Identifier of the track this panel's message currently RENDERS, set by
        # _build. _send_controller compares an incoming track_start against THIS
        # (not player.current, which has already advanced to the new track by the
        # time its event lands) to tell a reconnect re-fire from a real change.
        self._rendered_id: typing.Optional[str] = None
        # The last action on screen, for the same decision.
        self._shown_action: typing.Optional[tuple] = None
        # What the progress line last RENDERED, as a (segment, minute) key. The
        # idle tick compares the live key against this one and stands down when
        # nothing would visibly change, so an unmoved bar posts no edit. None
        # until the first _build, and while nothing is playing.
        self._progress_key: typing.Optional[typing.Tuple[int, int]] = None
        # Accent colour of the container, drawn ONCE per track (see _accent_for).
        # The progress bar makes this panel re-render on the idle tick, and a
        # fresh random colour on every build would make the panel blink every 60s.
        self._accent_id: typing.Optional[str] = None
        self._accent_colour: typing.Optional[int] = None
        # Address of the picture on screen, None without one.
        self.cover: typing.Optional[str] = None
        # When this view was created; _send_controller only keeps a very recent
        # controller on a same-track re-fire (a reconnect re-fire arrives within
        # seconds), so a later same-track start (loop mode) still re-posts.
        self.created_at = time.monotonic()
        # One edit at a time, and at most one redraw waiting behind it: Discord allows a
        # few edits in five seconds, and every button asks for one.
        self._edits = asyncio.Lock()
        self._redraw_waits = self._redraw_keeps = False
        self._build()

    def _make_button(
        self,
        handler: typing.Callable[
            [discord.Interaction], typing.Awaitable[None]
        ],
        **kwargs: typing.Any,
    ) -> _ControllerButton:
        # The same name at every redraw: a list opened or a button pressed just before
        # one would otherwise be unknown when it reaches the bot. What acts on the song
        # itself is named after it: pressed too late, it must not act on the next one.
        name = f"panel:{handler.__name__}"
        if handler.__name__ in _ON_THIS_SONG:
            name += f":{self._song}"
        return _ControllerButton(handler, custom_id=name, **kwargs)

    def _row(self, *buttons: tuple) -> discord.ui.ActionRow:
        """A row of ``(handler, label, emoji[, style[, disabled]])`` buttons."""
        return discord.ui.ActionRow(
            *(
                self._make_button(
                    handler,
                    label=label,
                    emoji=emoji,
                    style=more[0] if more else _GREY,
                    disabled=len(more) > 1 and more[1],
                )
                for handler, label, emoji, *more in buttons
            )
        )

    def _add_button(self, style: discord.ButtonStyle = _GREY) -> _ControllerButton:
        """The one button that also makes sense with nothing playing."""
        return self._make_button(
            self._add_song,
            label=_("Add"),
            emoji="🎵",  # a plus sign is dark: lost on a grey button
            style=style,
        )

    def _accent_for(self, track_id: typing.Optional[str]) -> int:
        """The container's accent colour, stable for as long as the track is.

        A fresh :func:`random_colour` per build was fine when every build followed
        a user action, but the progress bar re-renders this panel on the 60s idle
        tick: re-drawing then would recolour the container roughly once a minute
        under an unchanged song (a blinking panel). The colour is therefore drawn
        once per rendered track and reused until the track identity changes.
        """
        if self._accent_colour is None or track_id != self._accent_id:
            self._accent_id = track_id
            self._accent_colour = random_colour()
        return self._accent_colour

    def _compose(self, *, keep_rendered_id: bool = False, over: bool = False) -> None:
        """(Re)assemble the layout from the player's current state.

        ``over``: the session has just ended, no button would answer any more.

        ``keep_rendered_id`` leaves :attr:`_rendered_id` untouched. The progress
        tick passes it: ``_rendered_id`` is an INPUT of decide_controller_action
        (the identity of the track on screen when a track_start arrives), and a
        clock refresh must never move that dedup state - a tick landing in the
        window where player.current has advanced but the new track's track_start
        has not reached the cog would otherwise re-key the panel onto the incoming
        track and turn the genuine change into a keep/repost. The bar has its own
        change key (:attr:`_progress_key`), so it needs nothing from this one.
        """
        self.clear_items()
        self.cover = None

        # player.current wins once sonolink has set it; self._track only covers
        # the brief window during a cold restore / track change where the
        # websocket track_start beat play()'s REST update and current is None.
        # Compared to None, never by truthiness: a zero-length Playable is
        # falsy (sonolink's __len__, no __bool__), so `or` would wrongly fall
        # through to the stale self._track while a real zero-length track plays.
        current = self._starting()
        if current is None:
            current = self.player.current
        track = current if current is not None else self._track
        self._song = playerinfo.song_id(track)
        # Record what this render actually shows so _send_controller can tell a
        # same-track re-fire from a genuine change without consulting the live
        # player.current (which advances ahead of the track_start event).
        if not keep_rendered_id:
            self._rendered_id = getattr(track, "identifier", None)
        if track is None:
            self._progress_key = None
            ended = discord.ui.Container(
                discord.ui.TextDisplay(
                    _("Nothing is playing right now. Start something with `/play`.")
                    if over
                    else _("Nothing is playing right now.")
                ),
                accent_colour=self._accent_for(None),
            )
            last = actions.last_line(self.player)
            if last is not None:
                ended.add_item(discord.ui.TextDisplay(last))
            if not over:
                ended.add_item(discord.ui.ActionRow(self._add_button(_GREEN)))
            self.add_item(ended)
            return

        container = discord.ui.Container(
            accent_colour=self._accent_for(getattr(track, "identifier", None))
        )

        # BOTH halves of this link are third-party text: on an HTTP-source track
        # the title is ICY / ID3 metadata written by whoever hosts the file, and
        # the uri is the URL the requester typed (urlguard vets where it POINTS,
        # not what it spells). Escaping only the label left the breakout wide
        # open through the target - a url may contain ``)``, which ends the link,
        # and everything after it is markup of their choosing. So the label goes
        # through link_label (flattened, brackets escaped, clipped before the
        # escape) and the target through link_target, which cannot come back
        # containing a ``)``; a target it refuses drops to the plain-text branch,
        # which takes the same label treatment so the two cannot drift.
        title = safetext.link_label(track.title, limit=256)
        target = safetext.link_target(track.uri)
        header = f"## [{title}]({target})" if target else f"## {title}"
        texts = [
            discord.ui.TextDisplay(header),
            discord.ui.TextDisplay(
                _("by **{author}**").format(
                    author=safetext.public_echo(track.author, limit=120)
                )
            ),
        ]
        self.cover = _cover_url(self.player, track)
        # What a screen reader says of the cover.
        spoken = f"{track.title} - {track.author}"[:COVER_TEXT_MAX]
        if (
            self.cover is not None
            and _is_wide(self.cover)
            and getattr(self.player, "large_cover", True)
        ):
            picture = discord.MediaGalleryItem(self.cover, description=spoken)
            texts.insert(0, discord.ui.MediaGallery(picture))
        else:
            texts.insert(0, discord.ui.TextDisplay(_("### 🎵 Now Playing")))
            if self.cover is not None:
                texts = [
                    discord.ui.Section(
                        *texts,
                        accessory=discord.ui.Thumbnail(self.cover, description=spoken),
                    )
                ]
        for item in texts:
            container.add_item(item)
        # Recommendation notice: only when THIS track came from autoplay, so a
        # user-queued track never claims to be a pick. sonolink stamps the flag on
        # every autoplay-sourced track (see is_autoplay_track).
        if is_autoplay_track(track):
            container.add_item(
                discord.ui.TextDisplay("-# ✨ " + _("Picked by Autoplay."))
            )

        # Progress line, refreshed by the renders this panel already does plus
        # the 60s idle tick (see refresh_progress) - never by a timer of its own.
        duration_ms = track_duration_ms(track)
        position_ms = self._position_ms()
        self._progress_key = progress_state(position_ms, duration_ms)
        container.add_item(
            discord.ui.TextDisplay(render_progress_line(position_ms, duration_ms))
        )

        status = _("⏸ Paused") if self.player.paused else _("▶ Playing")
        mode = self.player.queue.mode
        if mode == sonolink.QueueMode.LOOP_ALL:
            loop_state = _("On (queue)")
        elif mode == sonolink.QueueMode.LOOP:
            loop_state = _("On (track)")
        else:
            loop_state = _("Off")
        # No duration here: the progress line above already states it (or LIVE).
        state = " · ".join(
            (
                status,
                f"🔊 `{self.player.volume}%`",
                f"{'🔂' if mode == sonolink.QueueMode.LOOP else '🔁'} {loop_state}",
            )
        )

        meta = []
        requester_id = getattr(track.extras, "requester", None)
        if requester_id:
            meta.append(
                _("**Requested by:** <@{requester_id}>").format(
                    requester_id=requester_id
                )
            )
        if self.player.dj is not None:
            meta.append(
                _("**Controls:** {dj} (DJ)").format(dj=self.player.dj.mention)
            )
        channel_name = self.player.channel.name if self.player.channel else "voice"
        meta.append(f"{E_VOICE} {channel_name}")
        station = self._station_genre()
        if station is not None:
            meta.append(
                _("**Station:** {emoji} {label}").format(
                    emoji=station.emoji, label=station.label
                )
            )
        preset = self._effect_preset()
        if preset is not None:
            meta.append(
                _("**Effect:** {emoji} {label}").format(
                    emoji=preset.emoji, label=preset.label
                )
            )
        about = discord.ui.TextDisplay(f"{state}\n{' · '.join(meta)}")
        if getattr(self.player, "player_page", False):
            # Beside the text: the three rows of buttons are full.
            about = discord.ui.Section(
                about,
                accessory=self._make_button(
                    self._open_page, label=_("Player"), emoji="📺", style=_GREY
                ),
            )
        container.add_item(about)

        container.add_item(discord.ui.Separator())

        upcoming = self.player.queue.tracks
        if upcoming:
            lines = "\n".join(
                "`{i}.` {title} `{duration}`".format(
                    i=i,
                    title=safetext.public_echo(t.title, limit=60),
                    duration=format_duration(t),
                )
                for i, t in enumerate(upcoming[:5], 1)
            )
            if len(upcoming) > 5:
                lines += _("\n`+{count}` more in the queue").format(
                    count=len(upcoming) - 5
                )
            up_next = _("**Up Next ({count})**\n{lines}").format(
                count=len(upcoming), lines=lines
            )
        elif _autoplay_on(self.player) and mode == sonolink.QueueMode.NORMAL:
            up_next = _("**Up Next**\nNothing queued. Autoplay picks the next song.")
        else:
            up_next = _(
                "**Up Next**\nNothing queued. Add a song to keep the music going!"
            )
        container.add_item(discord.ui.TextDisplay(up_next))

        container.add_item(discord.ui.Separator())

        # The song itself, the way any player lays it out. The signs everybody knows
        # go without a word: on a phone the names made nine rows of buttons.
        paused = self.player.paused
        fixed = duration_ms is None  # a live stream has nowhere to move to
        # A song Autoplay just found has not pushed the last one to the history yet.
        first = not can_go_previous(self.player) and self._starting() is None
        container.add_item(
            self._row(
                (self._back, None, "⏮️", _GREY, first),
                (self._rewind, _("-15 s"), None, _GREY, fixed),
                (self._resume, None, "▶️", _GREEN)
                if paused
                else (self._pause, None, "⏸️"),
                (self._forward, _("+15 s"), None, _GREY, fixed),
                (self._skip, None, "⏭️"),
            )
        )
        # Then how it plays: green while on, the house style.
        looping = mode != sonolink.QueueMode.NORMAL
        container.add_item(
            self._row(
                (self._volume_down, None, "🔉", _GREY, self.player.volume <= 0),
                (
                    self._volume_up,
                    None,
                    "🔊",
                    _GREY,
                    self.player.volume >= VOLUME_BUTTON_MAX,
                ),
                (
                    self._loop_cycle,
                    _("Loop"),
                    "🔂" if mode == sonolink.QueueMode.LOOP else "🔁",
                    _GREEN if looping else _GREY,
                ),
                (self._shuffle, _("Shuffle"), "🔀", _GREY, len(upcoming) < 2),
                (
                    self._autoplay_toggle,
                    _("Autoplay"),
                    "✨",
                    _GREEN if _autoplay_on(self.player) else _GREY,
                ),
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                self._make_button(
                    self._show_queue,
                    label=_("Queue"),
                    emoji="📜",
                    style=_GREY,
                ),
                self._add_button(),
                self._make_button(
                    self._favorite, label=_("Favorite"), emoji="⭐", style=_GREY
                ),
                self._make_button(
                    self._effects, label=_("Effects"), emoji="🎛️", style=_GREY
                ),
                self._make_button(
                    self._disconnect,
                    label=_("Disconnect"),
                    emoji="⏹️",
                    style=discord.ButtonStyle.danger,
                ),
            )
        )

        if upcoming:
            container.add_item(
                discord.ui.ActionRow(
                    _QueueTrackSelect(
                        self._jump,
                        upcoming[:SELECT_OPTIONS_MAX],
                        0,
                        placeholder=_("Play a song from the queue..."),
                        custom_id="panel:list",
                    )
                )
            )

        # Radio mode only: the DJ-gated station picker. Shown solely while a
        # radio session is live (a genre key is set); it disappears the moment a
        # user plays an explicit query and the session turns normal.
        if station is not None:
            container.add_item(
                discord.ui.ActionRow(_StationSelect(self, station.key))
            )

        self._shown_action = getattr(self.player, "last_action", None)
        last = actions.last_line(self.player)
        if last is not None:
            container.add_item(discord.ui.TextDisplay(last))

        self.add_item(container)

    def _station_genre(self) -> typing.Optional["vibes.Genre"]:
        """The active station's Genre, or None outside radio mode.

        Guards against a stale key by validating it against the catalog, so a
        removed genre simply drops the station UI rather than rendering blanks.
        """
        key = getattr(self.player, "radio_genre", None)
        return vibes.GENRES_BY_KEY.get(key) if key else None

    def _effect_preset(self) -> typing.Optional["effects.Preset"]:
        """The active audio-effect preset, or None when no effect is set.

        Off (or an unknown/stale key) renders no line - only a real, active
        effect earns the controller's "Effect:" row. Guards against a retired key
        the same way :meth:`_station_genre` guards a removed genre.
        """
        key = getattr(self.player, "effect_preset", None)
        if not key or key == effects.OFF_KEY:
            return None
        return effects.PRESETS_BY_KEY.get(key)

    def _starting(self) -> typing.Optional[typing.Any]:
        """The song that just started, while ``player.current`` is still the last one.

        A song from the queue is made the current one before it is played, but one
        Autoplay just found is not: the panel kept the old song until the next redraw.
        """
        starting = getattr(self.player, "starting", None)
        if starting is None or starting is self.player.current or self._track is None:
            return None
        # The event's own track is a copy without the Autoplay flag: draw the original.
        same = getattr(self._track, "encoded", None) == starting.encoded
        return starting if same else None

    def _position_ms(self) -> int:
        """Playback position of the player's current track, straight from sonolink.

        sonolink's ``Player.position`` already interpolates against its last node
        state update (and freezes while paused), so this reads it as-is: adding
        our own elapsed-time maths on top would double-extrapolate and race the
        bar ahead of the audio.

        Returns 0 while nothing is current - the panel is then rendering the
        fallback ``self._track`` (the track_start event beats ``play()``'s REST
        update), and ``player.position`` still belongs to the PREVIOUS track, so
        reading it would draw a nearly-full bar under a song that just began.

        This takes no track argument on purpose: apart from that moment, both
        callers render ``player.current`` itself. A caller that ever renders
        another track must not use this.
        """
        if self.player.current is None or self._starting() is not None:
            return 0
        position = getattr(self.player, "position", 0)
        return position if isinstance(position, int) else 0

    async def refresh_progress(self) -> bool:
        """Advance the progress bar in place, but only when it would change.

        Called by the cog's existing 60s idle tick - the feature adds NO timer of
        its own. The edit is skipped whenever the rendered key (segment index plus
        displayed minute) is unchanged, so a paused player, a live stream, or a
        long track sitting between segments costs nothing. Returns True when an
        edit was actually issued, which is what the tests assert against.

        Worst case is therefore one edit per playing player per minute: 200 active
        players bot-wide is ~3.3 edits/s spread over 200 distinct channels, far
        under the per-channel limits, and no new hot path is created.

        The re-render is explicitly dedup-neutral (``keep_rendered_id=True``): a
        clock refresh must leave decide_controller_action's inputs exactly as the
        last track_start left them, so the panel's keep/rerender/repost classing
        can never be decided by where a 60s tick happened to land.
        """
        if self.message is None:
            return False
        if self.player.current is None:
            return False
        key = progress_state(
            self._position_ms(), track_duration_ms(self.player.current)
        )
        if key == self._progress_key:
            return False
        await self._rerender(keep_rendered_id=True)
        return True

    def _disable_all(self) -> None:
        """Disable every control in the layout (walks nested ActionRows)."""
        for child in self.walk_children():
            if isinstance(child, (discord.ui.Button, discord.ui.Select)):
                child.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only allow members currently in the player's voice channel.

        The ``super()`` hop is :class:`~tools.views.LocaleLayoutView`: it
        installs the clicker's locale and refuses only the blacklisted, so the room gate
        below is unchanged - but its refusal, and every ``_()`` in the button
        callbacks it lets through, now render in that member's language.
        """
        if not await super().interaction_check(interaction):
            return False
        return await _ensure_in_voice(self.player, interaction)

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                log.exception("Failed to disable controller on timeout")

    async def _report_failure(self, interaction: discord.Interaction) -> None:
        """Best-effort error notice when a button callback raises."""
        await interactions.notify_failure(
            interaction, _("Something went wrong handling that action.")
        )

    def drop_cover(
        self, exc: discord.HTTPException, cover: typing.Optional[str]
    ) -> bool:
        """Redraw without ``cover``, which Discord may have refused; False without one.

        The picture is the only part a third party writes as is: better a panel
        without it than no panel.
        """
        if exc.status not in (400, 403) or cover is None:
            return False
        log.warning("Panel refused with its cover: %s", exc)
        if not hasattr(self.player, "refused_covers"):  # made before a ?reload
            self.player.refused_covers = set()
        self.player.refused_covers.add(cover)
        self._build(keep_rendered_id=True)
        return True

    async def _edit_message(self) -> None:
        """Send the current layout, a second time without the cover if refused."""
        cover = self.cover  # another render may change it during the edit
        for _attempt in range(2):
            try:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
                return
            except discord.HTTPException as exc:
                if _attempt or not self.drop_cover(exc, cover):
                    raise

    async def _rerender(self, *, keep_rendered_id: bool = False) -> None:
        """Re-render the now-playing layout in place so it reflects new state.

        ``keep_rendered_id`` is forwarded to :meth:`_build`; only the progress
        tick sets it, so a button-driven refresh keeps recording what it drew.
        """
        if self.message is None or self.player.current is None:
            return
        if self._redraw_waits:  # that one will draw what is true by then
            self._redraw_keeps = self._redraw_keeps and keep_rendered_id
            return
        self._redraw_waits, self._redraw_keeps = True, keep_rendered_id
        try:
            await self._edits.acquire()
        finally:
            self._redraw_waits = False
        try:
            if self.message is None or self.player.current is None:
                return
            self._build(keep_rendered_id=self._redraw_keeps)
            await self._edit_message()
        except discord.NotFound:
            # Deleted by hand: the next song posts a new one, and until then
            # nothing may count on this panel to tell the room anything.
            log.debug("The now-playing panel is gone")
            self.message = None
        except discord.HTTPException:
            log.exception("Failed to refresh the controller view")
        finally:
            self._edits.release()

    async def _repin_to_guild_locale(self) -> None:
        """Re-read the guild's language and move the panel's pin onto it.

        Called from :meth:`_rerender_for_track` and NOWHERE else. This panel is
        an EVENT surface - a track starting posts it, not a person - so its
        language is the guild's, and an admin running ``/language`` mid-session
        changes what it should be saying. A track change is the one moment the
        whole body is redrawn anyway, which makes it the natural (and only safe)
        boundary to move the pin at: between two tracks the pin holds, so a click
        and the 60s progress tick still render in one language and the flip-flop
        :class:`~tools.views.PinnedRenderLocale` exists to kill cannot come back
        through this door.

        Best-effort and never raising: with no guild in hand, no bot, or an
        uncached guild, it leaves the pin exactly where it was. Keeping the
        language the message already speaks always beats
        ``resolve_guild_locale``'s English fallback.
        """
        guild_id = playerinfo.guild_id_of(self.player)
        bot = getattr(self.cog, "bot", None)
        if guild_id is None or bot is None:
            return
        guild = bot.get_guild(guild_id)
        if guild is None:
            return
        self._repin_render_locale(await i18n.resolve_guild_locale(bot, guild))

    async def _rerender_for_track(
        self, track: typing.Optional[sonolink.models.Playable]
    ) -> bool:
        """Re-render the panel in place for a just-started track; True on success.

        Unlike :meth:`_rerender` (a button-driven refresh that stands down when
        nothing is playing), this updates the fallback track FIRST so the render
        is correct even while player.current is still catching up - the
        track_start event beats play()'s REST update, so current may briefly be
        the OLD track or None, and rendering off the stale fallback is exactly the
        trap that keeps the panel on the previous track. Returns False when there
        is no bound message or the edit failed (the message was deleted out of
        band), so the caller can fall back to a fresh repost.
        """
        if self.message is None:
            return False
        self._track = track
        await self._repin_to_guild_locale()
        async with self._edits:
            if self.message is None:  # deleted by hand during the wait
                return False
            self._build()
            try:
                await self._edit_message()
            except discord.HTTPException:
                log.exception("Failed to re-render the controller for a new track")
                return False
        # This panel now shows a NEW track: restart the re-fire keep window from
        # here so a reconnect re-fire of THIS track (arriving seconds later) is
        # still kept without flicker, exactly as it would be for a freshly posted
        # panel. Without this the window kept measuring from the first track's
        # post, so a reconnect after any track change wrongly reposted.
        self.created_at = time.monotonic()
        return True

    async def show_ended(
        self, ended: typing.Optional[sonolink.models.Playable] = None
    ) -> None:
        """Say that nothing plays any more, in place of the song that just ended.

        ``ended`` leaves alone a panel that already shows another song: the start of
        the next one can reach the bot first.
        """
        if self.message is None or self.player.current is not None:
            return
        shown = self._rendered_id
        if shown is None or (
            ended is not None and shown != getattr(ended, "identifier", None)
        ):
            return
        self._track = None
        self._build()
        try:
            await self.message.edit(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.debug("Could not redraw an ended controller", exc_info=True)

    async def _pause(self, interaction: discord.Interaction) -> None:
        await self._set_paused(interaction, True)

    async def _resume(self, interaction: discord.Interaction) -> None:
        await self._set_paused(interaction, False)

    async def _set_paused(
        self, interaction: discord.Interaction, paused: bool
    ) -> None:
        """Do what the button said: two people pressing Pause must not cancel out."""
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await interactions.defer(interaction, surface="controller pause")
            await controls.set_paused(self.cog, self.player, interaction.user, paused)
            await self._rerender()
        except Exception:
            log.exception("Controller pause/resume failed")
            await self._report_failure(interaction)

    async def _skip(self, interaction: discord.Interaction) -> None:
        try:
            # Scaled vote-skip (lot P6): a non-exempt member in a room of more than
            # two humans opens (or joins) a public vote; the DJ, Manage-Server
            # members and tiny rooms keep the instant skip below, byte-identical.
            decision = await self.cog._request_skip(
                self.player, interaction.user, interaction.channel
            )
            if decision != voteskip.SKIP_INSTANT:
                await interaction.response.send_message(
                    voteskip.skip_ack(decision), ephemeral=True
                )
                return
            # With nothing queued, autoplay searches for the next song first.
            await interactions.defer(interaction, surface="controller skip")
            if not may_start(self.cog, self.player):
                await interactions.reply(interaction, slow_down())
                return
            result, _track = await self.cog._execute_skip(
                self.player, interaction.user
            )
            if result == voteskip.SKIP_RESULT_NONE:
                await interactions.reply(
                    interaction, _("There is nothing left to skip to.")
                )
        except Exception:
            log.exception("Controller skip failed")
            await self._report_failure(interaction)

    async def _back(self, interaction: discord.Interaction) -> None:
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            # Pre-check so the "nothing before this" case gets its own message; the shared cog seam does the replay so
            # both surfaces run one implementation. No _rerender here: the direct
            # play() fires a track_start that refreshes the controller through the
            # normal event path, exactly like skip.
            if not can_go_previous(self.player):
                await interaction.response.send_message(
                    _("There's no previous track to go back to."), ephemeral=True
                )
                return
            await interactions.defer(interaction, surface="controller back")
            if not may_start(self.cog, self.player):
                await interactions.reply(interaction, slow_down())
                return
            track = await self.cog._play_previous(self.player, interaction.user)
            if track is None:
                await interactions.reply(
                    interaction,
                    _("I can't go back - the previous track is no longer available."),
                )
        except Exception:
            log.exception("Controller back failed")
            await self._report_failure(interaction)

    async def _rewind(self, interaction: discord.Interaction) -> None:
        await self._seek_by(interaction, -SEEK_STEP_MS)

    async def _forward(self, interaction: discord.Interaction) -> None:
        await self._seek_by(interaction, SEEK_STEP_MS)

    async def _seek_by(self, interaction: discord.Interaction, step_ms: int) -> None:
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await interactions.defer(interaction, surface="controller seek")
            # The buttons are grey on a stream, but the song can have changed since.
            track = self.player.current
            if track_duration_ms(track) is None:
                await interactions.reply(
                    interaction,
                    _("I can't seek within a live stream.")
                    if track is not None
                    else _("There's nothing playing right now."),
                )
                return
            await controls.seek(
                self.cog,
                self.player,
                interaction.user,
                vibes.SeekTarget(relative=True, milliseconds=step_ms),
            )
            await self._rerender()
        except Exception:
            log.exception("Controller seek failed")
            await self._report_failure(interaction)

    async def _jump(
        self, interaction: discord.Interaction, index: int, track: typing.Any
    ) -> None:
        """Play the song picked in the panel's list."""
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await interactions.defer(interaction, surface="controller jump")
            if not may_start(self.cog, self.player):
                await interactions.reply(interaction, slow_down())
                return
            if (
                await play_queued(self.cog, self.player, index, track, interaction.user)
                is None
            ):
                await interactions.reply(
                    interaction, _("That track is no longer in the queue.")
                )
                await self._rerender()
        except Exception:
            log.exception("Controller jump failed")
            await self._report_failure(interaction)

    async def _volume_down(self, interaction: discord.Interaction) -> None:
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await interactions.defer(interaction, surface="controller volume")
            new_volume = max(0, self.player.volume - 10)
            await controls.set_volume(self.player, interaction.user, new_volume)
            await self._rerender()
        except Exception:
            log.exception("Controller volume-down failed")
            await self._report_failure(interaction)

    async def _volume_up(self, interaction: discord.Interaction) -> None:
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await interactions.defer(interaction, surface="controller volume")
            # Never snap a higher volume (set via the volume command, 0-1000)
            # back down.
            current = self.player.volume
            new_volume = max(current, min(VOLUME_BUTTON_MAX, current + 10))
            await controls.set_volume(self.player, interaction.user, new_volume)
            await self._rerender()
        except Exception:
            log.exception("Controller volume-up failed")
            await self._report_failure(interaction)

    async def _loop_cycle(self, interaction: discord.Interaction) -> None:
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await interactions.defer(interaction, surface="controller loop")
            # Off, the whole queue, this song, off again.
            mode = {
                sonolink.QueueMode.NORMAL: "all",
                sonolink.QueueMode.LOOP_ALL: "track",
            }.get(self.player.queue.mode, "off")
            controls.set_loop(self.player, interaction.user, mode)
            await self._rerender()
        except Exception:
            log.exception("Controller loop toggle failed")
            await self._report_failure(interaction)

    async def _autoplay_toggle(self, interaction: discord.Interaction) -> None:
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await interactions.defer(interaction, surface="controller autoplay")
            await controls.set_autoplay(
                self.cog, self.player, interaction.user, not _autoplay_on(self.player)
            )
            await self._rerender()
        except Exception:
            log.exception("Controller autoplay toggle failed")
            await self._report_failure(interaction)

    async def _shuffle(self, interaction: discord.Interaction) -> None:
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await interactions.defer(interaction, surface="controller shuffle")
            if not await controls.shuffle(self.cog, self.player, interaction.user):
                await interactions.reply(
                    interaction, _("Add a few more tracks before shuffling.")
                )
                return
            await self._rerender()
        except Exception:
            log.exception("Controller shuffle failed")
            await self._report_failure(interaction)

    async def _show_queue(self, interaction: discord.Interaction) -> None:
        try:
            view = QueueView(self.cog, self.player)
            await interaction.response.send_message(
                view=view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            # Bind the sent (ephemeral) message so an out-of-band add-track
            # refresh has something to edit; button clicks edit in place via the
            # component interaction and do not depend on this.
            view.message = await interaction.original_response()
        except Exception:
            log.exception("Controller queue failed")
            await self._report_failure(interaction)

    async def _add_song(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.send_modal(AddSongModal(self.cog, self))
        except Exception:
            log.exception("Controller add-song failed")
            await self._report_failure(interaction)

    async def _open_page(self, interaction: discord.Interaction) -> None:
        # The page checks everything by itself, the server's choice included.
        try:
            await interaction.response.launch_activity()
        except Exception:
            log.exception("Controller player page failed")
            await self._report_failure(interaction)

    async def _favorite(self, interaction: discord.Interaction) -> None:
        try:
            track = self.player.current
            if track is None:
                await interaction.response.send_message(
                    _("Nothing is playing to favourite right now."), ephemeral=True
                )
                return
            result = await self.cog.add_favourite(interaction.user.id, track)
            if result == "added":
                message = _("Added **{title}** to your favourites.").format(
                    title=track.title
                )
            elif result == "full":
                message = favourites_full(self.cog.bot, interaction.user.id)
                upsell = await premium_upsell.for_user_refusal(
                    self.cog.bot,
                    limit_key="favourites",
                    person_id=interaction.user.id,
                    already_top_tier=premium_upsell.is_user_already_top_tier(
                        self.cog.bot, interaction.user.id
                    ),
                    benefit=str(premium.USER_PREMIUM.max_favourites),
                )
                send_kwargs = {"ephemeral": True}
                if upsell is not None:
                    message = message + "\n" + upsell.line
                    view = upsell.view()
                    if view is not None:
                        send_kwargs["view"] = view
                await interaction.response.send_message(message, **send_kwargs)
                return
            else:
                message = _("**{title}** is already in your favourites.").format(
                    title=track.title
                )
            await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            log.exception("Controller favourite failed")
            await self._report_failure(interaction)

    async def _disconnect(self, interaction: discord.Interaction) -> None:
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            waiting = len(self.player.queue.tracks)
            if waiting:
                question = ngettext(
                    "Disconnect and clear {count} song from the queue?",
                    "Disconnect and clear {count} songs from the queue?",
                    waiting,
                ).format(count=waiting)
                await _LeaveView(self.cog, self.player).send(interaction, question)
                return
            await interactions.defer(interaction, surface="controller disconnect")
            await self._leave(interaction.user)
            none = discord.AllowedMentions.none()
            try:
                await interaction.edit_original_response(view=self, allowed_mentions=none)
            except discord.HTTPException:
                # The click was not acknowledged in time: these buttons are dead,
                # and nothing else will ever draw this message again.
                if self.message is None:
                    raise
                await self.message.edit(view=self, allowed_mentions=none)
        except Exception:
            log.exception("Controller disconnect failed")
            await self._report_failure(interaction)

    async def _leave(self, actor: typing.Any) -> None:
        """End the session, and have the panel say so, and by whom, once drawn."""
        await controls.leave(self.cog, self.player, actor, keep_panel=True)
        self.stop()
        self._track = None
        self._build(over=True)

    async def _effects(self, interaction: discord.Interaction) -> None:
        """Open the ephemeral effect picker (keeps the controller budget flat).

        A private one-select card is sent to the clicker instead of adding a
        select row to the shared controller, so the panel stays identical for
        everyone. The picker's own callback re-checks same-voice and runs the
        cog's quota-gated apply seam.
        """
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            await EffectsView(self.cog, self.player).send(interaction)
        except Exception:
            log.exception("Controller effects launch failed")
            await self._report_failure(interaction)

    async def _change_station(self, interaction: discord.Interaction, key: str) -> None:
        """Zap the station to ``key``: DJ-gated, replaces playback with the genre.

        The base same-voice ``interaction_check`` has already run. This adds a
        short debounce (a zap is expensive) and the DJ gate - only the session
        DJ or a member with Manage Server may change the station - then runs the
        shared replace sequence (:meth:`Music._apply_genre` with ``replace=True``)
        and confirms ephemerally. When no DJ is assigned (e.g. a restored session
        whose DJ left the guild), the gate is open to the channel's listeners, unless
        24/7 is on and the server set a DJ role.
        """
        try:
            if not await _check_station_debounce(interaction):
                return

            # Same single DJ/mod decision as every other control; the station keeps
            # its own specific refusal wording when there is a DJ to name.
            user = interaction.user
            if not await self.cog._can_control(self.player, user):
                dj = self.player.dj
                await interaction.response.send_message(
                    control_refusal(self.player)
                    if dj is None
                    else _("Only the DJ ({dj}) can change the station.").format(
                        dj=dj.mention
                    ),
                    ephemeral=True,
                )
                return

            genre = vibes.GENRES_BY_KEY.get(key)
            if genre is None:
                await interaction.response.send_message(
                    _("That vibe isn't available right now."), ephemeral=True
                )
                return

            await interaction.response.defer(ephemeral=True)
            with actions.noting(self.player, user, "station") as undo:
                _tier, tracks = await self.cog._apply_genre(
                    self.player, genre, user.id, replace=True
                )
                if not tracks:
                    undo()
            if not tracks:
                await interaction.followup.send(
                    _("I couldn't find any {genre} tracks right now.").format(
                        genre=genre.label
                    ),
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                _("Switched to the {genre} station ({count} track(s)).").format(
                    genre=genre.label, count=len(tracks)
                ),
                ephemeral=True,
            )
        except Exception:
            log.exception("Controller station change failed")
            await self._report_failure(interaction)


class _EffectsSelect(discord.ui.Select):
    """The audio-effect picker shown in the controller's ephemeral effects card.

    One option per preset in catalog order; the active preset (or Off when none
    is set) is preselected. Choosing one re-checks same-voice, then delegates to
    the cog's quota-gated apply seam and confirms ephemerally.
    """

    def __init__(self, cog: "Music", player: Player) -> None:
        self._cog = cog
        self._player = player
        super().__init__(
            placeholder=_("Pick an effect..."),
            min_values=1,
            max_values=1,
            options=effect_select_options(getattr(player, "effect_preset", None)),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            if not await _ensure_in_voice(self._player, interaction):
                return
            if not await _ensure_can_control(self._cog, self._player, interaction):
                return
            # The effect and the panel take a few round trips.
            await interactions.defer(interaction, surface="effect picker")
            if self.view is not None:
                # Each click opens 15 more minutes in which the menu can be greyed out.
                self.view.origin = interaction
            guild = getattr(self._player.channel, "guild", None)
            if guild is None:
                await interactions.reply(
                    interaction, _("The player is no longer active.")
                )
                return
            message = await self._cog._run_effect_change(
                self._player, guild.id, interaction.user, self.values[0]
            )
            await interactions.reply(interaction, message)
        except Exception:
            log.exception("Effect select failed")
            await interactions.notify_failure(interaction)


def favourites_full(bot: typing.Any, user_id: int) -> str:
    most = premium.resolve_user_limits(bot, user_id).max_favourites
    return _("Your favourites are full (max {max}). Remove some first.").format(max=most)


class _LeaveView(PrivateView):
    """Asks before the Disconnect button throws the waiting songs away."""

    def __init__(self, cog: "Music", player: Player) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.player = player
        self.add_item(
            _ControllerButton(
                self._confirm,
                label=_("Disconnect"),
                emoji="⏹️",
                style=discord.ButtonStyle.danger,
            )
        )
        self.add_item(_ControllerButton(self._cancel, label=_("Cancel"), style=_GREY))

    async def _confirm(self, interaction: discord.Interaction) -> None:
        try:
            # Meanwhile the session can have ended, or its opener have left it.
            if not await _ensure_in_voice(self.player, interaction):
                return
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            self.stop()
            none = discord.AllowedMentions.none()
            await interactions.defer(interaction, surface="controller disconnect")
            panel = self.player.controller  # the one on screen now
            if panel is None:
                await controls.leave(self.cog, self.player, interaction.user)
            else:
                await panel._leave(interaction.user)
            if panel is not None and panel.message is not None:
                try:
                    await panel.message.edit(view=panel, allowed_mentions=none)
                except discord.HTTPException:  # deleted by hand
                    log.debug("No panel left to close", exc_info=True)
            await interaction.edit_original_response(
                content=_("Disconnected from the voice channel."),
                view=None,
                allowed_mentions=none,
            )
        except Exception:
            log.exception("Confirmed disconnect failed")
            await interactions.notify_failure(interaction)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=_("Cancelled."),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class EffectsView(PrivateView):
    """Ephemeral one-select card for choosing an audio effect.

    Sent privately from the controller's Effects button, so it needs no author
    gate (only the clicker sees it) and no persistence (it lives for the
    interaction). The select re-checks same-voice before applying.
    """

    def __init__(self, cog: "Music", player: Player, *, timeout: float = 600) -> None:
        super().__init__(timeout=timeout)
        self.add_item(_EffectsSelect(cog, player))
        self.add_item(_SaveDefaultEffectButton(cog, player))


class _SaveDefaultEffectButton(discord.ui.Button):
    """Save the effect currently on the player as the server default (Yasuho+)."""

    def __init__(self, cog: "Music", player: Player) -> None:
        self._cog = cog
        self._player = player
        super().__init__(
            label=_("Save as server default"),
            style=discord.ButtonStyle.secondary,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            guild = interaction.guild
            if guild is None:
                return
            # Answer the 3 s clock before the settings write.
            await interaction.response.defer(ephemeral=True)
            key = getattr(self._player, "effect_preset", None) or effects.OFF_KEY
            text, view = await self._cog._request_default_effect(
                self._player, guild, interaction.user, key
            )
            kwargs = {"view": view} if view is not None else {}
            await interaction.followup.send(text, ephemeral=True, **kwargs)
        except Exception:
            log.exception("Save default effect failed")
            await interactions.notify_failure(interaction)


class _ModalPlayContext:
    """A minimal ``commands.Context`` stand-in for the vibe search modal.

    It exposes exactly the attributes :meth:`Music._play_query` reads - ``author``,
    ``channel``, ``guild``, ``voice_client`` and an awaitable ``send`` - so a modal
    submit runs the byte-identical ``/play <query>`` body without a real Context (a
    modal submit interaction cannot build one). The modal defers ephemerally before
    handing this over, so ``send`` posts ephemeral followups and the search
    feedback stays self-contained.
    """

    def __init__(self, interaction: discord.Interaction) -> None:
        self._interaction = interaction
        self.author = interaction.user
        self.channel = interaction.channel
        self.guild = interaction.guild

    @property
    def voice_client(self) -> typing.Optional[sonolink.Player]:
        return self.guild.voice_client if self.guild is not None else None

    async def send(
        self, content: typing.Optional[str] = None, **kwargs: typing.Any
    ) -> typing.Optional[discord.WebhookMessage]:
        kwargs.setdefault("ephemeral", True)
        # Only its reader sees it, and followup.send has no such option.
        kwargs.pop("delete_after", None)
        return await self._interaction.followup.send(content, **kwargs)


class _JoinCardContext:
    """The same stand-in for a song a :class:`JoinVoiceCard` kept.

    ``send`` rewrites the card, so its member reads the outcome where they were
    told to join.
    """

    def __init__(self, card: "JoinVoiceCard", member: discord.Member) -> None:
        self._card = card
        self.author = member
        self.channel = card.song.home
        self.guild = member.guild

    @property
    def voice_client(self) -> typing.Optional[sonolink.Player]:
        return self.guild.voice_client

    async def send(self, content: str, **_kwargs: typing.Any) -> None:
        await self._card.show(content)


class _GenreSelect(discord.ui.Select):
    """The eight-genre picker; choosing one starts or extends that genre's mix."""

    def __init__(self, card: "VibeCard") -> None:
        self._card = card
        options = [
            discord.SelectOption(
                label=genre.label,
                value=genre.key,
                description=_(genre.description),
                emoji=genre.emoji,
            )
            for genre in vibes.GENRE_CATALOG
        ]
        super().__init__(
            placeholder=_("Pick a vibe..."),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await self._card._pick_genre(interaction, self.values[0])
        except Exception:
            log.exception("Vibe card genre select failed")
            await interactions.notify_failure(interaction)


async def _check_station_debounce(interaction: discord.Interaction) -> bool:
    """Gate a station-select click behind the per-user debounce.

    Returns True when the click may proceed; otherwise sends an ephemeral 'slow
    down' and returns False. The window is touched only on an allowed click, so a
    burst of denied clicks never extends it - the same shape as the AniList feed's
    action debounce.
    """
    if _STATION_DEBOUNCE.is_active(interaction.user.id):
        await interaction.response.send_message(
            _("You are changing the station too fast - give it a moment."),
            ephemeral=True,
        )
        return False
    _STATION_DEBOUNCE.touch(interaction.user.id)
    return True


class _QueueTrackSelect(discord.ui.Select):
    """Picker of queued tracks: the queue view's CURRENT page, or the panel's next ones.

    Values are ABSOLUTE queue indexes rendered as strings, so the number the
    member reads on the line ("12. Song") and the index the action acts on are
    the same number, and the option order matches the listing exactly. The
    rendered ``Playable`` travels with the pick (``_tracks``) so the action can
    re-check that the slot still holds THAT track before touching anything.

    Rebuilt from scratch on every render (never persisted), the same shape as the
    reminders card's cancel select.
    """

    def __init__(
        self,
        picked: typing.Callable[
            [discord.Interaction, int, typing.Any], typing.Awaitable[None]
        ],
        tracks: typing.Sequence[typing.Any],
        start: int,
        *,
        placeholder: str,
        custom_id: str = discord.utils.MISSING,
    ) -> None:
        self._picked = picked
        # value -> the exact track object this option was rendered from.
        self._tracks: typing.Dict[str, typing.Any] = {}
        options = []
        for offset, track in enumerate(tracks):
            index = start + offset
            # With the song: the list on somebody's screen can be older than this one.
            value = f"{index}:{playerinfo.song_id(track)}"
            self._tracks[value] = track
            options.append(
                discord.SelectOption(
                    label=truncate(
                        "{index}. {title}".format(index=index + 1, title=track.title),
                        SELECT_TEXT_MAX,
                    ),
                    value=value,
                    description=truncate(
                        _("by {author} - {duration}").format(
                            author=track.author, duration=format_duration(track)
                        ),
                        SELECT_TEXT_MAX,
                    ),
                )
            )
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options,
            custom_id=custom_id,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            value = self.values[0]
            if value not in self._tracks:  # that song moved up since, or is gone
                song = value.partition(":")[2]
                value = next(
                    (each for each in self._tracks if each.partition(":")[2] == song),
                    value,
                )
            index = int(value.partition(":")[0])
            await self._picked(interaction, index, self._tracks.get(value))
        except Exception:
            log.exception("Queue track select failed")
            await interactions.notify_failure(interaction)


class _QueueTrackActions(PrivateView):
    """The ephemeral Jump / Remove panel for one picked queue entry.

    Deliberately a two-button panel instead of a yes/no confirm per action: the
    pick itself changes nothing, so ONE ephemeral message carries both offers and
    the member's second click IS the confirmation. Either action costs exactly two
    clicks, and a mis-pick fires nothing.

    Only the picker can see the panel (it is ephemeral), so no author gate is
    needed; the room gate IS re-run here because minutes can pass before a button
    is pressed, and the DJ gate is re-run inside each action on the owning view -
    browse stays open, destructive stays gated.
    """

    def __init__(
        self,
        owner: "QueueView",
        index: int,
        track: typing.Any,
        *,
        timeout: float = 60,
    ) -> None:
        super().__init__(timeout=timeout)
        self._owner = owner
        self.track_index = index
        self.track = track
        self.add_item(
            _ControllerButton(
                self._jump,
                label=_("Play now"),
                emoji="⏭️",
                style=discord.ButtonStyle.primary,
            )
        )
        self.add_item(
            _ControllerButton(
                self._remove,
                label=_("Remove"),
                emoji="🗑️",
                style=discord.ButtonStyle.danger,
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Same room gate as the queue view itself, re-checked at action time.

        ``super()`` is :class:`~tools.views.LocaleView`, which only installs the
        clicker's locale and refuses only the blacklisted: the gate itself is untouched.
        """
        if not await super().interaction_check(interaction):
            return False
        return await _ensure_in_voice(self._owner.player, interaction)

    async def _jump(self, interaction: discord.Interaction) -> None:
        # Only a completed action closes the panel: a refusal (not the DJ, track
        # gone) leaves the buttons live so the member can retry or pick Remove.
        if await self._owner._jump(interaction, self.track_index, self.track):
            self.stop()

    async def _remove(self, interaction: discord.Interaction) -> None:
        if await self._owner._remove(interaction, self.track_index, self.track):
            self.stop()


class QueueView(PinnedRenderLocale, LocaleLayoutView):
    """The upcoming queue as a paginated Components V2 layout.

    A single accent :class:`~discord.ui.Container` in the controller's house
    style: a "Queue" heading, the now-playing line, the upcoming tracks paged
    ten at a time, a per-page "Manage a track..." select and one action row
    (Prev / Next / Shuffle / Add track / Clear queue). Like the controller it is
    a room surface, not an author-gated panel - any listener in the player's voice
    channel may drive it (see :func:`_ensure_in_voice`).

    Paging stays open to the room; every path that can CHANGE playback or the
    queue goes through :func:`_ensure_can_control`. That includes OPENING the
    manage select: both offers on the panel it opens (jump, remove) are
    destructive, so the DJ gate is answered on the pick rather than after a
    wasted ephemeral. It is then re-checked inside each action (jump, remove,
    shuffle, clear), which stays the authoritative point, and every mutation is
    followed by a fresh snapshot so a restart restores what the room can see.

    Every render re-reads ``player.queue.tracks`` live, so the view never shows
    stale state after an add or a clear, and the page index is re-clamped by
    :func:`queue_page` whenever the queue shrinks under the viewer.

    :class:`~tools.views.PinnedRenderLocale`: ``?queue`` posts this PUBLICLY and
    any listener may page it, so without the pin the one message would swap
    language every time a member with a different locale pressed Next. The pin
    is taken at construction, i.e. the poster's locale for the public card and
    the clicker's for the ephemeral copy the controller's Queue button opens -
    each correct for its own audience.
    """

    def __init__(self, cog: "Music", player: Player, *, timeout: float = 180) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.player = player
        self.page = 0
        self.message: typing.Optional[discord.Message] = None
        self._build()

    def _make_button(
        self,
        handler: typing.Callable[
            [discord.Interaction], typing.Awaitable[None]
        ],
        **kwargs: typing.Any,
    ) -> _ControllerButton:
        return _ControllerButton(handler, **kwargs)

    def _compose(self) -> None:
        """(Re)assemble the layout from the player's live queue state."""
        self.clear_items()
        container = discord.ui.Container(accent_colour=random_colour())

        container.add_item(discord.ui.TextDisplay(_("### 🎶 Queue")))

        current = self.player.current
        if current is not None:
            container.add_item(
                discord.ui.TextDisplay(
                    _("**Now Playing:** {title} by `{author}` `{duration}`").format(
                        title=safetext.public_echo(current.title, limit=120),
                        author=safetext.code_span(current.author, limit=120),
                        duration=format_duration(current),
                    )
                )
            )
        else:
            container.add_item(
                discord.ui.TextDisplay(_("**Now Playing:** Nothing right now."))
            )
        container.add_item(discord.ui.Separator())

        upcoming = self.player.queue.tracks
        total = len(upcoming)
        self.page, total_pages, start, end = queue_page(total, self.page)

        if total == 0:
            container.add_item(
                discord.ui.TextDisplay(
                    _("The queue is empty. Add a track to keep the music going!")
                )
            )
        else:
            lines = [
                _("{index}. {title} by {author} ({duration})").format(
                    index=index,
                    title=safetext.public_echo(track.title, limit=60),
                    author=safetext.public_echo(track.author, limit=60),
                    duration=format_duration(track),
                )
                for index, track in enumerate(upcoming[start:end], start=start + 1)
            ]
            container.add_item(discord.ui.TextDisplay("\n".join(lines)))
            container.add_item(
                discord.ui.TextDisplay(
                    _("-# Page {page}/{pages} - {count} track(s)").format(
                        page=self.page + 1, pages=total_pages, count=total
                    )
                )
            )
        container.add_item(discord.ui.Separator())

        # The per-track picker lists exactly the lines above it (same slice, same
        # numbering) and is omitted entirely when there is nothing to manage.
        if total:
            container.add_item(
                discord.ui.ActionRow(
                    _QueueTrackSelect(
                        self._manage,
                        upcoming[start:end],
                        start,
                        placeholder=_("Manage a track..."),
                    )
                )
            )

        single_page = total_pages <= 1
        has_queued = queued_track_count(self.player.queue) > 0
        container.add_item(
            discord.ui.ActionRow(
                self._make_button(
                    self._prev,
                    label=_("Prev"),
                    emoji="◀️",
                    style=discord.ButtonStyle.secondary,
                    disabled=single_page or self.page <= 0,
                ),
                self._make_button(
                    self._next,
                    label=_("Next"),
                    emoji="▶️",
                    style=discord.ButtonStyle.secondary,
                    disabled=single_page or self.page >= total_pages - 1,
                ),
                self._make_button(
                    self._shuffle,
                    label=_("Shuffle"),
                    emoji="\U0001f500",
                    style=discord.ButtonStyle.secondary,
                    disabled=total < 2,
                ),
                self._make_button(
                    self._add,
                    label=_("Add track"),
                    emoji="🎵",
                    style=discord.ButtonStyle.success,
                ),
                self._make_button(
                    self._clear,
                    label=_("Clear queue"),
                    emoji="🗑️",
                    style=discord.ButtonStyle.danger,
                    disabled=not has_queued,
                ),
            )
        )

        self.add_item(container)

    def _disable_all(self) -> None:
        """Disable every control in the layout (walks nested ActionRows).

        Covers the manage select as well as the buttons - an expired view must
        not leave a live dropdown behind.
        """
        for child in self.walk_children():
            if isinstance(child, (discord.ui.Button, discord.ui.Select)):
                child.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only allow members currently in the player's voice channel.

        ``super()`` is :class:`~tools.views.LocaleLayoutView`, which only
        installs the clicker's locale and refuses only the blacklisted: the gate itself is
        untouched.
        """
        if not await super().interaction_check(interaction):
            return False
        return await _ensure_in_voice(self.player, interaction)

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                log.exception("Failed to disable the queue view on timeout")

    async def _report_failure(self, interaction: discord.Interaction) -> None:
        await interactions.notify_failure(
            interaction, _("Something went wrong handling that action.")
        )

    async def _rerender(self) -> None:
        """Re-render in place off the live queue (used by the add-track modal)."""
        if self.message is None:
            return
        self._build()
        try:
            await self.message.edit(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.exception("Failed to refresh the queue view")

    async def _rerender_from(self, interaction: discord.Interaction) -> None:
        """Re-render in place, editing the message the click landed on."""
        self._build()
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _prev(self, interaction: discord.Interaction) -> None:
        try:
            self.page -= 1
            await self._rerender_from(interaction)
        except Exception:
            log.exception("Queue view prev failed")
            await self._report_failure(interaction)

    async def _next(self, interaction: discord.Interaction) -> None:
        try:
            self.page += 1
            await self._rerender_from(interaction)
        except Exception:
            log.exception("Queue view next failed")
            await self._report_failure(interaction)

    async def _add(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.send_modal(AddSongModal(self.cog, self))
        except Exception:
            log.exception("Queue view add-track failed")
            await self._report_failure(interaction)

    async def _notify_stale(self, interaction: discord.Interaction) -> None:
        """Refuse a click whose track has moved on, then resync this surface.

        The single answer to every stale index: the queue advanced, was shuffled,
        cleared or purged between the render and the click. The refusal is
        ephemeral (only the clicker was looking at the stale line) and the public
        listing is re-rendered off the live queue so the next click is accurate.
        """
        await interactions.reply(
            interaction, _("That track is no longer in the queue.")
        )
        await self._rerender()

    async def _manage(
        self, interaction: discord.Interaction, index: int, track: typing.Any
    ) -> None:
        """Open the Jump / Remove panel for a picked queue entry."""
        try:
            # Fail fast: both offers on the panel are destructive, so the DJ gate
            # is answered on the pick rather than after a wasted ephemeral. It is
            # re-checked inside each action, which stays the authoritative point
            # (a DJ handoff can land while the panel sits open).
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            current = queued_track_at(self.player.queue, index, track)
            if current is None:
                await self._notify_stale(interaction)
                return
            panel = _QueueTrackActions(self, index, current)
            # Opening the panel mutates nothing, so the public listing is NOT
            # re-rendered here: browsing must not cost one message edit per pick
            # across a thousand guilds.
            await panel.send(
                interaction,
                _(
                    "**{title}**\n"
                    "Jump straight to this track, or drop it from the queue."
                ).format(title=current.title[:120]),
            )
        except Exception:
            log.exception("Queue view manage failed")
            await self._report_failure(interaction)

    async def _jump(
        self, interaction: discord.Interaction, index: int, track: typing.Any
    ) -> bool:
        """Play the picked queued track right now. True when playback moved.

        The click lands on the ephemeral panel, so the panel message is collapsed
        into the confirmation and the queue listing is refreshed separately.
        """
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return False
            await interactions.defer(interaction, surface="queue jump")
            if not may_start(self.cog, self.player):
                await interactions.reply(interaction, slow_down())
                return False
            # The index AND the track that sat there must both still be live, so a
            # shifted queue can never play a song the member did not pick.
            chosen = await play_queued(
                self.cog, self.player, index, track, interaction.user
            )
            if chosen is None:
                await self._notify_stale(interaction)
                return False
            await interaction.edit_original_response(
                content=_("Jumped to **{title}**.").format(title=chosen.title[:120]),
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self._rerender()
            return True
        except Exception:
            log.exception("Queue view jump failed")
            await self._report_failure(interaction)
            return False

    async def _remove(
        self, interaction: discord.Interaction, index: int, track: typing.Any
    ) -> bool:
        """Drop the picked track from the queue. True when it was removed.

        Playback is untouched: removing an upcoming entry never interrupts the
        current track.
        """
        try:
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return False
            removed = await controls.remove(
                self.cog, self.player, interaction.user, index, track
            )
            if removed is None:
                await self._notify_stale(interaction)
                return False
            await interaction.response.edit_message(
                content=_("Removed **{title}** from the queue.").format(
                    title=removed.title[:120]
                ),
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self._rerender()
            await refresh_panel(self.player)
            return True
        except Exception:
            log.exception("Queue view remove failed")
            await self._report_failure(interaction)
            return False

    async def _shuffle(self, interaction: discord.Interaction) -> None:
        try:
            # Destructive (it reorders what everyone is waiting for), so the same
            # DJ gate as Clear - and the same wordings as the controller's Shuffle.
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            # The button renders disabled under two tracks, but a stale view can
            # still deliver the click, so the count is re-checked here.
            if not await controls.shuffle(self.cog, self.player, interaction.user):
                await interaction.response.send_message(
                    _("Add a few more tracks before shuffling."), ephemeral=True
                )
                return
            await self._rerender_from(interaction)
            await interaction.followup.send(
                _("Shuffled the queue."), ephemeral=True
            )
            await refresh_panel(self.player)
        except Exception:
            log.exception("Queue view shuffle failed")
            await self._report_failure(interaction)

    async def _clear(self, interaction: discord.Interaction) -> None:
        try:
            # Destructive: DJ-gated to match /music clearqueue and the controller
            # controls (Prev/Next/Add stay open to the room; only the purge locks).
            if not await _ensure_can_control(self.cog, self.player, interaction):
                return
            count = await controls.clear(self.cog, self.player, interaction.user)
            if count == 0:
                await interaction.response.send_message(
                    _("The queue is already empty."), ephemeral=True
                )
                return
            # Refresh this surface off the now-empty queue, then confirm.
            await self._rerender_from(interaction)
            await interaction.followup.send(
                _("Cleared {count} track(s) from the queue.").format(count=count),
                ephemeral=True,
            )
            await refresh_panel(self.player)
        except Exception:
            log.exception("Queue view clear failed")
            await self._report_failure(interaction)


class _HistoryTrackSelect(discord.ui.Select):
    """Picker of the played tracks on the history card's CURRENT page.

    Values are indexes into the MOST-RECENT-FIRST history view, so the number a
    member reads on the line and the entry the re-queue acts on are the same
    position. The rendered track travels with the pick (``_tracks``) so the
    action can re-check the slot still holds THAT track before queueing anything
    - the lane keeps moving while the card sits open (every finished track
    appends, and a full lane drops its oldest).

    One action per entry, so the pick IS the action (no intermediate panel): a
    re-queue adds to the END of the queue and interrupts nothing, so there is
    nothing to confirm. The queue view's two-offer panel exists because both of
    its offers are destructive.
    """

    def __init__(
        self, owner: "HistoryCard", tracks: typing.Sequence[typing.Any], start: int
    ) -> None:
        self._owner = owner
        self._tracks: typing.Dict[str, typing.Any] = {}
        options = []
        for offset, track in enumerate(tracks):
            index = start + offset
            value = str(index)
            self._tracks[value] = track
            options.append(
                discord.SelectOption(
                    label=truncate(
                        "{index}. {title}".format(index=index + 1, title=track.title),
                        SELECT_TEXT_MAX,
                    ),
                    value=value,
                    description=truncate(
                        _("by {author} - {duration}").format(
                            author=track.author, duration=format_duration(track)
                        ),
                        SELECT_TEXT_MAX,
                    ),
                )
            )
        super().__init__(
            placeholder=_("Play it again..."),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            value = self.values[0]
            await self._owner._requeue(
                interaction, int(value), self._tracks.get(value)
            )
        except Exception:
            log.exception("History card re-queue select failed")
            await interactions.notify_failure(interaction)


class HistoryCard(PinnedRenderLocale, LocaleLayoutView):
    """What this session already played, newest first, as a Components V2 card.

    A read-only listing plus ONE offer per line: re-queue it. The card is a room
    surface like the queue view (:func:`_ensure_in_voice`), and the re-queue is
    deliberately NOT DJ-gated - it appends to the end of the queue and touches
    neither the current track nor anyone's place in the line, which is exactly
    the gate the queue view's "Add track" already carries. Re-queue is not a
    jump: a member who wants a played track NOW picks it from the queue card,
    which is gated because it is destructive.

    Every render re-reads the live history lane, so a card left open never lists
    an entry that has since rotated out; the page index is re-clamped by
    :func:`queue_page` for the same reason. The lane itself is hard-bounded
    (``HISTORY_MAX_ITEMS``), so this surface is bounded by construction - no
    query, no growth, one deque copy per render.

    :class:`~tools.views.PinnedRenderLocale` for the same reason as the queue
    view: ``?played`` posts it publicly and the whole room may page it.
    """

    def __init__(self, cog: "Music", player: Player, *, timeout: float = 180) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.player = player
        self.page = 0
        self.message: typing.Optional[discord.Message] = None
        self._build()

    def _compose(self) -> None:
        """(Re)assemble the layout from the player's live history lane."""
        self.clear_items()
        container = discord.ui.Container(accent_colour=random_colour())
        container.add_item(discord.ui.TextDisplay(_("### 🕘 Recently played")))
        container.add_item(discord.ui.Separator())

        entries = history_entries(self.player.queue)
        total = len(entries)
        self.page, total_pages, start, end = queue_page(total, self.page)

        if total == 0:
            container.add_item(
                discord.ui.TextDisplay(_("Nothing has played yet in this session."))
            )
            self.add_item(container)
            return

        lines = [
            _("{index}. {title} by {author} ({duration})").format(
                index=index,
                title=safetext.public_echo(track.title, limit=60),
                author=safetext.public_echo(track.author, limit=60),
                duration=format_duration(track),
            )
            for index, track in enumerate(entries[start:end], start=start + 1)
        ]
        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(
            discord.ui.TextDisplay(
                _("-# Page {page}/{pages} - {count} track(s)").format(
                    page=self.page + 1, pages=total_pages, count=total
                )
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.ActionRow(_HistoryTrackSelect(self, entries[start:end], start))
        )

        if total_pages > 1:
            container.add_item(
                discord.ui.ActionRow(
                    _ControllerButton(
                        self._prev,
                        label=_("Prev"),
                        emoji="◀️",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page <= 0,
                    ),
                    _ControllerButton(
                        self._next,
                        label=_("Next"),
                        emoji="▶️",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page >= total_pages - 1,
                    ),
                )
            )

        self.add_item(container)

    def _disable_all(self) -> None:
        for child in self.walk_children():
            if isinstance(child, (discord.ui.Button, discord.ui.Select)):
                child.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Room surface: anyone currently in the player's voice channel.

        ``super()`` is :class:`~tools.views.LocaleLayoutView`, which only
        installs the clicker's locale and refuses only the blacklisted: the gate itself is
        untouched.
        """
        if not await super().interaction_check(interaction):
            return False
        return await _ensure_in_voice(self.player, interaction)

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                log.exception("Failed to disable the history card on timeout")

    async def _report_failure(self, interaction: discord.Interaction) -> None:
        await interactions.notify_failure(
            interaction, _("Something went wrong handling that action.")
        )

    async def _rerender(self) -> None:
        """Re-render in place off the live history lane.

        Mentions suppressed on every edit, exactly as on the first send: this is
        a Components V2 card, so each edit resends the listing - and a track
        TITLE is attacker-supplied text that can be shaped like ``<@id>``.
        discord.py folds the CLIENT default (core.Yasuho: users=True) into any
        edit that stays silent, so an unsuppressed refresh would ping whoever
        that id names. Same discipline as AuthorLayoutView.on_timeout.
        """
        self._build()
        if self.message is None:
            return
        try:
            await self.message.edit(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.exception("Failed to refresh the history card")

    async def _rerender_from(self, interaction: discord.Interaction) -> None:
        self._build()
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _prev(self, interaction: discord.Interaction) -> None:
        try:
            self.page -= 1
            await self._rerender_from(interaction)
        except Exception:
            log.exception("History card prev failed")
            await self._report_failure(interaction)

    async def _next(self, interaction: discord.Interaction) -> None:
        try:
            self.page += 1
            await self._rerender_from(interaction)
        except Exception:
            log.exception("History card next failed")
            await self._report_failure(interaction)

    async def _requeue(
        self, interaction: discord.Interaction, index: int, track: typing.Any
    ) -> None:
        """Append a played track to the END of the queue.

        The very entry object is re-queued rather than decoded afresh: it is a
        complete ``Playable`` already in memory, and a decode per click would put
        a Lavalink round trip behind a button that a thousand guilds can press.
        Landing in both lanes is harmless - the lanes are plain deques and every
        lookup here compares by the ``encoded`` blob, not by identity.
        """
        try:
            entries = history_entries(self.player.queue)
            entry = history_entry_at(entries, index, track)
            if entry is None:
                await interaction.response.send_message(
                    _("That track is no longer in the history."), ephemeral=True
                )
                await self._rerender()
                return
            # Same defensive guard the queue view's jump carries: a track with no
            # payload cannot be played, and queueing it would only fail later, at
            # the boundary, with no one around to explain why.
            if not getattr(entry, "encoded", None):
                log.warning("History re-queue refused: entry has no encoded payload")
                await self._report_failure(interaction)
                return
            # One click, one track: a full queue refuses outright. No await stands
            # between this check and the put, so the answer cannot go stale.
            if queue_room_left(self.player.queue) <= 0:
                await interaction.response.send_message(
                    queue_full_message(), ephemeral=True
                )
                return
            await interactions.defer(
                interaction, ephemeral=True, thinking=True, surface="history re-queue"
            )
            placed = await self.cog._put_requested(
                self.player, [entry], interaction.user
            )
            if not placed.accepted:
                await interactions.reply(
                    interaction,
                    placed.refusal(),
                )
                return
            # An explicit add turns a radio session into a normal one, exactly as
            # the add-track modal does.
            self.player.radio_genre = None
            starting = should_start_now(self.player)
            if starting:
                await start_now(self.player, next_requested(self.player))
            await self.cog._snapshot(self.player)
            # The history lane itself did not change, so the listing above is
            # still accurate - no re-render, no edit spent on a click that only
            # added to the queue.
            await interactions.reply(
                interaction, _("Queued **{title}**.").format(title=entry.title)
            )
            if not starting:
                await refresh_panel(self.player)
        except Exception:
            log.exception("History card re-queue failed")
            await self._report_failure(interaction)


class _FavouriteSelect(discord.ui.Select):
    """Picker of the favourites on the card's CURRENT page, one option per line.

    Values are page-absolute indexes (the number on the line), and each maps back
    to the ROW it was rendered from, so every action addresses a favourite by its
    stored ``identifier``. That is the end of the index-versus-listing footgun
    ``/playlist remove <n>`` had: whatever the list looks like when the click
    lands, the delete names the exact track the member picked.
    """

    def __init__(
        self, owner: "FavouritesCard", rows: typing.Sequence[typing.Any], start: int
    ) -> None:
        self._owner = owner
        self._rows: typing.Dict[str, typing.Any] = {}
        options = []
        for offset, row in enumerate(rows):
            index = start + offset
            value = str(index)
            self._rows[value] = row
            title = row["title"] or _("Unknown title")
            author = row["author"] or _("Unknown artist")
            options.append(
                discord.SelectOption(
                    label=truncate(
                        "{index}. {title}".format(index=index + 1, title=title),
                        SELECT_TEXT_MAX,
                    ),
                    value=value,
                    description=truncate(
                        _("by {author}").format(author=author), SELECT_TEXT_MAX
                    ),
                )
            )
        super().__init__(
            placeholder=_("Manage a favourite..."),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            row = self._rows.get(self.values[0])
            if row is None:
                await self._owner._notify_stale(interaction)
                return
            await self._owner._manage(interaction, row)
        except Exception:
            log.exception("Favourites card manage select failed")
            await interactions.notify_failure(interaction)


class _FavouriteActions(PrivateView):
    """The ephemeral Play / Remove panel for one picked favourite.

    The queue browser's two-offer shape (:class:`_QueueTrackActions`), for the
    same reason: the pick itself changes nothing, so ONE ephemeral message
    carries both offers and the second click IS the confirmation. No gate of its
    own - the panel is ephemeral on an author-gated card, so only the owner of
    the list ever sees it, and the Play path re-checks voice through the shared
    connect seam at action time.
    """

    def __init__(
        self, owner: "FavouritesCard", row: typing.Any, *, timeout: float = 60
    ) -> None:
        super().__init__(timeout=timeout)
        self._owner = owner
        self.row = row
        self.add_item(
            _ControllerButton(
                self._play,
                label=_("Play"),
                emoji="▶️",
                style=discord.ButtonStyle.primary,
            )
        )
        self.add_item(
            _ControllerButton(
                self._remove,
                label=_("Remove"),
                emoji="🗑️",
                style=discord.ButtonStyle.danger,
            )
        )

    async def _play(self, interaction: discord.Interaction) -> None:
        if await self._owner._play_one(interaction, self.row):
            self.stop()

    async def _remove(self, interaction: discord.Interaction) -> None:
        if await self._owner._remove(interaction, self.row):
            self.stop()


class FavouritesCard(AuthorLayoutView):
    """A member's saved favourites as a paginated Components V2 card.

    Replaces the legacy embed paginator so the surface matches the house style -
    and so the list can carry its own actions: picking a favourite offers Play
    (queue just that one) and Remove. Author-gated through
    :class:`~tools.views.AuthorLayoutView`, and the actions only exist when the
    viewer is looking at their OWN list; someone else's favourites render as a
    read-only listing, because their saved tracks are theirs to manage.

    The rows are fetched once and held for the card's lifetime (one query per
    ``/playlist``, not one per page flip - the list is bounded at the
    ABSOLUTE safety ceiling, ``premium.USER_CEILINGS["max_favourites"]``, so
    it is a bounded, cheap thing to hold - see ``Music._fetch_favourites``). A
    removal drops its row locally and re-renders, the reminders-card shape.

    ARCHIVED (M4c, .claude/plans/monetisation/4-plan-retenu.md). Over the
    OWNER's current effective cap (a Pack Confort refund/revocation), the
    oldest excess stays listed - marked "(archived)" - and removable, but
    cannot be played. :meth:`_archived_ids` recomputes the verdict from
    ``self.rows`` on every call (no caching): it is pure/synchronous (no
    second query - :func:`cogs.music.music.classify_favourites`) and the
    owner's entitlement can change for the whole lifetime of a card that sits
    on screen for up to 180s, so a cached verdict taken once at ``__init__``
    could go stale.
    """

    def __init__(
        self,
        cog: "Music",
        author_id: int,
        owner: typing.Any,
        rows: typing.List[typing.Any],
        *,
        timeout: float = 180,
    ) -> None:
        super().__init__(author_id, timeout=timeout)
        self.cog = cog
        self.owner = owner
        self.rows = rows
        self.page = 0
        self._build()

    @property
    def is_own_list(self) -> bool:
        """True when the viewer is looking at their own favourites."""
        return getattr(self.owner, "id", None) == self.author_id

    def _archived_ids(self) -> typing.FrozenSet[typing.Any]:
        """This card's currently-archived favourite identifiers (see class docstring).

        ``getattr(self.cog, "bot", None)`` rather than ``self.cog.bot``
        directly: a test double (or any other cog-shaped object with no
        ``bot`` of its own) must degrade to FREE through
        :func:`tools.premium.resolve_user_limits`'s own guard, the same as a
        real cog whose ``bot.premium`` is missing or raises - never crash
        rendering a card over a resolver that is not there.
        """
        owner_id = getattr(self.owner, "id", None)
        bot = getattr(self.cog, "bot", None)
        max_favourites = premium.resolve_user_limits(bot, owner_id).max_favourites
        return classify_favourites(self.rows, max_favourites).archived_ids

    def _build(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_colour=random_colour())
        if self.is_own_list:
            container.add_item(discord.ui.TextDisplay(_("### ⭐ Your favourites")))
        else:
            container.add_item(
                discord.ui.TextDisplay(
                    _("### ⭐ {name}'s favourites").format(
                        name=safetext.public_echo(
                            getattr(self.owner, "display_name", "?"), limit=60
                        )
                    )
                )
            )
        container.add_item(discord.ui.Separator())

        total = len(self.rows)
        self.page, total_pages, start, end = queue_page(total, self.page)

        if total == 0:
            container.add_item(
                discord.ui.TextDisplay(_("You have no saved favourites yet."))
            )
            self.add_item(container)
            return

        archived_ids = self._archived_ids()
        page_rows = self.rows[start:end]
        lines = []
        for index, row in enumerate(page_rows, start=start + 1):
            title = row["title"] or _("Unknown title")
            author = safetext.code_span(
                row["author"] or _("Unknown artist"), limit=60
            )
            # Same two-halves hazard as the now-playing header, and stored: a
            # favourite keeps whatever title AND uri Lavalink reported when it
            # was saved, so a row written before this guard existed is still
            # rendered through it here.
            uri = safetext.link_target(row["uri"])
            label = (
                "[{title}]({uri})".format(
                    title=safetext.link_label(title, limit=60), uri=uri
                )
                if uri
                else safetext.public_echo(title, limit=60)
            )
            line = _("`{index}.` {label} by `{author}`").format(
                index=index, label=label, author=author
            )
            if row["identifier"] in archived_ids:
                # Marked, not hushed - same "(archived)" wording the shared
                # server playlists / role menus / voice hubs cards use
                # (M4a-1/M4a-3): stays listed (removable, exportable) but not
                # playable. No /premium pointer here: that one-line nudge
                # belongs on the REFUSAL a member hits trying to play it
                # (_play_one below), not on every passive listing.
                line += " " + _("(archived)")
            lines.append(line)
        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(
            discord.ui.TextDisplay(
                _("-# Page {page}/{pages} - {count} track(s)").format(
                    page=self.page + 1, pages=total_pages, count=total
                )
            )
        )

        # Actions belong to the owner of the list only; a visitor gets the
        # listing and the pager, nothing that could touch someone else's rows.
        if self.is_own_list:
            container.add_item(discord.ui.Separator())
            container.add_item(
                discord.ui.ActionRow(_FavouriteSelect(self, page_rows, start))
            )

        if total_pages > 1:
            container.add_item(
                discord.ui.ActionRow(
                    _ControllerButton(
                        self._prev,
                        label=_("Prev"),
                        emoji="◀️",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page <= 0,
                    ),
                    _ControllerButton(
                        self._next,
                        label=_("Next"),
                        emoji="▶️",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page >= total_pages - 1,
                    ),
                )
            )

        self.add_item(container)

    async def _report_failure(self, interaction: discord.Interaction) -> None:
        await interactions.notify_failure(
            interaction, _("Something went wrong handling that action.")
        )

    async def _rerender(self) -> None:
        """Re-render the public card in place (the panel edits itself).

        The rebuild happens even with no bound message: the card object carries
        the list state, so a removal must leave the layout consistent whether or
        not there is anything to edit yet.
        """
        self._build()
        if self.message is None:
            return
        try:
            # Mentions suppressed on every re-render, exactly as on the first
            # send: this is a Components V2 card, so the edit resends the header
            # TextDisplay - which carries a member's display_name. discord.py
            # folds the CLIENT default (core.Yasuho: users=True) into any edit
            # that stays silent, so a nickname shaped like <@id> would ping that
            # user again on each refresh. Same discipline as
            # AuthorLayoutView.on_timeout.
            await self.message.edit(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.exception("Failed to refresh the favourites card")

    async def _notify_stale(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            _("That favourite is no longer in your list."), ephemeral=True
        )
        await self._rerender()

    async def _prev(self, interaction: discord.Interaction) -> None:
        try:
            self.page -= 1
            self._build()
            # Mentions suppressed - see _rerender: paging resends the header
            # TextDisplay that holds a display_name.
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except Exception:
            log.exception("Favourites card prev failed")
            await self._report_failure(interaction)

    async def _next(self, interaction: discord.Interaction) -> None:
        try:
            self.page += 1
            self._build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except Exception:
            log.exception("Favourites card next failed")
            await self._report_failure(interaction)

    async def _manage(self, interaction: discord.Interaction, row: typing.Any) -> None:
        """Open the Play / Remove panel for a picked favourite."""
        try:
            panel = _FavouriteActions(self, row)
            # Opening the panel mutates nothing, so the public card is NOT
            # re-rendered here: browsing must not cost an edit per pick.
            await panel.send(
                interaction,
                _("**{title}**\nQueue this track, or drop it from your favourites.")
                .format(title=(row["title"] or _("Unknown title"))[:120]),
            )
        except Exception:
            log.exception("Favourites card manage failed")
            await self._report_failure(interaction)

    async def _play_one(
        self, interaction: discord.Interaction, row: typing.Any
    ) -> bool:
        """Queue exactly the picked favourite. True when it was queued.

        Resolves through the cog's shared two-path loader, so ONE favourite costs
        one bulk decode of one blob (and backfills the blob when the row is a
        legacy one) - the same seam ``/playlist play`` uses for a hundred.
        """
        try:
            # A type-6 defer keeps the panel on screen while the node is asked,
            # and lets the connect seam post its refusals as followups.
            await interaction.response.defer()
            existing = getattr(interaction.guild, "voice_client", None)

            # Archived (M4c): refused before the resolve is even spent, the
            # same "cheapest gate first" shape as every refusal below. Fresh
            # verdict on every call (see the card's own _archived_ids), not a
            # cached one from when the card was built.
            if row["identifier"] in self._archived_ids():
                music_usage.refused(self.cog.bot, existing, music_usage.NOT_FOUND)
                text = _(
                    "That favourite is archived - you are over your "
                    "current favourites limit. It can be removed, but "
                    "not played. See /premium for options."
                )
                # Shares the "favourites" key with the favourites-full
                # refusals above - same limit, the archived symptom of it.
                upsell = await premium_upsell.for_user_refusal(
                    self.cog.bot,
                    limit_key="favourites",
                    person_id=interaction.user.id,
                    already_top_tier=premium_upsell.is_user_already_top_tier(
                        self.cog.bot, interaction.user.id
                    ),
                    benefit=str(premium.USER_PREMIUM.max_favourites),
                )
                send_kwargs = {"ephemeral": True}
                if upsell is not None:
                    text = text + "\n" + upsell.line
                    view = upsell.view()
                    if view is not None:
                        send_kwargs["view"] = view
                await interaction.followup.send(text, **send_kwargs)
                return False

            if not self.cog._nodes_available():
                music_usage.refused(self.cog.bot, existing, music_usage.SEARCH_ERROR)
                await interaction.followup.send(
                    _(
                        "Music is unavailable right now. Try again in a few minutes."
                    ),
                    ephemeral=True,
                )
                return False

            # Refuse a full queue BEFORE the resolve: a legacy favourite (no
            # stored blob) costs a Lavalink search plus a backfill write, and the
            # pick has nowhere to land anyway. Only a live player can be full.
            if queue_room_left(getattr(existing, "queue", None)) <= 0:
                await interaction.followup.send(queue_full_message(), ephemeral=True)
                return False

            # Only the tracks matter for a single pick: the failure tally is the
            # empty list itself, and one row can never be deferred by the cap.
            with music_usage.lavalink_errors(
                music_usage.refused, self.cog.bot, existing
            ):
                tracks = (await self.cog.resolve_favourites(self.author_id, [row]))[0]
            if not tracks:
                music_usage.refused(self.cog.bot, existing, music_usage.SEARCH_ERROR)
                await interaction.followup.send(
                    _("That favourite could not be loaded right now."), ephemeral=True
                )
                return False
            track = tracks[0]

            ctx = _ModalPlayContext(interaction)
            opened = ctx.voice_client is None
            player = await self.cog._connect_for_playlist(ctx)
            if player is None:
                return False

            # Re-checked at the put: the resolve and the connect above are awaits.
            if queue_room_left(player.queue) <= 0:
                await interaction.followup.send(queue_full_message(), ephemeral=True)
                return False

            placed = await self.cog._put_requested(player, [track], interaction.user)
            if not placed.accepted:
                await interaction.followup.send(
                    placed.refusal(),
                    ephemeral=True,
                )
                return False
            # An explicit pick ends any radio session, as every other add does.
            player.radio_genre = None
            starting = should_start_now(player)
            if starting:
                with music_usage.lavalink_errors(
                    music_usage.ended, self.cog.bot, player if opened else None
                ):
                    await start_now(player, next_requested(player))
            await self.cog._snapshot(player)

            await interaction.edit_original_response(
                content=_("Queued **{title}**.").format(title=track.title),
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if not starting:
                await refresh_panel(player)
            return True
        except Exception:
            log.exception("Favourites card play failed")
            await self._report_failure(interaction)
            return False

    async def _remove(self, interaction: discord.Interaction, row: typing.Any) -> bool:
        """Delete the picked favourite. True when the row is gone from the card.

        Identifier-addressed, so it removes the track the member picked and no
        other. A row that was already deleted elsewhere still leaves the card -
        it IS gone - with the stale wording instead of a removal claim.
        """
        try:
            deleted = await self.cog.delete_favourite(
                self.author_id, row["identifier"]
            )
            self.rows = [
                r for r in self.rows if r["identifier"] != row["identifier"]
            ]
            title = (row["title"] or _("Unknown title"))[:120]
            content = (
                _("Removed **{title}** from your favourites.").format(title=title)
                if deleted
                else _("That favourite is no longer in your list.")
            )
            await interaction.response.edit_message(
                content=content, view=None, allowed_mentions=discord.AllowedMentions.none()
            )
            await self._rerender()
            return True
        except Exception:
            log.exception("Favourites card remove failed")
            await self._report_failure(interaction)
            return False


class _StationSelect(discord.ui.Select):
    """The DJ-gated station picker shown on a radio-mode controller.

    Same eight genres as the vibe card; the live station is preselected. Choosing
    one delegates to the controller's zap handler, which debounces, DJ-gates and
    replaces playback with the new genre.
    """

    def __init__(self, controller: "MusicController", current_key: str) -> None:
        self._controller = controller
        super().__init__(
            placeholder=_("Change station..."),
            min_values=1,
            max_values=1,
            options=station_select_options(current_key),
            custom_id="panel:station",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await self._controller._change_station(interaction, self.values[0])
        except Exception:
            log.exception("Station select failed")
            await interactions.notify_failure(interaction)


class _VibeSearchModal(LocaleModal):
    """Free-text search from the vibe card, routed through the /play <query> path."""

    def __init__(self, cog: "Music", author_id: int) -> None:
        super().__init__(title=_("Search for music"))
        self.cog = cog
        self.author_id = author_id
        self.query_field = discord.ui.TextInput(
            label=_("Song or URL"),
            placeholder=_("A song name to search, or a full URL"),
            style=discord.TextStyle.short,
            required=True,
            max_length=400,
        )
        self.add_item(self.query_field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            query = self.query_field.value.strip()
            if not query:
                await interaction.response.send_message(
                    _("Give me a song name or URL to add."), ephemeral=True
                )
                return
            # thinking: a plain defer shows nothing here. _play_query always answers.
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.cog._play_query(_ModalPlayContext(interaction), query)
        except Exception:
            log.exception("Vibe search modal submit failed")
            await interactions.notify_failure(
                interaction, _("Something went wrong searching for that.")
            )


class _VibeSearchButton(discord.ui.Button):
    """Open the free-text search modal from the vibe card."""

    def __init__(self, card: "VibeCard") -> None:
        self._card = card
        super().__init__(
            label=_("Search for music instead"),
            style=discord.ButtonStyle.secondary,
            emoji="\N{RIGHT-POINTING MAGNIFYING GLASS}",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.send_modal(
                _VibeSearchModal(self._card.cog, self._card.author_id)
            )
        except Exception:
            log.exception("Vibe card search launch failed")
            await interactions.notify_failure(interaction)


class VibeCard(AuthorLayoutView):
    """The "choose your vibe" card: a genre picker plus a free-search escape hatch.

    A single accent :class:`~discord.ui.Container` in the music controller's house
    style - a heading, a genre :class:`_GenreSelect`, a separator and a
    :class:`_VibeSearchButton`. Author-gated through
    :class:`~tools.views.AuthorLayoutView`. Picking a genre delegates to the cog's
    playback seams; the search button opens a modal routed through the exact
    ``/play <query>`` path.
    """

    def __init__(self, cog: "Music", author_id: int, *, timeout: float = 180) -> None:
        super().__init__(author_id, timeout=timeout)
        self.cog = cog
        self._build()

    def _build(self) -> None:
        container = discord.ui.Container(accent_colour=random_colour())
        container.add_item(discord.ui.TextDisplay(_("## 🎧 Choose your vibe")))
        container.add_item(
            discord.ui.TextDisplay(
                _("Pick a genre and I'll spin up a mix, or search for a track.")
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(_GenreSelect(self)))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.ActionRow(_VibeSearchButton(self)))
        container.add_item(
            discord.ui.TextDisplay(_("-# Only you can use this menu."))
        )
        self.add_item(container)

    async def _pick_genre(self, interaction: discord.Interaction, key: str) -> None:
        genre = vibes.GENRES_BY_KEY.get(key)
        if genre is None:
            await interaction.response.send_message(
                _("That vibe isn't available right now."), ephemeral=True
            )
            return
        await self.cog._start_genre(interaction, genre)


class JoinVoiceCard(AuthorLayoutView):
    """The auto-updating "join a voice channel" welcome card.

    Shown on a /play when the invoker is not in voice. It lists up to five
    voice channels they may connect to; a cog-side voice-state watch edits this
    same message into the vibe card the instant they join (see
    :meth:`Music._fire_voice_watch`), or plays ``song``, the one they asked for.
    It carries no interactive components, so discord.py never runs its timeout:
    the card says itself until when it waits (``WATCH_TTL``).

    Carries :attr:`render_locale`, the language it was posted in, because the
    message it owns outlives the command that sent it: the voice-state listener
    that swaps it into a :class:`VibeCard` runs in a gateway task with no locale
    at all, so without this the card would turn English under a French member the
    instant they joined voice. The successor has to speak the language of the
    message it replaces.
    """

    def __init__(
        self,
        author_id: int,
        channels: typing.Sequence[discord.VoiceChannel],
        *,
        song: typing.Optional[vibes.KeptSong] = None,
        timeout: float = vibes.WATCH_TTL,
    ) -> None:
        super().__init__(author_id, timeout=timeout)
        self.song = song
        # Taken from the sending context, which is a COMMAND - so this is the
        # invoker's own language, exactly like every other reply they get.
        # Music._fire_voice_watch reads it back to build the replacement card.
        self.render_locale: typing.Optional[str] = i18n.current_locale.get()
        self._build(channels)

    @property
    def title(self) -> str:
        """The kept song's name, safe to show: somebody typed it."""
        return safetext.public_echo(self.song.title, links=False)

    async def show(self, text: str) -> None:
        """Replace the whole card with ``text``. Never raises: the song plays on."""
        self.clear_items()
        container = discord.ui.Container(accent_colour=random_colour())
        container.add_item(discord.ui.TextDisplay(text))
        self.add_item(container)
        try:
            await self.message.edit(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except Exception:
            log.warning("Could not update a join card", exc_info=True)

    async def remove(self) -> None:
        """Delete the card's message, best-effort."""
        try:
            await self.message.delete()
        except discord.HTTPException:
            log.debug("Could not delete a join card", exc_info=True)

    def _build(self, channels: typing.Sequence[discord.VoiceChannel]) -> None:
        container = discord.ui.Container(accent_colour=random_colour())
        container.add_item(discord.ui.TextDisplay(_("## 👋 Welcome")))
        until = discord.utils.format_dt(
            discord.utils.utcnow() + datetime.timedelta(seconds=vibes.WATCH_TTL), "t"
        )
        if self.song is None:
            intro = _("I'm all set to bring the music - let's get you into a room first.")
        else:
            intro = _(
                "**{song}** will start when you join a voice channel. I will wait "
                "until {time}."
            ).format(song=self.title, time=until)
        container.add_item(discord.ui.TextDisplay(intro))
        container.add_item(discord.ui.Separator())
        if channels:
            lines = [_("To get started, join a voice channel:")]
            lines.extend(f"- {channel.mention}" for channel in channels)
            container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        else:
            container.add_item(
                discord.ui.TextDisplay(
                    _("I couldn't find a voice channel here that we can both join.")
                )
            )
        # With a song, the first line already says until when.
        if channels and self.song is None:
            container.add_item(
                discord.ui.TextDisplay(
                    _(
                        "-# Join before {time} and this message will update by itself. "
                        "Later than that, use `/play` again."
                    ).format(time=until)
                )
            )
        self.add_item(container)
