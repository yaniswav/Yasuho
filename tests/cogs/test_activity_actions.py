"""What a member does from the player page: the real gates on a real queue.

The page only ever offers; ``activity_actions.act`` decides. Lavalink and Discord are
stand-ins, everything between the click and them is the real code.
"""

import asyncio
import types
from unittest.mock import AsyncMock

import discord
import pytest
import sonolink

from tests.cogs.test_music_radio247 import _track

from cogs.music import lyrics, music, room_view, voteskip
from cogs.music.player import Player
from cogs.system import activity_actions
from cogs.system.dashboard_music_actions import _MUSIC_LOCKS
from tools import i18n
from tools.quotas import QuotaRegistry, SlidingWindowQuota
from tools.rate_limit import FixedWindowRateLimiter

DJ, LISTENER, OTHER = 1, 3, 4


class _Player(Player):
    """The real queue and properties; what goes to Lavalink is only written down."""

    def __init__(self, channel):
        self.channel = channel
        self.dj, self.absent_dj_id, self.blocked = None, None, set()
        self.home, self.controller, self.last_action = None, None, None
        self.starting = None
        self._queue = sonolink.Queue()
        self._volume, self._paused = 60, False
        self._last_position, self._last_update = 30_000, 0
        self.lock = asyncio.Lock()
        self._autoplay_handler = types.SimpleNamespace(
            _lock=self.lock, _settings=types.SimpleNamespace(mode=None)
        )
        self.sent = []
        self.hold = None  # set to an Event to make Lavalink slow

    @property
    def autoplay(self):
        return sonolink.AutoPlayMode.DISABLED

    async def _send(self, *what):
        if self.hold is not None:
            await self.hold.wait()
        self.sent.append(what)

    async def pause(self):
        self._paused = True
        await self._send("pause")

    async def resume(self):
        self._paused = False
        await self._send("resume")

    async def set_volume(self, volume):
        self._volume = volume
        await self._send("volume", volume)

    async def seek(self, position):
        await self._send("seek", position)

    async def play(self, track, **_options):
        await self._send("play", track.identifier)
        return track

    async def skip(self):
        return await self.play(self._queue.get())

    async def previous(self):
        return await self.play(self._queue.previous())


def _result(found):
    return types.SimpleNamespace(
        result=found, is_error=lambda: False, is_empty=lambda: found is None
    )


class _Room:
    """A session on "now", with "a" and "b" waiting and "old" already played."""

    def __init__(self, monkeypatch):
        monkeypatch.setattr(activity_actions, "PANEL_SECONDS", 0.02)
        self.allowed = True
        self.members = {}
        self.guild = types.SimpleNamespace(
            id=9, unavailable=False, get_member=self.members.get, voice_client=None
        )
        self.channel = types.SimpleNamespace(
            id=5, guild=self.guild, members=[], sent=[], send=self._send,
            permissions_for=lambda _m: discord.Permissions(use_embedded_activities=self.allowed),
        )
        for uid in (DJ, LISTENER):
            self.join(uid)
        self.player = self.guild.voice_client = _Player(self.channel)
        self.player.dj = self.members[DJ]
        queue = self.player.queue
        queue.put([_track(name, title=name) for name in ("old", "now", "a", "b")])
        queue.get(), queue.get()
        self.cog = object.__new__(music.Music)
        self.cog.quotas = QuotaRegistry()
        self.cog._snapshot, self.cog._clear = AsyncMock(), AsyncMock()
        self.cog._show_ended = AsyncMock()
        self.cog.skip_votes = voteskip.SkipVotes()
        self.cog.lyrics_sessions = {}
        self.cog._is_247_active = lambda _guild_id: False
        self.cog._is_music_manager = AsyncMock(return_value=False)
        self.cog._nodes_connected = lambda: True
        self.cog._search = AsyncMock(return_value=_result([_track("x", title="x")]))
        self.webstats = types.SimpleNamespace(gateway_answers=AsyncMock(return_value=True))
        self.bot = self.cog.bot = types.SimpleNamespace(
            blacklist=set(), voice_clients=[self.player], db_pool=None,
            get_guild={9: self.guild}.get, user=types.SimpleNamespace(id=999),
            get_cog={"Music": self.cog, "Webstats": self.webstats}.get,
        )

    def join(self, uid):
        member = types.SimpleNamespace(
            id=uid, bot=False, mention=f"<@{uid}>", display_name=str(uid),
            guild=self.guild, roles=[], voice=types.SimpleNamespace(channel=self.channel),
            guild_permissions=discord.Permissions.none(),
        )
        self.members[uid] = member
        self.channel.members.append(member)
        return member

    async def _send(self, **message):
        self.channel.sent.append(message)
        return types.SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())

    def act(self, do, to=None, *, by=DJ, song=None):
        song = self.player.playback if song is None else song
        return activity_actions.act(self.bot, by, do, song, to)

    def add(self, track, *, by=LISTENER):
        return activity_actions.act(self.bot, by, "add", None, track)

    def search(self, query, *, by=LISTENER):
        return activity_actions.search(self.bot, by, query)

    def waiting(self):
        return [track.title for track in self.player.queue.tracks]

    def id_of(self, title):
        return next(
            room_view.song_id(t) for t in self.player.queue.tracks if t.title == title
        )


