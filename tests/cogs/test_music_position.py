"""The place in a song around a change of song and a pause, on sonolink's own player."""

import asyncio
import time
import types

import pytest

from tests.cogs.test_music_radio247 import _track

from cogs.music.player import Player


class _Lavalink:
    """Answers when told to, as over the network."""

    _resume_session = "session"
    _waiting_to_disconnect = {}

    def __init__(self):
        self._manager = self
        self.asked, self.answer = asyncio.Event(), asyncio.Event()

    async def update_player(self, **_request):
        self.asked.set()
        await self.answer.wait()
        return types.SimpleNamespace(track=None)


@pytest.fixture
def player():
    node = _Lavalink()
    made = Player(node=node)
    made._guild = types.SimpleNamespace(id=9)
    made._node = node
    made.queue.put([_track(name, title=name) for name in ("old", "now", "next")])
    made.queue.get(), made.queue.get()
    made._last_position, made._last_update = 167_000, time.monotonic()
    return made


@pytest.mark.parametrize("change", ["skip", "previous", "jump"])
async def test_a_new_song_never_shows_the_place_of_the_one_before(player, change):
    assert player.position >= 167_000
    if change == "jump":
        asked = asyncio.create_task(player.play(player.queue.pop_at(0)))
    else:
        asked = asyncio.create_task(getattr(player, change)())
    await asyncio.wait_for(player._node.asked.wait(), 2)
    assert player.current.title != "now" and player.position == 0
    player._node.answer.set()
    await asked
    assert 0 <= player.position < 1000


async def test_the_time_on_pause_is_not_played(player):
    player._node.answer.set()
    await player.pause()
    player._last_update -= 60  # a minute goes by
    assert 167_000 <= player.position < 168_000
    await player.resume()
    assert 167_000 <= player.position < 168_000
    player._last_update -= 5
    await player.resume()  # already playing: nothing to correct
    assert player.position >= 172_000
