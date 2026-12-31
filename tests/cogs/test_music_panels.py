"""The music panels against a session that moves on under them.

A panel, a form or a lyrics card outlives the song and sometimes the session it was
opened for; a restart brings back what was saved. Each test pins one of those moments.
"""

import types
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import discord
import pytest
import sonolink

from tests.cogs import test_music_queue_cap as cap
from tests.cogs import test_music_radio247 as radio
from tests.cogs.test_music_lyrics import _duncte_timed
from tests.test_view_locale_behaviour import _Listener

from cogs.music import lyrics, music, views
from tools.quotas import QuotaRegistry, SlidingWindowQuota

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
GONE = "The player is no longer active."


class _Player(radio._Player):
    autoplay = None  # the real property reads a handler this stand-in has not


def _track(name, **kwargs):
    track = radio._track("enc-" + name, title=name, **kwargs)
    track._data.info.uri = None
    return track


class _Guild:
    id = 99
    voice_client = None


@pytest.fixture
def room():
    """A guild with a live session playing "Now"."""
    guild = _Guild()
    guild.voice_client = player = _Player(guild, current=_track("Now"))
    player.channel.name = "General"
    player._volume = 100
    return guild, player


def _inside(make_interaction, guild, player):
    interaction = make_interaction()
    interaction.guild = guild
    interaction.user = _Listener(player.channel)
    return interaction


def _said(interaction):
    return [args[0] for args, _ in interaction.sent + interaction.followups]


def _cog(player, *, found=None, during=None):
    async def search(query, **_asker):
        cog.searches.append(query)
        if during is not None:
            during()
        return found

    async def put(player, tracks, _member):
        for track in tracks:
            player.queue.put(track)
        return types.SimpleNamespace(accepted=tracks, capped=0)

    async def snapshot(_player):
        cog.snapshots += 1

    cog = types.SimpleNamespace(
        searches=[], snapshots=0, _search=search, _put_requested=put, _snapshot=snapshot,
        quotas=QuotaRegistry(),
    )
    return cog


def _form(cog, player):
    async def rerender():
        return None

    form = views.AddSongModal(
        cog, types.SimpleNamespace(player=player, _rerender=rerender)
    )
    form.song = types.SimpleNamespace(value="a song")
    return form


@pytest.fixture(autouse=True)
def plain_results(monkeypatch):
    monkeypatch.setattr(views, "_first_track", lambda result: result)


# --- a surface whose session has ended -------------------------------------------


async def test_the_form_of_an_ended_session_adds_nothing(room, make_interaction):
    guild, old = room
    guild.voice_client = _Player(guild, current=_track("New session"))
    cog = _cog(old, found=_track("Asked"))
    interaction = _inside(make_interaction, guild, old)

    await _form(cog, old).on_submit(interaction)

    assert _said(interaction) == [GONE]
    assert cog.searches == [] and old.plays == [] and cog.snapshots == 0


async def test_a_session_that_ends_during_the_search_gets_nothing(
    room, make_interaction
):
    guild, player = room
    cog = _cog(
        player,
        found=_track("Asked"),
        during=lambda: setattr(guild, "voice_client", None),
    )
    interaction = _inside(make_interaction, guild, player)

    await _form(cog, player).on_submit(interaction)

    assert _said(interaction) == [GONE]
    assert player.queue.tracks == [] and cog.snapshots == 0


async def test_the_form_is_refused_to_someone_who_left_the_room(room, make_interaction):
    guild, player = room
    cog = _cog(player, found=_track("Asked"))
    interaction = _inside(make_interaction, guild, player)
    interaction.user = _Listener(object())

    await _form(cog, player).on_submit(interaction)

    assert _said(interaction) == [
        "You must be in my voice channel to use these controls."
    ]
    assert cog.searches == []


async def test_a_queue_card_of_an_ended_session_is_refused(room, make_interaction):
    guild, old = room
    card = views.QueueView(types.SimpleNamespace(), old)
    guild.voice_client = _Player(guild, current=_track("New session"))
    interaction = _inside(make_interaction, guild, old)

    assert await card.interaction_check(interaction) is False
    assert _said(interaction) == [GONE]

    guild.voice_client = old
    assert await card.interaction_check(_inside(make_interaction, guild, old))