@pytest.fixture
def room(monkeypatch):
    _MUSIC_LOCKS.clear()
    monkeypatch.setattr(activity_actions, "_searches", SlidingWindowQuota(2, 10.0))
    monkeypatch.setattr(activity_actions, "_room_searches", SlidingWindowQuota(4, 10.0))
    lyrics._known.clear()
    monkeypatch.setattr(
        activity_actions,
        "_all_searches",
        FixedWindowRateLimiter(limit=10, window=10.0, capacity=1, clock=lambda: 0.0),
    )
    yield _Room(monkeypatch)
    _MUSIC_LOCKS.clear()


@pytest.mark.parametrize(
    "do, to, sent, noted",
    [
        ("pause", None, ("pause",), "pause"),
        ("next", None, ("play", "a"), "skip"),
        ("previous", None, ("play", "old"), "back"),
        ("seek", 93, ("seek", 93_000), "seek"),
        ("volume", 80, ("volume", 80), "volume"),
        ("play", "b", ("play", "b"), "jump"),
    ],
)
async def test_each_action_does_what_the_panel_does(room, do, to, sent, noted):
    before = room.player.playback
    room.player.current._data.info.length = 200_000
    assert await room.act(do, room.id_of(to) if do == "play" else to) == ""
    assert sent in room.player.sent
    assert room.player.last_action[:2] == (noted, DJ)
    assert (room.player.playback != before) is (do in ("next", "previous", "play"))
    assert not _MUSIC_LOCKS[9].locked()


async def test_resume_and_a_pause_that_is_already_there(room):
    assert await room.act("resume") == "" and room.player.sent == []
    await room.act("pause")
    assert await room.act("resume") == ""
    assert room.player.sent == [("pause",), ("resume",)]


def _elsewhere(room):
    room.members[DJ].voice.channel = types.SimpleNamespace(id=6)


REFUSALS = {
    "another room": (_elsewhere, "my voice channel"),
    "gone": (lambda room: room.members.clear(), "my voice channel"),
    "activities not allowed": (lambda room: setattr(room, "allowed", False), "my voice channel"),
    "blacklisted": (lambda room: room.bot.blacklist.add(DJ), "my voice channel"),
    "blocked": (lambda room: room.player.blocked.add(DJ), "blocked you"),
    "another song": (lambda room: room.player.queue.get(), "already ended"),
    "a new session": (
        lambda room: setattr(room.guild, "voice_client", object()), "my voice channel"
    ),
}
ACTIONS = [("pause", None), ("next", None), ("previous", None), ("seek", 5), ("volume", 5)]


