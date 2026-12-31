"""Fair queue: round-robin insertion, DJ priority, the per-member cap.

``_Queue`` mirrors the slice of sonolink 1.4.0's ``Queue`` the code touches
(``tracks`` copy, ``put`` at the end, ``put_at``, ``len``), verified against the
installed source. Every guard has a negative control: with the mode off the
order is plain FIFO.
"""

from __future__ import annotations

import types

import pytest

import cogs.music.music as music_mod
from cogs.music import fairqueue, guild_config
from cogs.music.player import MAX_ENCODED, _first_track
from cogs.music.playlists_shared import decode_blobs
from tools import settings

GID = 7


class _Track:
    def __init__(self, name, requester=None, **extras):
        self.title = name
        self.extras = types.SimpleNamespace(requester=requester, **extras)

    def __repr__(self):
        return self.title


class _Queue:
    def __init__(self, tracks=()):
        self._items = list(tracks)
        self.autoplay_tracks = []
        self.puts = []

    @property
    def tracks(self):
        return list(self._items)

    def __len__(self):
        return len(self._items)

    def put(self, tracks):
        self.puts.append(tracks)
        self._items.extend([tracks] if isinstance(tracks, _Track) else list(tracks))

    def put_at(self, index, track):
        self._items.insert(index, track)


def _names(queue):
    return [t.title for t in queue.tracks]


def _batch(owner, n, queue_prefix=None):
    prefix = queue_prefix or "ABCDEFG"[owner - 1]
    return [_Track("{0}{1}".format(prefix, i + 1), owner) for i in range(n)]


FAIR = fairqueue.QueuePlan(fair=True)


def _add(queue, owner, n, plan=FAIR):
    tracks = _batch(owner, n)
    fairqueue.place(queue, tracks, owner, plan)
    return tracks


def test_two_requesters_interleave():
    q = _Queue()
    _add(q, 1, 3)
    _add(q, 2, 2)
    assert _names(q) == ["A1", "B1", "A2", "B2", "A3"]


def test_three_requesters_round_robin_in_arrival_order():
    q = _Queue()
    _add(q, 1, 1)
    _add(q, 2, 1)
    _add(q, 3, 1)
    _add(q, 1, 1)
    _add(q, 2, 1)
    assert _names(q) == ["A1", "B1", "C1", "A1", "B1"]
    q2 = _Queue()
    for owner in (1, 1, 1, 2, 3, 2, 1):
        _add(q2, owner, 1)
    assert [t.extras.requester for t in q2.tracks] == [1, 2, 3, 1, 2, 1, 1]


def test_bulk_add_is_counted_and_interleaved_with_the_lane():
    q = _Queue(_batch(2, 2))
    _add(q, 1, 3)
    assert _names(q) == ["B1", "A1", "B2", "A2", "A3"]


def test_two_bulk_adds_interleave_fully():
    q = _Queue()
    _add(q, 1, 3)
    _add(q, 2, 3)
    assert _names(q) == ["A1", "B1", "A2", "B2", "A3", "B3"]


def test_existing_fifo_content_is_never_reordered_only_inserted_into():
    legacy = _batch(1, 4) + _batch(2, 1)
    q = _Queue(legacy)
    _add(q, 1, 1)
    # A's new track lands after all of A's tracks, never ahead of one.
    assert _names(q) == ["A1", "A2", "A3", "A4", "B1", "A1"]
    q = _Queue(_batch(1, 4))
    _add(q, 3, 1)
    assert _names(q)[:2] == ["A1", "C1"]


def test_negative_control_fair_off_is_plain_fifo_with_the_legacy_put_shape():
    q = _Queue()
    plan = fairqueue.QueuePlan(fair=False)
    first, second = _batch(1, 3), _batch(2, 2)
    fairqueue.place(q, first, 1, plan)
    fairqueue.place(q, second, 2, plan)
    assert _names(q) == ["A1", "A2", "A3", "B1", "B2"]


