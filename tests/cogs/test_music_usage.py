"""Every way a member can start music is counted once, with how it ended.

The real entry points run on the fakes of test_music_kept_song.
"""

import contextlib
import datetime
import types
from collections import Counter

import discord
import pytest

from tests.cogs.test_music_kept_song import (  # noqa: F401
    _click,
    _join,
    _play,
    _play_ctx,
    _room,
    world,
)
from tests.cogs.test_music_room_gates import _Player, _Result, _Track

from cogs.music import always_on, music, player, requests, search, vibes, views
from tools import music_usage, premium, settings


@pytest.fixture(autouse=True)
def counts(world, monkeypatch):  # noqa: F811
    """What was counted, by outcome."""
    monkeypatch.setattr(music.discord, "Member", types.SimpleNamespace)
    stats = types.SimpleNamespace(music=Counter())
    world.cog.bot.get_cog = lambda name: stats if name == "BotStats" else None
    world.cog.bot.premium = types.SimpleNamespace(
        for_guild=lambda _id: premium.GUILD_FREE, for_user=lambda _id: premium.USER_FREE
    )
    world.cog.always_on = types.SimpleNamespace(is_enabled=lambda _id: False)
    requests._REQUEST_DEBOUNCE._seen.clear()
    monkeypatch.setattr(_Player, "played_ids", vibes.PlayedTracks(), raising=False)

    def read():
        assert {day for day, _outcome in stats.music} <= {
            datetime.datetime.now(datetime.timezone.utc).date()
        }
        return {outcome: n for (_day, outcome), n in stats.music.items()}

    return read


def _sit(world, **kwargs):  # noqa: F811
    room = _room(world, **kwargs)
    world.member.voice = types.SimpleNamespace(channel=room)
    return room


def _hear(world):  # noqa: F811
    music_usage.ended(world.cog.bot, world.guild.voice_client, music_usage.HEARD)


# --- the entry points -------------------------------------------------------

ENTRY = types.SimpleNamespace(
    title="Picked", subtitle="", uri="https://youtu.be/x", duration_ms=1000
)
ROWS = [
    {
        "identifier": "a",
        "encoded": "enc",
        "uri": "u",
        "title": "A",
        "author": "B",
        "added_at": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
    }
]


async def _by_play(w):
    await _play(w, "my song")


async def _by_picker(w):
    picker = types.SimpleNamespace(cog=w.cog, entries=(ENTRY,))
    await search.PlayPickerView.choose(picker, _click(w), 0)


async def _by_search(w):
    browser = types.SimpleNamespace(
        cog=w.cog,
        active_tab=search.TAB_TRACKS,
        results=types.SimpleNamespace(entries_for=lambda _tab: (ENTRY,)),
    )
    await search.SearchBrowser.pick(browser, _click(w), 0)


async def _by_play_with_picker(w):
    """/play with the picker preference on: only a search that fails starts here."""
    ctx = _play_ctx(w)
    ctx.interaction = object()
    assert await search.maybe_play_picker(w.cog, ctx, "my song")


async def _by_artist(w):
    browser = types.SimpleNamespace(
        cog=w.cog,
        active_tab=search.TAB_ARTISTS,
        results=types.SimpleNamespace(entries_for=lambda _tab: (ENTRY,)),
    )
    await search.SearchBrowser.pick(browser, _click(w), 0)


async def _by_vibe_search(w):
    modal = views._VibeSearchModal(w.cog, w.member.id)
    modal.query_field._value = "my song"
    await modal.on_submit(_click(w))


async def _by_genre(w):
    click = _click(w)
    click.response.send_message = click.followup.send
    await w.cog._start_genre(click, vibes.GENRE_CATALOG[0])


async def _by_request_panel(w):
    await w.cog.submit_request(_click(w), "my song")


async def _by_favourites(w, rows=ROWS):
    async def fetch(_user_id):
        return rows

    w.cog._fetch_favourites = fetch
    await music.Music.playlist_play.callback(w.cog, _play_ctx(w))


async def _by_favourite_card(w):
    click = _click(w)

    async def edit(**_kw):
        return None

    click.edit_original_response = edit
    w.member.display_name = "Someone"
    card = views.FavouritesCard(w.cog, w.member.id, w.member, ROWS)
    await card._play_one(click, ROWS[0])