@pytest.mark.parametrize("do, to", ACTIONS)
@pytest.mark.parametrize("change, words", REFUSALS.values(), ids=REFUSALS)
async def test_who_may_not_changes_nothing(room, do, to, change, words):
    song = room.player.playback
    change(room)
    assert words in await room.act(do, to, song=song)
    assert room.player.sent == []


@pytest.mark.parametrize("do, to", ACTIONS)
@pytest.mark.parametrize("change, words", REFUSALS.values(), ids=REFUSALS)
async def test_rights_lost_while_waiting_for_the_lock(room, do, to, change, words):
    song = room.player.playback
    async with _MUSIC_LOCKS[9]:
        asked = asyncio.create_task(room.act(do, to, song=song))
        await asyncio.sleep(0.01)
        change(room)
    assert words in await asked
    assert room.player.sent == []


async def test_only_a_dj_controls_but_anybody_may_ask_for_the_next_song(room):
    for do, to in ACTIONS:
        if do != "next":
            assert "Only a DJ" in await room.act(do, to, by=LISTENER)
    assert room.player.sent == []
    assert await room.act("next", by=LISTENER) == ""  # two people: no vote
    assert room.player.sent == [("play", "a")]


async def test_nothing_is_done_while_discord_does_not_answer(room):
    room.webstats.gateway_answers.return_value = False
    assert "can't be reached" in await room.act("pause")
    assert room.player.sent == []


async def test_somebody_who_left_unseen_is_found_out(room):
    async def answers(_guild):  # the events that were stuck come with the answer
        _elsewhere(room)
        return True

    room.webstats.gateway_answers = answers
    assert "my voice channel" in await room.act("pause")
    assert room.player.sent == []


async def test_two_people_pressing_next_skip_one_song(room):
    room.player.hold = asyncio.Event()
    song = room.player.playback
    both = [
        asyncio.create_task(room.act("next", by=uid, song=song)) for uid in (DJ, LISTENER)
    ]
    await asyncio.sleep(0.01)
    room.player.hold.set()
    texts = await asyncio.gather(*both)
    assert texts[0] == "" and "already ended" in texts[1]
    assert room.player.sent == [("play", "a")]


async def test_nothing_is_done_while_autoplay_looks_for_a_song(room):
    async with room.player.lock:
        assert "already ended" in await room.act("next")
    assert room.player.sent == []


async def test_a_lock_held_too_long_gives_up(room, monkeypatch):
    monkeypatch.setattr(activity_actions, "LOCK_SECONDS", 0.02)
    async with _MUSIC_LOCKS[9]:
        with pytest.raises(TimeoutError):
            await room.act("pause")
    room.player.hold = asyncio.Event()
    asked = asyncio.create_task(room.act("pause"))
    await asyncio.sleep(0.05)  # only the lock has a limit, not the action
    room.player.hold.set()
    assert await asked == "" and room.player.sent == [("pause",)]


async def test_the_next_song_goes_to_a_vote_in_a_full_room(room):
    room.join(OTHER)
    with i18n.locale("fr"):
        text = await room.act("next", by=LISTENER)
        assert text == i18n._("Started a vote to skip.") != "Started a vote to skip."
    assert room.player.sent == []
    assert len(room.channel.sent) == 1  # no home channel: the voice channel's own chat
    assert await room.act("next", by=OTHER) == "Skipped by vote."
    assert room.player.sent == [("play", "a")]
    assert len(room.channel.sent) == 1


async def test_no_vote_for_a_song_nothing_can_follow(room):
    room.join(OTHER)
    room.player.queue.clear()
    for mode in (sonolink.QueueMode.NORMAL, sonolink.QueueMode.LOOP):
        room.player.queue.mode = mode
        assert "nothing left" in await room.act("next", by=LISTENER)
        assert room.player.queue.mode is mode
    assert room.channel.sent == [] and room.player.sent == []


async def test_what_cannot_be_done_says_why(room):
    gone = room.id_of("b")
    room.player.queue.pop_at(1)
    room.player.sent.clear()
    assert "no longer in the queue" in await room.act("play", gone)
    room.player.current._data.info.is_stream = True
    assert "live stream" in await room.act("seek", 5)
    room.player.queue.history.clear()
    assert "no previous track" in await room.act("previous")
    assert room.player.sent == []