def test_dj_priority_puts_manager_tracks_first_fifo_among_managers():
    q = _Queue()
    _add(q, 1, 2)
    manager = fairqueue.QueuePlan(fair=True, dj_priority=True, manager=True)
    first = [_Track("M1", 9)]
    fairqueue.place(q, first, 9, manager)
    second = [_Track("N1", 8)]
    fairqueue.place(q, second, 8, manager)
    assert _names(q) == ["M1", "N1", "A1", "A2"]
    # A regular member still interleaves BEHIND the manager block.
    _add(q, 2, 1)
    assert _names(q) == ["M1", "N1", "A1", "B1", "A2"]


def test_dj_priority_off_manager_is_an_ordinary_requester():
    q = _Queue()
    _add(q, 1, 2)
    plan = fairqueue.QueuePlan(fair=True, dj_priority=False, manager=True)
    fairqueue.place(q, [_Track("M1", 9)], 9, plan)
    assert _names(q) == ["A1", "M1", "A2"]


def test_manager_tracks_are_not_reordered_by_later_regular_adds():
    q = _Queue()
    manager = fairqueue.QueuePlan(fair=True, dj_priority=True, manager=True)
    fairqueue.place(q, [_Track("M1", 9), _Track("M2", 9)], 9, manager)
    _add(q, 1, 3)
    _add(q, 2, 1)
    assert _names(q)[:2] == ["M1", "M2"]


def test_priority_without_fair_still_keeps_regular_adds_fifo_behind_managers():
    q = _Queue()
    plan = fairqueue.QueuePlan(fair=False, dj_priority=True, manager=False)
    fairqueue.place(q, _batch(1, 2), 1, plan)
    mgr = fairqueue.QueuePlan(fair=False, dj_priority=True, manager=True)
    fairqueue.place(q, [_Track("M1", 9)], 9, mgr)
    fairqueue.place(q, _batch(2, 1), 2, plan)
    assert _names(q) == ["M1", "A1", "A2", "B1"]


def test_member_cap_counts_the_lane_and_trims_a_bulk_add():
    lane = _batch(1, 2)
    accepted, refused = fairqueue.apply_member_cap(lane, _batch(1, 3), 1, 4)
    assert len(accepted) == 2 and refused == 1
    accepted, refused = fairqueue.apply_member_cap(lane, _batch(2, 3), 2, 4)
    assert len(accepted) == 3 and refused == 0
    accepted, refused = fairqueue.apply_member_cap(lane, _batch(1, 3), 1, None)
    assert len(accepted) == 3 and refused == 0


def test_placed_messages():
    assert "maximum of 1 track" in fairqueue.Placed([], 1, 1).refusal()
    assert fairqueue.Placed([1], 0, 3).suffix() == ""
    assert "2 tracks were not added" in fairqueue.Placed([1], 2, 3).suffix()


def test_coerce_member_cap():
    c = guild_config.coerce_member_cap
    assert c(5) == 5 and c("7") == 7 and c(500) == 50
    assert c(0) is None and c(-1) is None and c(None) is None
    assert c(True) is None and c("abc") is None and c(float("nan")) is None
    assert c(float("inf")) is None


def test_keys_contract():
    assert guild_config.KEY_FAIR_QUEUE in guild_config.KEYS
    assert guild_config.KEY_DJ_PRIORITY in guild_config.KEYS
    assert guild_config.KEY_MEMBER_CAP in guild_config.KEYS
    assert guild_config.KEY_FAIR_SHARE in guild_config.KEYS
    assert guild_config.KEY_LARGE_COVER in guild_config.KEYS
    assert guild_config.KEY_REQUEST_PANELS not in guild_config.KEYS


# ---------------------------------------------------------------------------
# The cog seam: plan resolution and _put_requested
# ---------------------------------------------------------------------------