# --- answers that take longer than Discord waits ---------------------------------


async def test_the_form_answers_before_it_searches(room, make_interaction):
    guild, player = room
    interaction = _inside(make_interaction, guild, player)
    waiting = []
    cog = _cog(
        player,
        found=_track("Asked"),
        during=lambda: waiting.extend(kwargs for _, kwargs in interaction.defers),
    )

    await _form(cog, player).on_submit(interaction)

    assert waiting == [{"ephemeral": True, "thinking": True}]
    assert _said(interaction) == ["Queued **Asked**."]
    assert interaction.followups[0][1]["ephemeral"] is True


@pytest.mark.parametrize("empty", [False, True])
async def test_skip_answers_before_it_skips(room, make_interaction, monkeypatch, empty):
    guild, player = room
    interaction = _inside(make_interaction, guild, player)
    interaction.channel = object()
    waiting = []

    async def skip():
        waiting.extend(interaction.defers)
        if empty:
            raise sonolink.QueueEmpty("empty")
        return object()

    async def instantly(*_args):
        return views.voteskip.SKIP_INSTANT

    monkeypatch.setattr(music, "ready_to_skip", lambda _player: True)
    player.skip = skip
    redrawn, cleared = [], []

    async def show_ended(ended):
        redrawn.append(ended)

    async def clear(guild_id):
        cleared.append(guild_id)

    panel = types.SimpleNamespace(
        cog=types.SimpleNamespace(
            _request_skip=instantly, _show_ended=show_ended, _clear=clear,
            quotas=QuotaRegistry(),
        ),
        player=player,
    )
    panel.cog._execute_skip = types.MethodType(music.Music._execute_skip, panel.cog)

    await views.MusicController._skip(panel, interaction)

    assert len(waiting) == 1 and interaction.sent == []
    # No message: the panel shows the next song and who did it, or that nothing plays.
    assert _said(interaction) == []
    # Autoplay found nothing: the music is over, and so is what a restart would play.
    assert redrawn == ([player] if empty else [])
    assert cleared == ([guild.id] if empty else [])
    # Nothing was skipped: the panel must not say that somebody did.
    assert (player.last_action is None) == empty


# --- a request over the 24/7 playlist --------------------------------------------


async def test_a_request_over_a_looped_radio_song_is_the_one_played(
    room, make_interaction
):
    guild, player = room
    player.queue._current_track = _track("Radio", radio=True)
    player.queue.mode = sonolink.QueueMode.LOOP
    cog = _cog(player, found=_track("Asked"))

    await _form(cog, player).on_submit(_inside(make_interaction, guild, player))

    assert [track.title for track, _ in player.plays] == ["Asked"]
    assert player.queue.mode == sonolink.QueueMode.NORMAL


def test_the_loop_on_a_whole_queue_is_kept(room):
    _guild, player = room
    player.queue._current_track = _track("Radio", radio=True)
    player.queue.mode = sonolink.QueueMode.LOOP_ALL
    player.queue.put(_track("Asked"))

    assert music.next_requested(player).title == "Asked"
    assert player.queue.mode == sonolink.QueueMode.LOOP_ALL


# --- lyrics ----------------------------------------------------------------------


def _words():
    return lyrics.parse_lyrics(_duncte_timed())


def _texts(view):
    return "\n".join(
        item.content for item in view.walk_children() if hasattr(item, "content")
    )


async def test_the_lyrics_keep_the_name_of_their_song(room):
    _guild, player = room
    song = player.current
    card = lyrics.StaticLyricsCard(types.SimpleNamespace(), player, _words(), song)
    player.queue._current_track = _track("Next")
    card._build()

    assert "Now" in _texts(card) and "Next" not in _texts(card)