async def test_a_song_that_moved_is_still_the_one_that_plays(room):
    wanted = room.id_of("b")
    room.player.queue.put_at(0, _track("c", title="c"))
    assert await room.act("play", wanted) == ""
    assert room.player.sent == [("play", "b")]


async def test_the_panel_is_drawn_once_for_several_changes(room, monkeypatch):
    drawn = AsyncMock()
    monkeypatch.setattr(activity_actions, "refresh_panel", drawn)
    for volume in (10, 20, 30):
        await room.act("volume", volume)
    await asyncio.sleep(0.06)
    drawn.assert_awaited_once_with(room.player, keep_rendered_id=True)
    await room.act("volume", 40)
    await asyncio.sleep(0.06)
    assert drawn.await_count == 2 and not activity_actions._redrawing


async def test_what_the_page_offers(room):
    rights = lambda uid: activity_actions.rights(  # noqa: E731
        room.cog, room.player, room.members[uid]
    )
    assert await rights(DJ) == {
        "why": "",
        "can": {
            "control": True, "next": True, "previous": True, "add": True, "shuffle": True
        },
        "loop": 0,
    }
    listener = await rights(LISTENER)
    assert listener["can"] == {
        "control": False, "next": True, "previous": False, "add": True, "shuffle": False
    }
    assert "Only a DJ" in listener["why"]
    room.player.blocked.add(LISTENER)
    blocked = await rights(LISTENER)
    assert not any(blocked["can"].values()) and "blocked you" in blocked["why"]


# -- adding a song ----------------------------------------------------------------
async def test_anybody_in_the_room_adds_a_song(room, monkeypatch):
    drawn = AsyncMock()
    monkeypatch.setattr(activity_actions, "refresh_panel", drawn)
    assert await room.add(_track("x", title="x")) == "Added to the queue at position 3."
    assert room.waiting() == ["a", "b", "x"] and room.player.sent == []
    assert room.player.queue.tracks[-1].extras.requester == LISTENER
    assert room.player.last_action[:2] == ("add", LISTENER)
    room.cog._snapshot.assert_awaited_once()
    await asyncio.sleep(0.06)
    drawn.assert_awaited_once_with(room.player, keep_rendered_id=True)


async def test_a_song_added_to_a_silent_player_starts(room):
    room.player.queue.reset()
    assert room.player.current is None
    assert await room.add(_track("x", title="x")) == "Now Playing"
    assert room.player.sent == [("play", "x")]


async def test_an_added_song_waits_for_a_pause_and_for_autoplay(room):
    await room.act("pause")
    room.player.sent.clear()
    await room.add(_track("x", title="x"))
    async with room.player.lock:
        await room.add(_track("y", title="y"))
    assert room.waiting() == ["a", "b", "x", "y"]
    assert room.player.sent == [] and room.player.paused


async def test_an_added_song_takes_over_from_the_24_7_playlist(room):
    room.player.queue.clear()
    room.player.current._extras.radio247 = True
    assert await room.add(_track("x", title="x")) == "Now Playing"
    assert room.player.sent == [("play", "x")]


ROOM_REFUSALS = {name: case for name, case in REFUSALS.items() if name != "another song"}


@pytest.mark.parametrize("change, words", ROOM_REFUSALS.values(), ids=ROOM_REFUSALS)
async def test_who_may_not_neither_searches_nor_adds(room, change, words):
    change(room)
    assert words in await room.add(_track("x"), by=DJ)
    for _ in range(3):  # and uses up nothing
        assert words in await room.search("x", by=DJ)
    room.cog._search.assert_not_awaited()
    assert room.waiting() == ["a", "b"]
    assert activity_actions._all_searches.stats()["hits"] == 0