async def _by_server_playlist(w, *, found=True, active=True):
    async def fetch(_guild_id, _norm):
        return {"name": "Mix", "track_count": 1, "tracks": ["enc"]} if found else None

    async def archival(_guild_id, _cap):
        return types.SimpleNamespace(is_active=lambda _norm: active)

    w.cog._fetch_guild_playlist = fetch
    w.cog._guild_playlist_archival = archival
    await music.Music.serverplaylist_play.callback(w.cog, _play_ctx(w), name="Mix")


SEARCHES = [
    _by_play,
    _by_picker,
    _by_search,
    _by_vibe_search,
    _by_genre,
    _by_request_panel,
]
STORED = [_by_favourites, _by_favourite_card, _by_server_playlist]


class _SickNode(Exception):
    """A dropped connection, a timeout, a refused password: not "no node"."""


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """The picker preference is on, and no answer needs a real interaction."""

    async def wants_picker(*_args):
        return True

    async def nothing(*_a, **_kw):
        return None

    monkeypatch.setattr(settings, "get_user", wants_picker)
    monkeypatch.setattr(views.interactions, "notify_failure", nothing)


@pytest.fixture(autouse=True)
def node(world):  # noqa: F811
    """A node that finds and decodes one track, until a test breaks it."""

    async def decode_tracks(*blobs):
        return [_Track("Saved") for _blob in blobs]

    world.cog.bot.sl_client.decode_tracks = decode_tracks
    return world.cog.bot.sl_client


@pytest.mark.parametrize("start", SEARCHES + STORED)
async def test_a_start_is_asked_once_and_heard_once(world, counts, start):  # noqa: F811
    _sit(world)
    await start(world)
    assert world.guild.voice_client.current is not None
    assert counts() == {"asked": 1}

    _hear(world)
    _hear(world)  # the next track moves too
    await _play(world, "one more")  # and a song joins the running session
    _hear(world)
    assert counts() == {"asked": 1, "heard": 1}


@pytest.mark.parametrize("start", SEARCHES + STORED)
async def test_out_of_voice_is_told_apart(world, counts, start):  # noqa: F811
    await start(world)
    assert counts() == {"asked": 1, "not_in_voice": 1}


@pytest.mark.parametrize("start", SEARCHES + STORED)
@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("timeout"),
        discord.ClientException("no"),
        RuntimeError("no node"),
    ],
)
async def test_a_failed_join_is_told_apart(world, counts, start, error):  # noqa: F811
    async def connect(cls=None, timeout=None):
        raise error

    _sit(world, connect=connect)
    await start(world)
    assert counts() == {"asked": 1, "join_failed": 1}


@pytest.mark.parametrize("start", SEARCHES + STORED)
@pytest.mark.parametrize("connect, full", [(False, False), (True, True)])
async def test_a_join_the_server_refuses_is_told_apart(
    world, counts, start, connect, full  # noqa: F811
):
    room = _sit(world)
    room.guild = types.SimpleNamespace(id=99, me=types.SimpleNamespace(id=1))
    room.voice_states = {9: None}
    room.user_limit = 1 if full else 0
    room.permissions_for = lambda _who: types.SimpleNamespace(
        view_channel=True, connect=connect, move_members=False, speak=True
    )
    await start(world)
    assert counts() == {"asked": 1, "join_refused": 1}


@pytest.mark.parametrize("start", SEARCHES + STORED)
async def test_no_node_at_all_is_a_search_error(world, counts, start):  # noqa: F811
    world.cog._nodes_available = lambda: False
    _sit(world)
    await start(world)
    assert counts() == {"asked": 1, "search_error": 1}


def _answer(node, *, error=False, exc=None):
    result = _Result(None)
    result.is_error = lambda: error
    result.is_empty = lambda: not error

    async def search_track(_query, source=None):
        if exc is not None:
            raise exc
        return result

    node.search_track = search_track


@pytest.mark.parametrize("start", [*SEARCHES, _by_play_with_picker, _by_artist])
@pytest.mark.parametrize(
    "answer, outcome",
    [
        ({}, "not_found"),
        ({"error": True}, "search_error"),
        ({"exc": RuntimeError("no node")}, "search_error"),
        ({"exc": _SickNode()}, "search_error"),
    ],
)
async def test_a_search_that_gives_nothing_says_why(
    world, counts, node, start, answer, outcome  # noqa: F811
):
    _answer(node, **answer)
    _sit(world)
    with contextlib.suppress(_SickNode):  # reported by whoever owns the click
        await start(world)
    assert counts() == {"asked": 1, outcome: 1}

    # The bot stayed: what plays next is not this start any more.
    _hear(world)
    assert counts() == {"asked": 1, outcome: 1}