async def test_the_lyrics_command_counts_each_lookup(monkeypatch):
    fetch = AsyncMock(return_value=lyrics.parse_lyrics(None))
    monkeypatch.setattr(lyrics, "fetch_lyrics", fetch)
    cog = music.Music.__new__(music.Music)
    cog.quotas = QuotaRegistry()
    cog.quotas.lyrics_user = SlidingWindowQuota(1, 60.0)
    cog._require_player = AsyncMock(return_value=types.SimpleNamespace(current=object()))
    ctx = types.SimpleNamespace(
        author=types.SimpleNamespace(id=5), guild=types.SimpleNamespace(id=9),
        send=AsyncMock(), defer=AsyncMock(),
    )
    for words in ("couldn't find any lyrics", "too many times"):
        await music.Music.lyrics_command.callback(cog, ctx)
        assert words in ctx.send.await_args.args[0]
    fetch.assert_awaited_once()


@pytest.mark.parametrize("now_playing", ["Now", "Next", None])
async def test_lyrics_only_follow_their_own_song(
    room, make_interaction, monkeypatch, now_playing
):
    guild, player = room
    song = player.current
    started = []

    async def follow(_player, _result, track):
        started.append(track)
        return lyrics.START_OK

    monkeypatch.setattr(lyrics, "_in_players_voice", lambda *_args: True)
    card = lyrics.StaticLyricsCard(
        types.SimpleNamespace(_start_lyrics_follow=follow), player, _words(), song
    )
    if now_playing != "Now":
        player.queue._current_track = now_playing and _track(now_playing)

    await card._follow(_inside(make_interaction, guild, player))

    assert started == ([song] if now_playing == "Now" else [])
    assert ("That song is over." in _texts(card)) is (now_playing == "Next")
    assert ("There's nothing playing" in _texts(card)) is (now_playing is None)


# --- the panel once nothing plays ------------------------------------------------


class _Posted:
    id = 5

    def __init__(self):
        self.edits = 0

    async def edit(self, **_kwargs):
        self.edits += 1


def _panel(player):
    panel = views.MusicController(types.SimpleNamespace(bot=None), player)
    panel.message = _Posted()
    player.controller = panel
    return panel


def _labels(view):
    return [item.label for item in view.walk_children() if hasattr(item, "label")]


def _live_cog():
    cog = music.Music.__new__(music.Music)
    cog._controllers, cog._controller_locks = {}, {}
    cog._controller_turns = {}
    return cog


def _ended(track, reason=sonolink.TrackEndReason.FINISHED):
    return types.SimpleNamespace(track=track, original=track, reason=reason)


async def test_the_end_of_the_queue_empties_the_panel(room):
    _guild, player = room
    song, panel = player.current, _panel(player)
    player.queue._current_track = None

    await _live_cog().on_sonolink_track_end(player, _ended(song))

    assert "Nothing is playing right now." in _texts(panel)
    assert "Now" not in _texts(panel).split()
    assert _labels(panel) == ["Add"] and panel.message.edits == 1


async def test_the_panel_of_the_next_song_is_left_alone(room):
    _guild, player = room
    song, panel = player.current, _panel(player)
    player.queue._current_track = _track("Next")
    panel._build()

    await _live_cog().on_sonolink_track_end(player, _ended(song))
    assert panel.message.edits == 0

    # The next song's panel is up, but the player does not say so yet.
    player.queue._current_track = None
    await _live_cog().on_sonolink_track_end(player, _ended(song))
    assert panel.message.edits == 0 and "Next" in _texts(panel)


async def test_a_song_that_dies_before_its_panel_is_drawn_leaves_no_trace(room):
    """Its end can be handled while its start still waits on something else."""
    _guild, player = room
    panel, dead = _panel(player), _track("Dead")
    cog = _live_cog()
    player.queue._current_track = None
    player.dead_tracks, player.home = set(), object()

    async def quiet(*_args):
        player.dead_tracks.add(dead.encoded)

    async def draw(_player, track, dedupe):
        await panel._rerender_for_track(track)

    cog.lyrics_sessions = types.SimpleNamespace(notify_track=quiet)
    cog.skip_votes = types.SimpleNamespace(notify_track=quiet)
    cog._radio247_may_refill = lambda *_args: False
    cog._send_controller = draw

    await cog.on_sonolink_track_start(player, _ended(dead))

    assert "Nothing is playing right now." in _texts(panel)