@pytest.fixture
def blob(monkeypatch):
    data = {"reads": []}

    async def fake_get(pool, gid, key, default=None):
        data["reads"].append(key)
        return data.get(key, default)

    monkeypatch.setattr(settings, "get_guild", fake_get)
    return data


@pytest.fixture
def plus(monkeypatch):
    state = {"on": True}
    monkeypatch.setattr(
        music_mod,
        "resolve_guild_limits",
        lambda bot, gid: types.SimpleNamespace(music_queue_controls=state["on"]),
    )
    return state


def _cog(manager=False):
    cog = object.__new__(music_mod.Music)
    cog.bot = types.SimpleNamespace(db_pool=object())

    async def is_manager(player, actor):
        return manager

    cog._is_music_manager = is_manager
    return cog


def _player(tracks=()):
    return types.SimpleNamespace(
        queue=_Queue(tracks), guild=types.SimpleNamespace(id=GID), channel=None
    )


def _actor(uid):
    return types.SimpleNamespace(id=uid)


async def test_off_costs_one_cached_read_and_no_manager_lookup(blob, plus):
    plus["on"] = False
    cog = _cog()
    player = _player()
    assert await cog._queue_plan(player, _actor(1)) is None
    assert blob["reads"] == [guild_config.KEY_FAIR_QUEUE]


async def test_off_is_byte_identical_fifo_with_the_legacy_put(blob, plus):
    plus["on"] = False
    cog = _cog()
    player = _player()
    one = _Track("A1")
    placed = await cog._put_requested(player, [one], _actor(1))
    # A lone track goes in as itself (a private copy of it, see below).
    assert player.queue.puts == placed.accepted
    assert isinstance(player.queue.puts[0], _Track)
    batch = [_Track("B1"), _Track("B2")]
    await cog._put_requested(player, batch, _actor(2))
    assert isinstance(player.queue.puts[-1], list)
    assert [t.title for t in player.queue.puts[-1]] == ["B1", "B2"]
    assert placed.accepted[0].extras.requester == 1
    assert _names(player.queue) == ["A1", "B1", "B2"]


async def test_a_shared_track_keeps_each_queue_its_own_requester(blob, plus):
    """sonolink hands the SAME Playable to every caller of the same search, in
    any guild. Tagging it in place rewrote the requester of a track another
    guild had already queued; each queue now holds its own tagged copy."""
    plus["on"] = False
    cog = _cog()
    shared = _Track("Daft Punk - One More Time")
    guild_a, guild_b = _player(), _player()

    await cog._put_requested(guild_a, [shared], _actor(1))
    await cog._put_requested(guild_b, [shared], _actor(2))

    assert guild_a.queue.tracks[0].extras.requester == 1
    assert guild_b.queue.tracks[0].extras.requester == 2
    assert guild_a.queue.tracks[0] is not guild_b.queue.tracks[0]
    assert shared.extras.requester is None  # the search result is never tagged


async def test_fair_mode_on_interleaves_through_the_seam(blob, plus):
    plus["on"] = False
    blob[guild_config.KEY_FAIR_QUEUE] = True
    cog = _cog()
    player = _player()
    await cog._put_requested(player, [_Track("A1"), _Track("A2"), _Track("A3")], _actor(1))
    await cog._put_requested(player, [_Track("B1")], _actor(2))
    assert _names(player.queue) == ["A1", "B1", "A2", "A3"]


async def test_member_cap_refuses_and_exempts_managers(blob, plus):
    blob[guild_config.KEY_MEMBER_CAP] = 2
    player = _player()
    cog = _cog(manager=False)
    placed = await cog._put_requested(player, [_Track("A1"), _Track("A2"), _Track("A3")], _actor(1))
    assert len(placed.accepted) == 2 and placed.capped == 1 and placed.cap == 2
    refused = await cog._put_requested(player, [_Track("A4")], _actor(1))
    assert refused.accepted == [] and refused.capped == 1
    assert "maximum of 2 tracks" in refused.refusal()
    assert _names(player.queue) == ["A1", "A2"]
    boss = _cog(manager=True)
    ok = await boss._put_requested(player, [_Track("M1"), _Track("M2"), _Track("M3")], _actor(9))
    assert len(ok.accepted) == 3 and ok.capped == 0