@pytest.mark.parametrize("change, words", ROOM_REFUSALS.values(), ids=ROOM_REFUSALS)
async def test_a_right_to_add_lost_while_waiting_for_the_lock(room, change, words):
    async with _MUSIC_LOCKS[9]:
        asked = asyncio.create_task(room.add(_track("x"), by=DJ))
        await asyncio.sleep(0.01)
        change(room)
    assert words in await asked and room.waiting() == ["a", "b"]


async def test_nothing_is_searched_nor_added_while_discord_does_not_answer(room):
    room.webstats.gateway_answers.return_value = False
    assert "can't be reached" in await room.add(_track("x"))
    assert "can't be reached" in await room.search("x")
    room.cog._search.assert_not_awaited()
    assert room.waiting() == ["a", "b"]


async def test_the_share_of_each_person_holds_for_two_pages_at_once(room, monkeypatch):
    monkeypatch.setattr(music.fairqueue, "MAX_SHARE", 1)
    monkeypatch.setattr(music.fairqueue, "MIN_SHARE", 1)
    texts = await asyncio.gather(*(room.add(_track(n, title=n)) for n in "xy"))
    assert texts[0].startswith("Added") and "maximum of 1 track" in texts[1]
    assert room.waiting() == ["a", "b", "x"]


async def test_a_full_queue_says_so(room, monkeypatch):
    monkeypatch.setattr(music, "MAX_QUEUE_TRACKS", 2)
    assert "queue is full" in await room.add(_track("x"))
    assert room.waiting() == ["a", "b"]


async def test_two_songs_added_to_a_silent_player_start_once(room):
    room.player.queue.reset()
    texts = await asyncio.gather(*(room.add(_track(n, title=n)) for n in "xy"))
    assert texts == ["Now Playing", "Added to the queue at position 1."]
    assert room.player.sent == [("play", "x")]


async def test_one_result_added_twice_is_two_songs(room):
    song = _track("x", title="x")
    assert [await room.add(song), await room.add(song)] == [
        "Added to the queue at position 3.", "Added to the queue at position 4.",
    ]
    first, second = room.player.queue.tracks[-2:]
    assert first is not second and first is not song


async def test_the_place_told_is_the_real_one(room, monkeypatch):
    monkeypatch.setattr(
        room.cog, "_queue_plan",
        AsyncMock(return_value=music.fairqueue.QueuePlan(
            fair=True, dj_priority=False, member_cap=None, manager=False
        )), raising=False,
    )
    for track in room.player.queue.tracks:
        track.extras.requester = DJ
    text = await room.add(_track("x", title="x"))
    assert text == f"Added to the queue at position {room.waiting().index('x') + 1}."
    assert room.waiting()[-1] != "x"


# -- searching --------------------------------------------------------------------
async def test_a_search_gives_ten_songs_at_most(room):
    many = [_track(str(n), length=0) for n in range(25)]  # no length: falsy songs
    room.cog._search.return_value = _result(many)
    assert await room.search("words") == many[:10]
    assert activity_actions.count(many[:10]) == "10 tracks"
    room.cog._search.assert_awaited_once_with("words", asker=LISTENER)
    room.cog._search.return_value = None
    assert await room.search("words") == []
    assert "Could not find" in activity_actions.count([])


async def test_a_link_gives_one_song(room):
    songs = [_track("one", length=0), _track("two")]
    room.cog._search.return_value = _result(songs)
    assert await room.search("https://youtu.be/one") == [songs[0]]


async def test_a_search_without_lavalink_says_so(room):
    room.cog._nodes_connected = lambda: False
    assert "Music is unavailable" in await room.search("words")
    room.cog._search.assert_not_awaited()


async def test_one_room_does_not_take_every_search(room):
    for uid in range(10, 13):
        room.join(uid)
    said = [await room.search("words", by=uid) for uid in (10, 10, 11, 11, 12)]
    assert [type(one) for one in said] == [list] * 4 + [str] and "Slow down" in said[-1]


async def test_the_page_stops_starting_songs_when_asked_too_often(room):
    room.cog.quotas.start_guild = SlidingWindowQuota(0, 30.0)
    assert "Slow down" in await room.act("next")
    assert "Slow down" in await room.act("play", to="b")