@pytest.mark.parametrize("failing_first", [True, False])
async def test_one_failed_genre_search_out_of_two_is_an_error(
    world, counts, node, failing_first  # noqa: F811
):
    answers = [failing_first, not failing_first]

    async def search_track(_query, source=None):
        error = answers.pop(0)
        return types.SimpleNamespace(
            result=None, is_error=lambda: error, is_empty=lambda: not error
        )

    node.search_track = search_track
    _sit(world)
    await _by_genre(world)
    assert answers == []
    assert counts() == {"asked": 1, "search_error": 1}


def _break_decode(node, exc):
    async def decode_tracks(*_blobs):
        raise exc

    node.decode_tracks = decode_tracks


@pytest.mark.parametrize("start", STORED)
@pytest.mark.parametrize("exc", [RuntimeError("no node"), _SickNode()])
async def test_saved_tracks_lavalink_cannot_load(
    world, counts, node, start, exc  # noqa: F811
):
    _break_decode(node, exc)
    _sit(world)
    with contextlib.suppress(_SickNode):
        await start(world)
    assert world.guild.voice_client is None
    assert counts() == {"asked": 1, "search_error": 1}


@pytest.mark.parametrize("start", SEARCHES + STORED)
async def test_a_track_lavalink_refuses_to_play_is_a_search_error(
    world, counts, monkeypatch, start  # noqa: F811
):
    async def play(_player, _track, **_kw):
        raise _SickNode

    monkeypatch.setattr(_Player, "play", play)
    _sit(world)
    with contextlib.suppress(_SickNode):
        await start(world)
    assert world.guild.voice_client is not None
    assert counts() == {"asked": 1, "search_error": 1}


async def _ask_for_missing_music(world, monkeypatch):  # noqa: F811
    """Four requests for saved music that is gone or archived."""

    async def refuse(*_a, **_kw):
        return None

    world.cog._refuse_with_upsell = refuse
    monkeypatch.setattr(views.premium_upsell, "for_user_refusal", refuse)
    with monkeypatch.context() as patch:
        patch.setattr(views.FavouritesCard, "_archived_ids", lambda _card: {"a"})
        await _by_favourite_card(world)
    await _by_favourites(world, rows=[])
    await _by_server_playlist(world, found=False)
    await _by_server_playlist(world, active=False)


async def test_saved_music_that_is_not_there(world, counts, monkeypatch):  # noqa: F811
    _sit(world)
    await _ask_for_missing_music(world, monkeypatch)
    assert counts() == {"asked": 4, "not_found": 4}


async def _private(_query):
    return "private-address"


async def test_an_unsafe_link_finds_nothing(world, counts, monkeypatch):  # noqa: F811
    monkeypatch.setattr(music.urlguard, "check_query", _private)
    _sit(world)
    await _play(world, "http://127.0.0.1/")
    assert counts() == {"asked": 1, "not_found": 1}


# --- what is no start -------------------------------------------------------


async def test_a_live_session_counts_nothing(world, counts, node):  # noqa: F811
    room = _sit(world)
    world.guild.voice_client = _Player(voice_channel=room, dj=world.member)
    for start in SEARCHES + STORED:
        world.guild.voice_client.home = None
        await start(world)
    _hear(world)
    assert counts() == {}


async def test_a_refusal_in_a_live_session_counts_nothing(
    world, counts, node, monkeypatch  # noqa: F811
):
    world.guild.voice_client = _Player(voice_channel=_sit(world), dj=world.member)
    searches = [*SEARCHES, _by_play_with_picker, _by_artist]

    async def ask(*starts):
        for start in starts:
            world.guild.voice_client.home = None
            requests._REQUEST_DEBOUNCE._seen.clear()
            with contextlib.suppress(_SickNode):
                await start(world)
            assert counts() == {}, start.__name__

    await _ask_for_missing_music(world, monkeypatch)
    assert counts() == {}
    for answer in ({}, {"error": True}, {"exc": _SickNode()}):
        _answer(node, **answer)
        await ask(*searches)
    for exc in (RuntimeError("no node"), _SickNode()):
        _break_decode(node, exc)
        await ask(*STORED)

    with monkeypatch.context() as patch:
        patch.setattr(music.urlguard, "check_query", _private)
        await ask(_by_play)
    voice, world.member.voice = world.member.voice, None
    await ask(*SEARCHES, *STORED)
    world.member.voice = voice
    world.cog._nodes_available = lambda: False
    await ask(*SEARCHES, *STORED)