async def test_lapsed_plus_ignores_stored_priority_and_cap(blob, plus):
    plus["on"] = False
    blob[guild_config.KEY_MEMBER_CAP] = 1
    blob[guild_config.KEY_DJ_PRIORITY] = True
    cog = _cog(manager=True)
    player = _player()
    placed = await cog._put_requested(player, [_Track("A1"), _Track("A2")], _actor(1))
    assert len(placed.accepted) == 2 and placed.capped == 0
    assert guild_config.KEY_MEMBER_CAP not in blob["reads"]
    assert await cog._queue_plan(player, _actor(1)) is None


async def test_dj_priority_through_the_seam_and_autoplay_lane_untouched(blob, plus):
    blob[guild_config.KEY_FAIR_QUEUE] = True
    blob[guild_config.KEY_DJ_PRIORITY] = True
    player = _player()
    player.queue.autoplay_tracks = [_Track("AUTO")]
    await _cog(manager=False)._put_requested(player, [_Track("A1")], _actor(1))
    await _cog(manager=True)._put_requested(player, [_Track("M1")], _actor(9))
    assert _names(player.queue) == ["M1", "A1"]
    assert [t.title for t in player.queue.autoplay_tracks] == ["AUTO"]


async def test_room_is_refitted_after_the_plan_read(blob, plus, monkeypatch):
    plus["on"] = False
    monkeypatch.setattr(music_mod, "MAX_QUEUE_TRACKS", 2)
    cog = _cog()
    player = _player([_Track("X1", 5)])
    placed = await cog._put_requested(player, [_Track("A1"), _Track("A2")], _actor(1))
    assert len(placed.accepted) == 1 and placed.capped == 0


def test_restored_requesterless_queue_is_never_jumped():
    restored = [_Track("R1"), _Track("R2"), _Track("R3")]
    q = _Queue(restored)
    _add(q, 1, 2)
    _add(q, 2, 1)
    assert _names(q) == ["R1", "R2", "R3", "A1", "B1", "A2"]


def test_mixed_restored_queue_keeps_restored_order_and_interleaves_after():
    q = _Queue([_Track("A1", 1), _Track("R1"), _Track("A2", 1)])
    _add(q, 2, 1)
    # Lands after the requester-less track, then interleaves with what follows.
    assert _names(q) == ["A1", "R1", "B1", "A2"]


def test_requesterless_tracks_never_count_toward_a_cap():
    lane = [_Track("R1"), _Track("R2"), _Track("A1", 1)]
    assert fairqueue.count_queued_by(lane, 1) == 1
    assert fairqueue.count_queued_by(lane, None) == 0
    accepted, refused = fairqueue.apply_member_cap(lane, _batch(1, 3), 1, 2)
    assert len(accepted) == 1 and refused == 2


def test_radio_tracks_neither_count_nor_shape_rounds():
    radio = [_Track("S1", 1, radio=True), _Track("S2", 1, radio247=True)]
    assert fairqueue.count_queued_by(radio, 1) == 0
    q = _Queue(radio)
    _add(q, 1, 2)
    _add(q, 2, 1)
    assert _names(q) == ["S1", "S2", "A1", "B1", "A2"]


def test_place_clears_a_stale_dj_flag_on_requeued_tracks():
    stale = _Track("H1", 1, dj_priority=True)
    q = _Queue()
    fairqueue.place(q, [stale], 1, FAIR)
    assert stale.extras.dj_priority is False
    again = _Track("H2", 1, dj_priority=True)
    fairqueue.place(_Queue(), [again], 1, fairqueue.QueuePlan(fair=False))
    assert again.extras.dj_priority is False
    mgr = _Track("M1", 9)
    fairqueue.place(_Queue(), [mgr], 9, fairqueue.QueuePlan(dj_priority=True, manager=True))
    assert mgr.extras.dj_priority is True