async def test_stop_empties_the_panel(room, make_context):
    guild, player = room
    panel = _panel(player)
    cog = _live_cog()

    async def require(_ctx, control=False):
        return player

    async def clear(_guild_id):
        return None

    cog._require_player, cog._clear = require, clear
    ctx = make_context(guild=guild)

    await music.Music.stop.callback(cog, ctx)

    assert "Nothing is playing right now." in _texts(panel)
    assert panel.message.edits == 1
    assert ctx.sends[0][0] == ("Stopped playback and cleared the queue.",)


# --- what a restart brings back --------------------------------------------------


def test_a_looped_queue_is_saved_whole(room):
    _guild, player = room
    queue = player.queue
    for name in ("One", "Two", "Three"):
        queue.put(_track(name))
    queue._current_track = None
    for _ in range(2):
        queue.get()  # "Two" plays, "One" is behind

    assert music._queue_to_save(queue) == ["enc-Three"]
    queue.mode = sonolink.QueueMode.LOOP_ALL
    assert music._queue_to_save(queue) == ["enc-Three", "enc-One"]


def test_a_saved_loop_leaves_the_radio_out_and_keeps_the_cap(room):
    _guild, player = room
    queue = player.queue
    queue.mode = sonolink.QueueMode.LOOP_ALL
    queue._history._items.extend([_track("Radio", radio=True), _track("Mine")])
    assert music._queue_to_save(queue) == ["enc-Mine"]

    queue._history._items.extend(_track(str(n)) for n in range(600))
    assert len(music._queue_to_save(queue)) == music.MAX_QUEUE_TRACKS


def _saved(**changes):
    row = {
        "paused": False, "queue": [], "loop_mode": 0, "autoplay": False,
        "radio_genre": None, "position_ms": 190_000,
        "updated_at": NOW - timedelta(minutes=2),
    }
    return row | changes


@pytest.mark.parametrize(
    "changes, over",
    [
        ({}, True),
        ({"paused": True}, False),
        ({"queue": ["enc-Next"]}, False),
        ({"loop_mode": 1}, False),
        ({"autoplay": True}, False),
        ({"radio_genre": "lofi"}, False),
        ({"position_ms": 10_000}, False),
    ],
)
def test_a_finished_session_is_told_from_a_live_one(changes, over):
    assert music._had_ended(_saved(**changes), _track("Now"), NOW) is over


def test_a_song_without_a_known_end_is_never_finished():
    assert music._had_ended(_saved(), _track("Now", length=0), NOW) is False


@pytest.mark.parametrize("always_on", [False, True])
async def test_a_finished_session_is_not_brought_back(monkeypatch, always_on):
    player = cap._RestorePlayer()
    cog = cap._restore_cog(player, monkeypatch)
    length = cap._Track("Now").length
    row = cap._restore_row(0, autoplay=False, position_ms=length)

    cog._is_247_active = lambda _guild_id: always_on

    await cog._restore_one(row, cap._restore_now())

    assert bool(player.play_calls) is always_on
    assert cog.cleared == ([] if always_on else [99])


# --- the cover beside the song ---------------------------------------------------

COVER = "https://i.ytimg.com/vi/x/maxresdefault.jpg"


def _covered(name, url=COVER, source="youtube"):
    track = _track(name)
    track._data.info.artwork_url = url
    track._data.info.source_name = source
    return track


def _covers(view):
    items = list(view.walk_children())
    small = [i.media for i in items if isinstance(i, discord.ui.Thumbnail)]
    large = [
        picture.media for i in items if isinstance(i, discord.ui.MediaGallery)
        for picture in i.items
    ]
    return [media.url for media in small + large]


async def test_the_panel_shows_the_cover_and_the_same_texts(room):
    _guild, player = room
    without = _texts(_panel(player))
    player.large_cover = False
    player.queue._current_track = _covered("Now")
    panel = _panel(player)
    assert _covers(panel) == [COVER]
    assert _texts(panel) == without
    assert panel.to_components()  # what Discord receives


@pytest.mark.parametrize("url, source", [
    (None, "youtube"),
    ("", "youtube"),
    ("http://example.com/a.jpg", "youtube"),
    ("attachment://a.jpg", "youtube"),
    ("https://example.com/" + "a" * 2029, "youtube"),  # one letter too long
    ("https://example.com/a.jpg", "http"),  # a file anybody hosts
    ("https://example.com/a.jpg", "local"),
])
async def test_a_picture_that_cannot_or_must_not_be_shown_is_left_out(room, url, source):
    _guild, player = room
    player.queue._current_track = _covered("Now", url, source)
    assert _covers(_panel(player)) == []