@pytest.mark.parametrize("answer", [{}, {"exc": _SickNode()}])
@pytest.mark.parametrize("second", [_by_play, _by_genre])
async def test_a_failed_add_does_not_end_somebody_elses_start(
    world, counts, node, second, answer  # noqa: F811
):
    _sit(world)
    await _play(world, "my song")
    world.guild.voice_client.home = None
    _answer(node, **answer)
    with contextlib.suppress(_SickNode):
        await second(world)
    _hear(world)
    assert counts() == {"asked": 1, "heard": 1}


@pytest.mark.parametrize("second", SEARCHES + STORED)
async def test_a_failed_play_does_not_end_somebody_elses_start(
    world, counts, monkeypatch, second  # noqa: F811
):
    """The first request still searches when the second one fails to play."""

    async def play(_player, _track, **_kw):
        raise _SickNode

    live = _Player(voice_channel=_sit(world), dj=world.member)
    live.start_endings = music_usage.ENDINGS
    world.guild.voice_client = live
    monkeypatch.setattr(_Player, "play", play)
    with contextlib.suppress(_SickNode):
        await second(world)
    _hear(world)
    assert counts() == {"heard": 1}


async def test_a_join_nobody_asked_for_is_never_heard(
    world, counts, monkeypatch  # noqa: F811
):
    """24/7 here; restores and rejoins open their player at the same seam."""

    class Room(discord.VoiceChannel):
        def __init__(self):
            self.id = 3
            self.guild = world.guild

        async def connect(self, *, cls, timeout):
            world.guild.voice_client = cls(world.cog.bot, self)
            return world.guild.voice_client

    async def defaults(_player):
        return None

    room = Room()
    world.guild.get_channel = {3: room}.get
    world.cog.bot.get_guild = lambda _id: world.guild
    world.cog.always_on = always_on.AlwaysOnStore()
    world.cog._apply_server_defaults = defaults
    monkeypatch.setattr(music, "_bot_can_join", lambda *_args: True)

    await world.cog._bare_join_247(world.guild.id, channel=room)
    assert type(world.guild.voice_client) is player.Player
    _hear(world)
    assert counts() == {}


async def test_a_bare_play_asks_for_nothing_yet(world, counts):  # noqa: F811
    await world.cog._play_no_query(_play_ctx(world))
    assert counts() == {}


# --- a kept song ------------------------------------------------------------


async def test_a_kept_song_is_asked_once_and_can_be_heard(world, counts):  # noqa: F811
    await _play(world, "my song")
    assert counts() == {"asked": 1, "not_in_voice": 1}

    await _join(world, _room(world))
    assert world.guild.voice_client.current.title == "New"
    _hear(world)
    assert counts() == {"asked": 1, "not_in_voice": 1, "heard": 1}


async def test_a_kept_song_that_fails_later_adds_nothing(world, counts, node):  # noqa: F811
    async def connect(cls=None, timeout=None):
        raise ConnectionError("timeout")

    await _play(world, "one")
    await _join(world, _room(world, connect=connect))

    world.member.voice = None
    await _play(world, "two")
    await world.cog._fire_voice_watch(world.member)  # joined, and gone already
    (task,) = world.cog._kept_song_tasks
    await task

    world.cog._nodes_available = lambda: True
    await _play(world, "three")
    _answer(node)
    await _join(world, _room(world))
    assert counts() == {"asked": 3, "not_in_voice": 3}


# --- without the counter ----------------------------------------------------


async def test_music_plays_when_botstats_is_not_loaded(world):  # noqa: F811
    world.cog.bot.get_cog = lambda _name: None
    _sit(world)
    await _play(world, "my song")
    assert world.guild.voice_client.current.title == "New"