async def test_room_refit_drops_are_reported_in_the_suffix(blob, plus, monkeypatch):
    plus["on"] = False
    monkeypatch.setattr(music_mod, "MAX_QUEUE_TRACKS", 2)
    cog = _cog()
    player = _player([_Track("X1", 5)])
    placed = await cog._put_requested(player, [_Track("A1"), _Track("A2"), _Track("A3")], _actor(1))
    assert len(placed.accepted) == 1 and placed.dropped == 2
    assert "2 tracks were not added - the queue is full at 2." in placed.suffix()


# ---------------------------------------------------------------------------
# The fair share: a limit per listener that follows the size of the room
# ---------------------------------------------------------------------------


def _room(people, *, bots=1, dj=None, tracks=()):
    player = _player(tracks)
    player.channel = types.SimpleNamespace(
        members=[types.SimpleNamespace(bot=False)] * people
        + [types.SimpleNamespace(bot=True)] * bots
    )
    player.dj = None if dj is None else types.SimpleNamespace(id=dj)
    return player


def _songs(n):
    return [_Track("S{0}".format(i)) for i in range(n)]


@pytest.mark.parametrize(
    "humans, share",
    [(0, None), (1, None), (2, 50), (3, 33), (4, 25), (10, 10), (20, 5), (500, 5)],
)
def test_the_share_shrinks_with_the_room(humans, share):
    assert fairqueue.fair_share(humans) == share


async def test_a_listener_is_held_to_the_share_and_others_keep_theirs(blob, plus):
    plus["on"] = False
    cog = _cog()
    player = _room(10, dj=99)
    placed = await cog._put_requested(player, _songs(14), _actor(1))
    assert len(placed.accepted) == 10 and placed.capped == 4
    assert "the limit is 10 per member" in placed.suffix()
    refused = await cog._put_requested(player, _songs(1), _actor(1))
    assert refused.accepted == [] and "maximum of 10 tracks" in refused.refusal()
    assert len((await cog._put_requested(player, _songs(3), _actor(2))).accepted) == 3
    # One of theirs plays: the place is free again.
    player.queue._items.pop(0)
    assert len((await cog._put_requested(player, _songs(2), _actor(1))).accepted) == 1


async def test_a_growing_room_takes_nothing_away(blob, plus):
    plus["on"] = False
    cog = _cog()
    player = _room(2, dj=99)
    await cog._put_requested(player, _songs(40), _actor(1))
    player.channel.members *= 10
    assert (await cog._put_requested(player, _songs(1), _actor(1))).capped == 1
    assert len(player.queue.tracks) == 40


@pytest.mark.parametrize("case", ["alone", "the dj", "a manager", "switched off"])
async def test_who_has_no_share(blob, plus, case):
    plus["on"] = False
    player = _room(1 if case == "alone" else 10, dj=1 if case == "the dj" else 99)
    if case == "switched off":
        blob[guild_config.KEY_FAIR_SHARE] = False
    cog = _cog(manager=case == "a manager")
    assert await cog._queue_plan(player, _actor(1)) is None
    placed = await cog._put_requested(player, _songs(60), _actor(1))
    assert len(placed.accepted) == 60 and placed.capped == 0


async def test_a_room_without_a_dj_still_shares(blob, plus):
    """An absent DJ opens the controls to the room, not the queue."""
    plus["on"] = False
    placed = await _cog()._put_requested(_room(10), _songs(12), _actor(1))
    assert len(placed.accepted) == 10


async def test_the_servers_own_cap_replaces_the_share_while_plus_is_live(blob, plus):
    blob[guild_config.KEY_MEMBER_CAP] = 20
    placed = await _cog()._put_requested(_room(10, dj=99), _songs(30), _actor(1))
    assert len(placed.accepted) == 20 and placed.cap == 20
    plus["on"] = False
    placed = await _cog()._put_requested(_room(10, dj=99), _songs(30), _actor(1))
    assert len(placed.accepted) == 10 and placed.cap == 10


