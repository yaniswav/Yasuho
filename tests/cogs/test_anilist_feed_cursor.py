"""The activity poller's global cursor across several user chunks.

A tick fetches the followed users 50 at a time, ``REQUEST_SPACING`` apart, and
advances ONE global ``(last_activity_id, last_created_at)`` pair. These tests
replay the multi-chunk race where an earlier chunk is fetched just before one
of its users posts, and a later chunk then returns something newer: the marks
must never jump past the activity the earlier chunk was too early to see.

Offline: the tick and ``_fetch_activities`` run for real against a fake
AniList that only answers what exists at each request, with the same fakes as
tests/cogs/test_anilist_feed_mutes.py.
"""

from tests.cogs.test_anilist_feed_mutes import (
    _cog,
    _FakeChannel,
    _feed_row,
    _follow_row,
)

from cogs.anilist import feed as feed_mod

T = 1_700_000_000
CHUNK_A_USER = 1
CHUNK_C_USER = 120


class _FakeAniList:
    """``Page.activities`` over a timeline; request ``n`` sees what exists by then.

    Each activity is ``(id, user_id, created_at, first_request)``: it exists
    from request ``first_request`` on (0-based, counted across ticks). The
    createdAt filters are strict, like AniList's ``_greater``/``_lesser``.
    """

    def __init__(self, activities):
        self.activities = activities
        self.requests = []

    async def graphql(self, query, variables):
        n = len(self.requests)
        self.requests.append(dict(variables))
        greater = variables.get("createdAtGreater")
        lesser = variables.get("createdAtLesser")
        page = [
            {
                "__typename": "TextActivity",
                "id": aid,
                "type": "TEXT",
                "text": "hello",
                "createdAt": created,
                "user": {"id": user_id, "name": "reader"},
            }
            for aid, user_id, created, first_request in sorted(self.activities)
            if first_request <= n
            and user_id in variables["userIds"]
            and (greater is None or created > greater)
            and (lesser is None or created < lesser)
        ]
        return {"data": {"Page": {"activities": page}}}


def _harness(cog, monkeypatch, anilist, clock):
    """Real ``_tick`` + ``_fetch_activities``; state, dispatch and I/O stubbed."""

    state = {"marks": (1_000, T - 300)}
    delivered = []

    async def _noop(*args, **kwargs):
        return None

    async def _load_feeds():
        return [_feed_row(100)]

    async def _load_follows():
        # 120 followed users -> three chunks of 50 / 50 / 20.
        return [_follow_row(100, user_id=uid) for uid in range(1, 121)]

    async def _load_mutes():
        return []

    async def _load_state():
        return state["marks"]

    async def _save_state(last_id, last_created):
        state["marks"] = (last_id, last_created)

    async def _dispatch(feeds, follows_by_channel, activities, **kwargs):
        delivered.extend(a["id"] for a in activities)

    monkeypatch.setattr(feed_mod, "_monotonic", lambda: 0.0)
    monkeypatch.setattr(feed_mod.time, "time", lambda: clock["now"])
    monkeypatch.setattr(feed_mod.asyncio, "sleep", _noop)
    cog._embargo_until = 0
    cog._prune_coalesce_posts = _noop
    cog._load_feeds = _load_feeds
    cog._load_follows = _load_follows
    cog._load_mutes = _load_mutes
    cog._load_state = _load_state
    cog._save_state = _save_state
    cog._dispatch = _dispatch
    cog._poller_graphql = anilist.graphql
    return state, delivered


async def test_an_activity_posted_between_two_chunk_fetches_is_not_skipped(
    monkeypatch,
):
    """The report's 3-chunk scenario. Chunk A is fetched at T, its user posts X
    at T+1, a chunk-C user posts Y > X at T+3 and chunk C is fetched at T+4. A
    cursor taken from Y would leave X behind both the createdAt filter and the
    id mark forever; instead X and Y both arrive, once each.
    """

    anilist = _FakeAniList(
        [
            (1_001, CHUNK_A_USER, T - 60, 0),  # already there: delivered at once
            (1_002, CHUNK_A_USER, T + 1, 1),  # X: right after chunk A's request
            (1_003, CHUNK_C_USER, T + 3, 2),  # Y: right before chunk C's request
        ]
    )
    clock = {"now": T}
    cog = _cog({100: _FakeChannel(100)})
    state, delivered = _harness(cog, monkeypatch, anilist, clock)

    await cog._tick()
    assert len(anilist.requests) == 3  # one request per chunk
    assert delivered == [1_001]

    clock["now"] = T + feed_mod.POLL_SECONDS
    await cog._tick()

    assert delivered == [1_001, 1_002, 1_003]
    assert state["marks"] == (1_003, T + 3)


async def test_every_chunk_of_a_tick_shares_one_upper_bound(monkeypatch):
    """One ``createdAt_lesser``, taken before the first request and settled a
    few seconds in the past, bounds every chunk of the tick."""

    anilist = _FakeAniList([])
    clock = {"now": T}
    cog = _cog({100: _FakeChannel(100)})
    _harness(cog, monkeypatch, anilist, clock)

    await cog._tick()

    assert [r["createdAtLesser"] for r in anilist.requests] == [
        T - feed_mod.ACTIVITY_SETTLE_SECONDS
    ] * 3


async def test_an_activity_past_the_bound_is_held_even_if_anilist_returns_it(
    monkeypatch,
):
    """The bound is enforced client-side too: an activity at or past it moves
    neither mark and is delivered by the next tick, not this one."""

    anilist = _FakeAniList([(1_001, CHUNK_C_USER, T, 0)])
    clock = {"now": T}
    cog = _cog({100: _FakeChannel(100)})
    state, delivered = _harness(cog, monkeypatch, anilist, clock)

    async def _ignores_the_bound(query, variables):
        return await _FakeAniList.graphql(
            anilist, query, {**variables, "createdAtLesser": None}
        )

    cog._poller_graphql = _ignores_the_bound
    await cog._tick()
    assert delivered == []
    assert state["marks"] == (1_000, T - 300)

    clock["now"] = T + feed_mod.POLL_SECONDS
    await cog._tick()
    assert delivered == [1_001]
