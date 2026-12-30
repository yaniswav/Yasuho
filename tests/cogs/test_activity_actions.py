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

from cogs.music import music, room_view, voteskip
from cogs.music.player import Player
from cogs.system import activity_actions
from cogs.system.dashboard_music_actions import _MUSIC_LOCKS
from tools import i18n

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
        self.cog._snapshot, self.cog._clear = AsyncMock(), AsyncMock()
        self.cog._show_ended = AsyncMock()
        self.cog.skip_votes = voteskip.SkipVotes()
        self.cog.lyrics_sessions = {}
        self.cog._is_247_active = lambda _guild_id: False
        self.cog._is_music_manager = AsyncMock(return_value=False)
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
        return types.SimpleNamespace(edit=AsyncMock())

    def act(self, do, to=None, *, by=DJ, song=None):
        song = self.player.playback if song is None else song
        return activity_actions.act(self.bot, by, do, song, to)

    def id_of(self, title):
        return next(
            room_view.song_id(t) for t in self.player.queue.tracks if t.title == title
        )


@pytest.fixture
def room(monkeypatch):
    _MUSIC_LOCKS.clear()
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
        "why": "", "can": {"control": True, "next": True, "previous": True}
    }
    listener = await rights(LISTENER)
    assert listener["can"] == {"control": False, "next": True, "previous": False}
    assert "Only a DJ" in listener["why"]
    room.player.blocked.add(LISTENER)
    blocked = await rights(LISTENER)
    assert not any(blocked["can"].values()) and "blocked you" in blocked["why"]