async def test_the_share_keeps_plain_order_when_the_fair_queue_is_off(blob, plus):
    plus["on"] = False
    cog = _cog()
    player = _room(4, dj=99)
    await cog._put_requested(player, _batch(1, 3), _actor(1))
    await cog._put_requested(player, _batch(2, 1), _actor(2))
    assert _names(player.queue) == ["A1", "A2", "A3", "B1"]


async def test_a_stations_song_asked_for_again_counts(blob, plus):
    """Songs re-queued from the history kept their radio tag, which no cap counts."""
    plus["on"] = False
    cog = _cog()
    player = _room(20, dj=99)
    for n in range(7):
        song = _Track("R{0}".format(n), 99, radio=n % 2 == 0, radio247=n % 2 == 1)
        await cog._put_requested(player, [song], _actor(1))
    assert len(player.queue.tracks) == 5


@pytest.mark.parametrize(
    "enabled, live, said",
    [
        (True, False, "the more people are listening"),
        (True, True, "applies: 20 per member"),
        (False, True, "is now off"),
    ],
)
async def test_the_command_says_which_limit_applies(
    blob, plus, monkeypatch, enabled, live, said
):
    blob[guild_config.KEY_MEMBER_CAP] = 20
    plus["on"] = live
    sent, saved = [], []

    async def send(text, **kwargs):
        sent.append(text)

    async def save(pool, gid, key, value):
        saved.append((gid, key, value))

    monkeypatch.setattr(settings, "set_guild", save)
    ctx = types.SimpleNamespace(guild=types.SimpleNamespace(id=GID), send=send)
    await music_mod.Music.fairshare_cmd.callback(_cog(), ctx, enabled)
    assert saved == [(GID, guild_config.KEY_FAIR_SHARE, enabled)]
    assert said in sent[0]


# -- a song too heavy to keep (the title of a file has no limit of its own) --------
async def test_a_heavy_song_never_enters_the_queue(blob, plus):
    light, heavy = _Track("A1"), _Track("A2")
    light.encoded, heavy.encoded = "x" * MAX_ENCODED, "x" * (MAX_ENCODED + 1)
    player = _player()
    cog = _cog(manager=False)
    placed = await cog._put_requested(player, [heavy, light], _actor(1))
    assert placed.accepted and _names(player.queue) == ["A1"]
    assert placed.suffix() == " 1 track was skipped - it could not be loaded."
    refused = await cog._put_requested(player, [heavy], _actor(1))
    assert refused.accepted == [] and _names(player.queue) == ["A1"]
    assert refused.refusal() == "Could not find any tracks for that query."


def test_what_is_said_when_nothing_landed():
    assert "maximum of 1 track" in fairqueue.Placed([], capped=1, cap=1, unfit=1).refusal()
    assert "queue is full (500" in fairqueue.Placed([], dropped=1, queue_cap=500).refusal()


def test_a_heavy_song_is_not_found():
    def found(size):
        track = types.SimpleNamespace(encoded="x" * size)
        return types.SimpleNamespace(
            is_error=lambda: False, is_empty=lambda: False, result=[track]
        )

    assert _first_track(found(MAX_ENCODED)) is not None
    assert _first_track(found(MAX_ENCODED + 1)) is None


async def test_a_heavy_song_stored_before_the_limit_is_skipped():
    asked = []

    async def decode_tracks(*blobs):
        asked.append(blobs)
        return [f"song {blob}" for blob in blobs]

    client = types.SimpleNamespace(decode_tracks=decode_tracks)
    heavy = "x" * (MAX_ENCODED + 1)
    assert await decode_blobs(client, ["a", heavy, "b"]) == ["song a", None, "song b"]
    assert await decode_blobs(client, [heavy]) == [None]
    assert asked == [("a", "b")]