def _refusal(status):
    return discord.HTTPException(types.SimpleNamespace(status=status, reason=""), "")


@pytest.fixture
def channel(room, monkeypatch):
    """A cog and a home channel that refuses what ``refuses(covers)`` names."""
    guild, player = room
    cog = _live_cog()
    cog.bot = types.SimpleNamespace(
        db_pool=None, get_guild=lambda _gid: None, get_cog=lambda _name: None
    )
    seen = types.SimpleNamespace(cog=cog, posts=[], edits=[], refuses=lambda _c: None)

    def check(view, into):
        into.append(_covers(view))
        status = seen.refuses(into[-1])
        if status:
            raise _refusal(status)

    class Message:
        id = 5

        async def edit(self, *, view, allowed_mentions):
            check(view, seen.edits)

        async def delete(self):
            seen.posts.append("deleted")

    async def send(*, view, allowed_mentions):
        check(view, seen.posts)
        return Message()

    async def save(*_args):
        return None

    monkeypatch.setattr(music.music_state, "save_controller_message_id", save)
    monkeypatch.setattr(music.playerinfo, "guild_id_of", lambda _player: guild.id)
    player.home, player.controller = types.SimpleNamespace(send=send), None
    player.queue._current_track = _covered("Now")
    return seen


@pytest.mark.parametrize("status, tries", [(400, 2), (403, 2), (500, 1)])
async def test_a_refused_cover_does_not_cost_the_panel(room, channel, status, tries):
    _guild, player = room
    channel.refuses = lambda covers: status if covers else None

    await channel.cog._send_controller(player)

    assert channel.posts == [[COVER], []][:tries]
    assert (player.controller is not None) is (tries == 2)
    if tries == 2:
        assert _covers(_panel(player)) == []  # the next redraw leaves it out too
        player.queue._current_track = _covered("Next", COVER + "?2")
        assert _covers(_panel(player)) == [COVER + "?2"]


@pytest.mark.parametrize("cover, tries", [(COVER, 2), (None, 1)])
async def test_a_panel_refused_for_another_reason_is_not_sent_again_and_again(
    room, channel, cover, tries
):
    _guild, player = room
    player.queue._current_track = _covered("Now", cover)
    channel.refuses = lambda _covers: 400

    await channel.cog._send_controller(player)

    assert len(channel.posts) == tries and player.controller is None


async def test_a_new_song_with_a_refused_cover_keeps_the_same_message(room, channel):
    _guild, player = room
    await channel.cog._send_controller(player)
    bad = COVER + "?bad"
    channel.refuses = lambda covers: 400 if covers == [bad] else None
    song = player.queue._current_track = _covered("Next", bad)

    await channel.cog._send_controller(player, track=song, dedupe=True)

    assert channel.posts == [[COVER]] and channel.edits == [[bad], []]
    assert "Next" in str(_texts(player.controller))


async def test_a_click_just_before_the_new_song_does_not_freeze_the_panel(room, channel):
    _guild, player = room
    await channel.cog._send_controller(player)
    bad = COVER + "?bad"
    channel.refuses = lambda covers: 400 if covers == [bad] else None
    song = player.queue._current_track = _covered("Next", bad)

    await player.controller._rerender()
    await channel.cog._send_controller(player, track=song, dedupe=True)

    assert channel.edits == [[bad], []] and channel.posts == [[COVER]]


async def test_skipping_to_another_copy_of_the_song_still_shows_on_the_panel(
    room, channel
):
    _guild, player = room
    song = player.queue._current_track = _covered("Twice")
    await channel.cog._send_controller(player)
    await channel.cog._send_controller(player, track=song, dedupe=True)
    assert channel.edits == []  # a reconnect: the message is left alone

    player.last_action = ("skip", 7, {}, 0)
    await channel.cog._send_controller(player, track=song, dedupe=True)
    await channel.cog._send_controller(player, track=song, dedupe=True)
    assert len(channel.edits) == 1 and len(channel.posts) == 1