async def test_searches_are_limited_for_one_member_and_for_everybody(
    room, caplog, monkeypatch
):
    monkeypatch.setattr(activity_actions, "_room_searches", SlidingWindowQuota(99, 10.0))
    assert [type(await room.search("words")) for _ in range(2)] == [list, list]
    assert "Slow down" in await room.search("words")
    for uid in range(10, 14):
        room.join(uid)
        for _ in range(2):
            assert type(await room.search("words", by=uid)) is list
    room.join(20)
    for _ in range(2):
        assert "can't be reached" in await room.search("secret words", by=20)
    assert room.cog._search.await_count == 10
    assert [r.message for r in caplog.records] == ["Player page: too many searches at once"]


async def test_a_search_that_takes_too_long_is_cut(room, monkeypatch):
    monkeypatch.setattr(activity_actions, "SEARCH_SECONDS", 0.02)
    room.cog._search = lambda _query, **_asker: asyncio.sleep(5)
    with pytest.raises(TimeoutError):  # the page is told by activity._act
        await room.search("words")


# -- a song added while Autoplay looks for one in vain ------------------------------
async def test_a_skip_that_finds_nothing_starts_what_was_added_meanwhile(room):
    room.player.queue.clear()
    monkey = room.player

    async def skip():
        monkey.queue.put(_track("x", title="x"))  # during the search
        monkey.queue.current_track = None
        raise sonolink.QueueEmpty

    monkey.skip = skip
    monkey._autoplay_handler._settings.mode = sonolink.AutoPlayMode.ENABLED
    type(monkey).autoplay = property(lambda _self: sonolink.AutoPlayMode.ENABLED)
    try:
        assert await room.act("next") == ""
    finally:
        type(monkey).autoplay = property(lambda _self: sonolink.AutoPlayMode.DISABLED)
    assert monkey.sent == [("play", "x")]
    room.cog._clear.assert_not_awaited()


@pytest.mark.parametrize("natural", [True, False])
async def test_the_end_of_a_song_starts_what_was_added_meanwhile(room, natural):
    room.cog._count_failures = AsyncMock()
    room.player.queue.current_track = None
    event = types.SimpleNamespace(
        reason=types.SimpleNamespace(can_start_next=natural), track=None, original=None
    )
    await room.cog.on_sonolink_track_end(room.player, event)
    assert room.player.sent == ([("play", "a")] if natural else [])
    assert room.cog._show_ended.await_count == (not natural)


async def test_a_skipped_mix_starts_what_was_added_meanwhile(room, monkeypatch):
    monkeypatch.setattr(music, "decide_anti_mix_skip", lambda *_args: (True, 1))
    room.cog.lyrics_sessions = types.SimpleNamespace(notify_track=AsyncMock())
    room.cog.skip_votes = types.SimpleNamespace(notify_track=AsyncMock())
    player = room.player
    player.queue.clear()

    async def skip():
        player.queue.put(_track("x", title="x"))
        player.queue.current_track = None
        raise sonolink.QueueEmpty

    player.skip = skip
    event = types.SimpleNamespace(track=player.current, original=player.current)
    await room.cog.on_sonolink_track_start(player, event)
    assert player.sent == [("play", "x")]
    room.cog._show_ended.assert_not_awaited()


async def test_a_start_lavalink_refuses_leaves_the_song_waiting(room, caplog):
    player = room.player
    player.queue.current_track = None
    player.play = AsyncMock(side_effect=sonolink.SonoLinkException("down"))
    assert await music.start_left_over(player) is None
    assert player.current is None and room.waiting() == ["a", "b"]
    assert "Could not start the song" in caplog.text
    del player.play  # the next add starts it
    await room.add(_track("x", title="x"))
    assert player.sent == [("play", "a")] and room.waiting() == ["b", "x"]


async def test_a_malformed_link_says_nothing_found_and_logs_no_word(room, caplog):
    del room.cog._search
    room.bot.sl_client = None  # never reached
    assert await room.search("http://[abc]/my-private-words") == []
    assert "private" not in caplog.text and "Traceback" not in caplog.text


async def test_nothing_is_done_on_a_server_that_turned_the_page_off(room, monkeypatch):
    monkeypatch.setattr(
        activity_actions.guild_config, "player_page_enabled", AsyncMock(return_value=False)
    )
    assert "turned off" in await room.act("pause")
    assert "turned off" in await room.add(_track("x"))
    assert "turned off" in await room.search("words")
    room.cog._search.assert_not_awaited()
    assert room.player.sent == [] and room.waiting() == ["a", "b"]


@pytest.mark.parametrize("do, to", [("pause", None), ("add", _track("x"))])
async def test_turned_off_while_an_order_waits_for_the_lock(room, monkeypatch, do, to):
    on = {9: True}

    async def enabled(_pool, guild_id):
        return on[guild_id]

    monkeypatch.setattr(activity_actions.guild_config, "player_page_enabled", enabled)
    song = None if do == "add" else room.player.playback
    async with _MUSIC_LOCKS[9]:
        asked = asyncio.create_task(
            activity_actions.act(room.bot, DJ, do, song, to)
        )
        await asyncio.sleep(0.01)
        on[9] = False
    assert "turned off" in await asked
    assert room.player.sent == [] and room.waiting() == ["a", "b"]


async def test_turned_off_during_a_search(room, monkeypatch):
    answers = iter([True, False])

    async def enabled(_pool, _guild_id):
        return next(answers)

    monkeypatch.setattr(activity_actions.guild_config, "player_page_enabled", enabled)
    assert "turned off" in await room.search("words")
    room.cog._search.assert_awaited_once()


# -- loop, shuffle, favourites, lyrics ---------------------------------------
@pytest.mark.parametrize("to, mode, noted", [(1, "LOOP_ALL", "loop_all"), (2, "LOOP", "loop_track"), (0, "NORMAL", "loop_off")])
async def test_the_loop_goes_where_it_is_asked(room, to, mode, noted):
    assert await room.act("loop", to) == ""
    assert room.player.queue.mode == getattr(sonolink.QueueMode, mode)
    assert room.player.last_action[0] == noted
    rights = await activity_actions.rights(room.cog, room.player, room.members[DJ])
    assert rights["loop"] == to


async def test_shuffle_needs_two_songs(room):
    assert await room.act("shuffle") == ""
    assert sorted(room.waiting()) == ["a", "b"] and room.player.last_action[0] == "shuffle"
    room.player.queue.get()
    rights = await activity_actions.rights(room.cog, room.player, room.members[DJ])
    assert rights["can"]["shuffle"] is False
    assert "before shuffling" in await room.act("shuffle")


@pytest.mark.parametrize("do, to", [("shuffle", None), ("loop", 1)])
async def test_loop_and_shuffle_are_for_the_dj(room, do, to):
    assert "Only a DJ" in await room.act(do, to, by=LISTENER)
    assert room.player.queue.mode == sonolink.QueueMode.NORMAL
    assert room.waiting() == ["a", "b"] and room.player.last_action is None


async def test_a_favourite_is_personal(room, monkeypatch):
    room.cog.add_favourite = AsyncMock(return_value="added")
    room.cog.delete_favourite = AsyncMock(return_value=True)
    room.player.blocked.add(LISTENER)  # it changes nothing for the others
    song = room.player.playback
    assert await activity_actions.favorite(room.bot, LISTENER, song, 1) == ""
    room.cog.add_favourite.assert_awaited_once_with(LISTENER, room.player.current)
    assert await activity_actions.favorite(room.bot, LISTENER, song, 0) == ""
    room.cog.delete_favourite.assert_awaited_once_with(LISTENER, room.player.current.identifier)
    assert "already ended" in await activity_actions.favorite(room.bot, LISTENER, song + 1, 1)
    assert "my voice channel" in await activity_actions.favorite(room.bot, OTHER, song, 1)
    room.cog.add_favourite.return_value = "full"
    monkeypatch.setattr(activity_actions.views, "favourites_full", lambda *_a: "full!")
    assert await activity_actions.favorite(room.bot, LISTENER, song, 1) == "full!"
    assert room.player.last_action is None


def _lyrics(monkeypatch, result, before=lambda: None):
    asked = []

    async def fetch(player):
        asked.append(player)
        before()
        return result

    monkeypatch.setattr(activity_actions.lyrics, "fetch_lyrics", fetch)
    return asked


async def test_the_lyrics_of_the_song(room, monkeypatch):
    room.cog.quotas = QuotaRegistry()
    timed = lyrics.parse_lyrics({"source": "S", "lines": [{"timestamp": 1500, "line": "la"}]})
    asked, song = _lyrics(monkeypatch, timed), room.player.playback
    message = await activity_actions.find_lyrics(room.bot, LISTENER, song)
    assert message == {"t": "lyrics", "n": song, "lines": [(1.5, "la")], "text": "", "source": "S"}
    _lyrics(monkeypatch, lyrics.parse_lyrics({"text": "words"}))
    assert (await activity_actions.find_lyrics(room.bot, DJ, song))["text"] == "words"
    _lyrics(monkeypatch, lyrics.parse_lyrics(None))
    nothing = await activity_actions.find_lyrics(room.bot, DJ, song)
    assert nothing["lines"] == [] and nothing["text"] == ""
    assert len(asked) == 1


async def test_lyrics_that_come_too_late_or_too_often(room, monkeypatch):
    room.cog.quotas = QuotaRegistry()
    song = room.player.playback

    def next_song():
        room.player.queue.get()

    _lyrics(monkeypatch, lyrics.parse_lyrics({"text": "old"}), next_song)
    assert "already ended" in await activity_actions.find_lyrics(room.bot, LISTENER, song)
    asked = _lyrics(monkeypatch, lyrics.parse_lyrics(None))
    room.cog.quotas.lyrics_guild = SlidingWindowQuota(1, 60.0)
    room.cog.quotas.lyrics_guild.hit(9)
    now = room.player.playback
    assert "too many lyrics" in await activity_actions.find_lyrics(room.bot, LISTENER, now)
    assert asked == []


@pytest.mark.parametrize(
    "text, order",
    [
        ('{"do":"loop","n":1,"to":2}', ("loop", 1, 2)),
        ('{"do":"loop","n":1,"to":3}', None),
        ('{"do":"favorite","n":1,"to":0}', ("favorite", 1, 0)),
        ('{"do":"favorite","n":1}', None),
        ('{"do":"lyrics","n":1}', ("lyrics", 1, None)),
        ('{"do":"shuffle","n":1,"to":1}', None),
    ],
)
def test_the_new_orders_are_read_strictly(text, order):
    assert activity_actions.read(text) == order


async def test_the_lyrics_cost_nothing_while_music_is_down(room, monkeypatch):
    room.cog.quotas = QuotaRegistry()
    asked, song = _lyrics(monkeypatch, lyrics.parse_lyrics(None)), room.player.playback
    room.cog._nodes_connected = lambda: False
    assert "unavailable" in await activity_actions.find_lyrics(room.bot, LISTENER, song)
    assert asked == [] and room.cog.quotas.lyrics_user.remaining(LISTENER) > 0


async def test_one_member_cannot_look_up_lyrics_for_ever(room, monkeypatch):
    room.cog.quotas = QuotaRegistry()
    room.cog.quotas.lyrics_user = SlidingWindowQuota(1, 60.0)
    asked, song = _lyrics(monkeypatch, lyrics.parse_lyrics(None)), room.player.playback
    await activity_actions.find_lyrics(room.bot, LISTENER, song)
    assert "too many times" in await activity_actions.find_lyrics(room.bot, LISTENER, song)
    assert isinstance(await activity_actions.find_lyrics(room.bot, DJ, song), dict)
    assert len(asked) == 2
