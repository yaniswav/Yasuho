"""Unit tests for cogs.community.leveling.voice_xp.VoiceXP (leveling L7).

The pure decisions (is_voice_xp_eligible, voice_credit, build_voice_grant_payload)
are covered in tests/cogs/test_leveling_engine.py; these drive the COG against
fakes for the four things it owns:

* the listener's session bookkeeping (join creates, move repoints the channel
  while keeping the running marker, leave ends) and its zero-work non-matching
  path (bots, guilds without voice XP create no session);
* the sweep's eligibility gate, credit maths and marker advance, feeding ONE
  batched write (build_voice_grant_payload -> a single db_pool.fetch);
* the sweep's eviction of dead sessions (member left voice/guild without an
  event, or the guild toggled voice XP off);
* the level-up routing (only actual threshold crossings await the Leveling
  cog's credit_voice_levelup seam) and the on_ready one-shot seeding.
"""

import datetime
import types

import discord
import pytest

from conftest import FakePool

from cogs.community.leveling import engine as leveling
from cogs.community.leveling import leveling as level_cog
from cogs.community.leveling import voice_xp
from cogs.community.leveling.leveling import Leveling
from cogs.community.leveling.voice_xp import VoiceXP, _VoiceSession


# ---------------------------------------------------------------------------
# Fakes: just enough of discord's voice surface + the Leveling cross-cog seam.
# ---------------------------------------------------------------------------
class _Chan:
    def __init__(self, cid, members=(), category_id=None):
        self.id = cid
        self.members = list(members)
        self.category_id = category_id


class _VS:
    """A discord.VoiceState stand-in."""

    def __init__(self, channel=None, self_deaf=False, self_mute=False):
        self.channel = channel
        self.self_deaf = self_deaf
        self.self_mute = self_mute


class _Member:
    def __init__(self, uid, guild=None, bot=False, voice=None, roles=()):
        self.id = uid
        self.guild = guild
        self.bot = bot
        self.voice = voice
        self.roles = [types.SimpleNamespace(id=r) for r in roles]


class _Guild:
    def __init__(self, gid=1, members=None, afk_channel=None, voice_channels=()):
        self.id = gid
        self._members = {m.id: m for m in (members or [])}
        self.afk_channel = afk_channel
        self.voice_channels = list(voice_channels)
        self.stage_channels = []

    def get_member(self, uid):
        return self._members.get(uid)


class _FakeLeveling:
    """Stand-in for the Leveling cog's cross-cog surface the VoiceXP cog reads."""

    def __init__(
        self,
        configs=None,
        snapshots=None,
        multiplier_snapshots=None,
        vote_boosts=None,
    ):
        self._configs = configs or {}
        self._snapshots = snapshots or {}
        self._multiplier_snapshots = multiplier_snapshots or {}
        # V1: user_id -> boost expiry, the same map the real cog keeps. Empty by
        # default, so every pre-existing test still describes a bot where nobody
        # has voted and the sweep's rate is untouched.
        self._vote_boosts = dict(vote_boosts or {})
        self.levelup_calls = []
        self.prune_calls = []  # L6: (guild_id, now) per maybe_prune_expired_periods call

    def get_config(self, guild_id):
        return self._configs.get(guild_id)

    async def ensure_no_xp_snapshot(self, guild_id):
        return self._snapshots.get(guild_id, leveling.EMPTY_NO_XP_SNAPSHOT)

    async def ensure_multiplier_snapshot(self, guild_id):
        return self._multiplier_snapshots.get(
            guild_id, leveling.EMPTY_MULTIPLIER_SNAPSHOT
        )

    # V1: the REAL method, borrowed off the class rather than re-implemented.
    # It only ever touches self._vote_boosts and engine.apply_multiplier, so the
    # fake gets the genuine boost maths (and the genuine delete-on-read) and
    # cannot drift from the message path this sweep is supposed to match.
    apply_vote_boost = Leveling.apply_vote_boost

    async def credit_voice_levelup(self, **kwargs):
        self.levelup_calls.append(kwargs)

    async def maybe_prune_expired_periods(self, guild_id, now=None):
        self.prune_calls.append((guild_id, now))


class _FakeBot:
    def __init__(self, leveling_cog=None, pool=None, guilds=()):
        self._leveling = leveling_cog
        self.db_pool = pool
        self.guilds = list(guilds)
        self._by_id = {g.id: g for g in guilds}

    def get_cog(self, name):
        return self._leveling if name == "Leveling" else None

    def get_guild(self, gid):
        return self._by_id.get(gid)

    async def wait_until_ready(self):
        pass


def _cfg(*, voice_on=True, rate=5, enabled=True):
    return leveling.LevelConfig(
        enabled=enabled, voice_xp_enabled=voice_on, voice_xp_per_minute=rate
    )


# ---------------------------------------------------------------------------
# Listener: the non-matching path creates nothing (zero work).
# ---------------------------------------------------------------------------
async def test_listener_ignores_bots(fake_pool):
    lvl = _FakeLeveling(configs={1: _cfg()})
    cog = VoiceXP(_FakeBot(lvl, fake_pool))
    guild = _Guild(1)
    member = _Member(2, guild=guild, bot=True)
    await cog.on_voice_state_update(member, _VS(None), _VS(_Chan(10)))
    assert cog._sessions == {}


async def test_listener_ignores_guilds_without_voice_xp(fake_pool):
    # Guild present in the config map (leveling on) but voice XP OFF.
    lvl = _FakeLeveling(configs={1: _cfg(voice_on=False)})
    cog = VoiceXP(_FakeBot(lvl, fake_pool))
    guild = _Guild(1)
    member = _Member(2, guild=guild)
    await cog.on_voice_state_update(member, _VS(None), _VS(_Chan(10)))
    assert cog._sessions == {}


async def test_listener_ignores_guilds_with_leveling_off(fake_pool):
    # No config at all == leveling off == absent from the map.
    lvl = _FakeLeveling(configs={})
    cog = VoiceXP(_FakeBot(lvl, fake_pool))
    member = _Member(2, guild=_Guild(1))
    await cog.on_voice_state_update(member, _VS(None), _VS(_Chan(10)))
    assert cog._sessions == {}


async def test_listener_join_creates_a_session(fake_pool):
    lvl = _FakeLeveling(configs={1: _cfg()})
    cog = VoiceXP(_FakeBot(lvl, fake_pool))
    member = _Member(2, guild=_Guild(1))
    await cog.on_voice_state_update(member, _VS(None), _VS(_Chan(10)))
    assert (1, 2) in cog._sessions
    assert cog._sessions[(1, 2)].channel_id == 10


# ---------------------------------------------------------------------------
# _apply_transition: deterministic bookkeeping with an injected clock.
# ---------------------------------------------------------------------------
def test_apply_transition_join_then_move_keeps_the_marker(fake_pool):
    cog = VoiceXP(_FakeBot(_FakeLeveling(), fake_pool))
    member = _Member(2, guild=_Guild(1))

    cog._apply_transition(member, _VS(None), _VS(_Chan(10)), now=100.0)
    assert cog._sessions[(1, 2)] == _VoiceSession(channel_id=10, last_credit=100.0)

    # A MOVE repoints the channel but keeps the running marker (they keep
    # accruing across rooms) - last_credit is NOT reset to the new `now`.
    cog._apply_transition(member, _VS(_Chan(10)), _VS(_Chan(20)), now=200.0)
    assert cog._sessions[(1, 2)] == _VoiceSession(channel_id=20, last_credit=100.0)


def test_apply_transition_leave_ends_the_session(fake_pool):
    cog = VoiceXP(_FakeBot(_FakeLeveling(), fake_pool))
    member = _Member(2, guild=_Guild(1))
    cog._apply_transition(member, _VS(None), _VS(_Chan(10)), now=100.0)
    cog._apply_transition(member, _VS(_Chan(10)), _VS(None), now=150.0)
    assert (1, 2) not in cog._sessions


def test_apply_transition_same_channel_is_a_no_op(fake_pool):
    cog = VoiceXP(_FakeBot(_FakeLeveling(), fake_pool))
    member = _Member(2, guild=_Guild(1))
    cog._apply_transition(member, _VS(None), _VS(_Chan(10)), now=100.0)
    # A mute/deaf toggle: same channel id before and after - nothing changes.
    cog._apply_transition(
        member, _VS(_Chan(10)), _VS(_Chan(10), self_mute=True), now=250.0
    )
    assert cog._sessions[(1, 2)] == _VoiceSession(channel_id=10, last_credit=100.0)


def test_start_session_evicts_oldest_at_the_cap(fake_pool, monkeypatch):
    """The hard backstop: once the map is at SESSION_CAP, a new session evicts
    the oldest-inserted entry so the map can never grow without bound."""
    monkeypatch.setattr(voice_xp, "SESSION_CAP", 3)
    cog = VoiceXP(_FakeBot(_FakeLeveling(), fake_pool))
    for uid in (1, 2, 3):
        cog._start_session(1, uid, 10, now=float(uid))
    assert len(cog._sessions) == 3
    cog._start_session(1, 4, 10, now=4.0)  # over cap -> evict oldest (uid 1)
    assert len(cog._sessions) == 3
    assert (1, 1) not in cog._sessions
    assert (1, 4) in cog._sessions


# ---------------------------------------------------------------------------
# The sweep: eligibility, credit maths, the single batched write.
# ---------------------------------------------------------------------------
def _wire_sweep(fake_pool, *, rate=5, humans=2, channel_id=10, category_id=None,
                self_deaf=False, self_mute=False, afk=False, snapshot=None,
                multiplier_snapshot=None, returned_xp=11000, roles=(),
                vote_boosts=None):
    """Build a one-guild, one-eligible-member scenario. Returns (cog, lvl, member,
    session). The member shares channel `channel_id` with `humans` non-bot
    people. `returned_xp` is the batch RETURNING total for that member."""
    others = [_Member(900 + i, bot=False) for i in range(max(humans - 1, 0))]
    bot_padding = [_Member(800, bot=True)]  # a bot never counts toward humans
    channel = _Chan(channel_id, category_id=category_id)
    afk_channel = _Chan(999) if afk else _Chan(555)
    guild = _Guild(1, afk_channel=afk_channel)
    member = _Member(
        2,
        guild=guild,
        voice=_VS(channel, self_deaf=self_deaf, self_mute=self_mute),
        roles=roles,
    )
    channel.members = [member, *others, *bot_padding]
    guild._members = {m.id: m for m in [member, *others]}
    snapshots = {1: snapshot} if snapshot is not None else None
    multiplier_snapshots = (
        {1: multiplier_snapshot} if multiplier_snapshot is not None else None
    )
    lvl = _FakeLeveling(
        configs={1: _cfg(rate=rate)},
        snapshots=snapshots,
        multiplier_snapshots=multiplier_snapshots,
        vote_boosts=vote_boosts,
    )
    bot = _FakeBot(lvl, fake_pool, guilds=[guild])
    fake_pool.fetch_return = [
        {"guild_id": 1, "user_id": 2, "xp": returned_xp}
    ]
    cog = VoiceXP(bot)
    return cog, lvl, member, guild


def _fetch_calls(fake_pool):
    return [c for c in fake_pool.calls if c[0] == "fetch"]


async def test_sweep_credits_a_full_eligible_window_one_batch_write(fake_pool):
    cog, lvl, member, _guild = _wire_sweep(fake_pool, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)  # 300s elapsed == a full window

    writes = _fetch_calls(fake_pool)
    assert len(writes) == 1  # exactly ONE round-trip for the whole sweep
    _method, query, args = writes[0]
    assert "INSERT INTO levels" in query and "unnest" in query
    assert args[:3] == ([1], [2], [25])  # 5 minutes x 5 XP
    # L6: the SAME round trip also carries both period keys (scalar, shared
    # by every row in the batch).
    assert "xp_period" in query
    assert args[3].startswith("W")
    assert args[4].startswith("M")
    assert cog._sessions[(1, 2)].last_credit == 1000.0  # marker advanced
    assert lvl.levelup_calls == []  # mid-band total -> no level-up routing
    # The prune-decision hook fired exactly once, for the one credited guild.
    assert len(lvl.prune_calls) == 1
    assert lvl.prune_calls[0][0] == 1


async def test_sweep_partial_minute_carries_the_remainder(fake_pool):
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=850.0)

    await cog._run_sweep(now=1000.0)  # 150s -> 2 whole minutes, 30s carries

    _method, _query, args = _fetch_calls(fake_pool)[0]
    assert args[:3] == ([1], [2], [10])  # 2 minutes x 5 XP
    assert cog._sessions[(1, 2)].last_credit == 970.0  # advanced 120s, not 150s


async def test_sweep_alone_member_credits_nothing_but_advances_marker(fake_pool):
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, humans=1)  # alone in the channel
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    assert _fetch_calls(fake_pool) == []  # nothing credited -> no write at all
    assert cog._sessions[(1, 2)].last_credit == 1000.0  # marker still advanced


async def test_sweep_self_muted_member_is_ineligible(fake_pool):
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, self_mute=True)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert _fetch_calls(fake_pool) == []


async def test_sweep_self_deaf_member_is_ineligible(fake_pool):
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, self_deaf=True)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert _fetch_calls(fake_pool) == []


async def test_sweep_afk_channel_is_ineligible(fake_pool):
    # Put the member's channel id == the guild's AFK channel id.
    cog, _lvl, member, guild = _wire_sweep(fake_pool)
    guild.afk_channel = member.voice.channel  # sitting in the AFK channel
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert _fetch_calls(fake_pool) == []


async def test_sweep_no_xp_channel_is_ineligible(fake_pool):
    snap = leveling.NoXpSnapshot(channels=frozenset({10}))  # the member's channel
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, snapshot=snap)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert _fetch_calls(fake_pool) == []


async def test_sweep_no_xp_role_is_ineligible(fake_pool):
    snap = leveling.NoXpSnapshot(roles=frozenset({77}))
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, snapshot=snap, roles=[77, 88])
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert _fetch_calls(fake_pool) == []


async def test_sweep_no_xp_category_is_ineligible(fake_pool):
    snap = leveling.NoXpSnapshot(channels=frozenset({50}))  # a category id
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, snapshot=snap, category_id=50)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert _fetch_calls(fake_pool) == []


# ---------------------------------------------------------------------------
# The sweep: XP multipliers (L4) applied to the per-minute rate.
# ---------------------------------------------------------------------------
def test_wire_sweep_default_multiplier_is_trivial(fake_pool):
    """Sanity check on the fixture itself: the default scenario has no
    multiplier configured, so EMPTY_MULTIPLIER_SNAPSHOT applies."""
    _cog, lvl, _m, _g = _wire_sweep(fake_pool)
    assert lvl._multiplier_snapshots == {}


async def test_sweep_global_boost_scales_the_credited_rate(fake_pool):
    snap = leveling.MultiplierSnapshot(global_factor=2.0)
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, rate=5, multiplier_snapshot=snap)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)  # 300s == a full 5-minute window

    _method, _query, args = _fetch_calls(fake_pool)[-1]
    assert args[:3] == ([1], [2], [50])  # 5 minutes x (5 rate x 2.0) == 50


async def test_sweep_channel_boost_applies_to_the_members_channel(fake_pool):
    snap = leveling.MultiplierSnapshot(channels={10: 0.5})
    cog, _lvl, _m, _g = _wire_sweep(
        fake_pool, rate=10, channel_id=10, multiplier_snapshot=snap
    )
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    _method, _query, args = _fetch_calls(fake_pool)[-1]
    assert args[:3] == ([1], [2], [25])  # 5 minutes x (10 rate x 0.5) == 25


async def test_sweep_role_boost_uses_the_highest_matching_role(fake_pool):
    snap = leveling.MultiplierSnapshot(roles={77: 2.0, 88: 3.0})
    cog, _lvl, _m, _g = _wire_sweep(
        fake_pool, rate=5, roles=[77, 88], multiplier_snapshot=snap
    )
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    _method, _query, args = _fetch_calls(fake_pool)[-1]
    assert args[:3] == ([1], [2], [75])  # 5 minutes x (5 rate x 3.0 highest) == 75


async def test_sweep_zero_factor_credits_nothing_but_still_advances_the_marker(
    fake_pool,
):
    snap = leveling.MultiplierSnapshot(global_factor=0.0)
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, rate=5, multiplier_snapshot=snap)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    assert _fetch_calls(fake_pool) == []  # nothing credited -> no write
    assert cog._sessions[(1, 2)].last_credit == 1000.0  # marker still advanced


async def test_sweep_trivial_multiplier_snapshot_leaves_the_rate_unchanged(
    fake_pool,
):
    """The default (no boosts configured) scenario credits exactly the
    configured rate - proving the multiplier hook is a true no-op when
    nothing is configured."""
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, rate=5)  # no multiplier_snapshot
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    _method, _query, args = _fetch_calls(fake_pool)[-1]
    assert args[:3] == ([1], [2], [25])  # unaffected: 5 minutes x 5 rate


# ---------------------------------------------------------------------------
# The sweep: the top.gg vote boost (V1), applied to the same per-minute rate.
# ---------------------------------------------------------------------------
def _live(hours=12):
    return discord.utils.utcnow() + datetime.timedelta(hours=hours)


async def test_sweep_scales_a_voters_rate(fake_pool):
    """A voter's boost is worth the same in voice as in chat: applied ONCE to
    the per-minute rate, exactly like the guild multiplier beside it."""
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, rate=10, vote_boosts={2: _live()})
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    _method, _query, args = _fetch_calls(fake_pool)[-1]
    assert args[:3] == ([1], [2], [75])  # 5 minutes x (10 rate x 1.5 vote)


async def test_sweep_stacks_the_vote_boost_on_top_of_the_guild_multiplier(
    fake_pool,
):
    snap = leveling.MultiplierSnapshot(global_factor=2.0)
    cog, _lvl, _m, _g = _wire_sweep(
        fake_pool, rate=10, multiplier_snapshot=snap, vote_boosts={2: _live()}
    )
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    _method, _query, args = _fetch_calls(fake_pool)[-1]
    assert args[:3] == ([1], [2], [150])  # 5 x ((10 x 2.0 guild) x 1.5 vote)


async def test_sweep_leaves_a_non_voters_rate_alone(fake_pool):
    """Someone else's boost changes nothing for this member."""
    cog, _lvl, _m, _g = _wire_sweep(
        fake_pool, rate=10, vote_boosts={4242: _live()}
    )
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    _method, _query, args = _fetch_calls(fake_pool)[-1]
    assert args[:3] == ([1], [2], [50])  # 5 minutes x 10 rate, untouched


async def test_sweep_drops_an_expired_boost_and_credits_the_plain_rate(fake_pool):
    """Delete-on-read works from the voice path too, so a session that never
    speaks still stops holding a lapsed entry."""
    lapsed = {2: discord.utils.utcnow() - datetime.timedelta(minutes=1)}
    cog, lvl, _m, _g = _wire_sweep(fake_pool, rate=10, vote_boosts=lapsed)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    _method, _query, args = _fetch_calls(fake_pool)[-1]
    assert args[:3] == ([1], [2], [50])
    assert lvl._vote_boosts == {}


async def test_sweep_keeps_a_muted_zone_muted_for_a_voter(fake_pool):
    """Same ordering rule as the message path: the guild's 0.0 wins."""
    snap = leveling.MultiplierSnapshot(global_factor=0.0)
    cog, _lvl, _m, _g = _wire_sweep(
        fake_pool, rate=10, multiplier_snapshot=snap, vote_boosts={2: _live()}
    )
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    assert _fetch_calls(fake_pool) == []  # nothing credited, nothing written


# ---------------------------------------------------------------------------
# The sweep: level-up routing (only real threshold crossings await the seam).
# ---------------------------------------------------------------------------
async def test_sweep_routes_a_voice_levelup_through_the_leveling_seam(fake_pool):
    # gain = 5 rate x 5 min = 25; returned total 10000 -> old 9975 (lvl 9) crosses
    # into level 10.
    cog, lvl, member, _g = _wire_sweep(fake_pool, rate=5, returned_xp=10000)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    assert len(lvl.levelup_calls) == 1
    call = lvl.levelup_calls[0]
    assert call["old_xp"] == 9975 and call["new_xp"] == 10000
    assert call["member"] is member
    assert call["channel"] is member.voice.channel  # voice channel's own text chat


async def test_sweep_mid_band_gain_never_awaits_the_seam(fake_pool):
    """A gain that does not cross a threshold costs zero level-up awaits (the
    per-user await is reserved for the level-up handful)."""
    cog, lvl, _m, _g = _wire_sweep(fake_pool, rate=5, returned_xp=11000)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert lvl.levelup_calls == []


# ---------------------------------------------------------------------------
# The sweep: eviction of dead / disabled sessions.
# ---------------------------------------------------------------------------
async def test_sweep_evicts_a_missed_leave(fake_pool):
    """The member's voice is None (they left, but the event was missed): the
    session is evicted and nothing is credited."""
    cog, _lvl, member, _g = _wire_sweep(fake_pool)
    member.voice = None
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert (1, 2) not in cog._sessions
    assert _fetch_calls(fake_pool) == []


async def test_sweep_evicts_when_member_left_the_guild(fake_pool):
    cog, _lvl, _member, guild = _wire_sweep(fake_pool)
    guild._members = {}  # get_member returns None
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert (1, 2) not in cog._sessions
    assert _fetch_calls(fake_pool) == []


async def test_sweep_evicts_when_voice_xp_toggled_off(fake_pool):
    cog, lvl, _m, _g = _wire_sweep(fake_pool)
    lvl._configs[1] = _cfg(voice_on=False)  # admin turned voice XP off
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert (1, 2) not in cog._sessions
    assert _fetch_calls(fake_pool) == []


async def test_sweep_no_sessions_is_a_no_op(fake_pool):
    lvl = _FakeLeveling(configs={1: _cfg()})
    cog = VoiceXP(_FakeBot(lvl, fake_pool))
    await cog._run_sweep(now=1000.0)
    assert _fetch_calls(fake_pool) == []


async def test_sweep_batches_every_credited_member_into_one_write(fake_pool):
    """Two eligible members in the same channel -> a SINGLE db_pool.fetch whose
    three arrays carry both."""
    a = _Member(2, bot=False)
    b = _Member(3, bot=False)
    channel = _Chan(10)
    guild = _Guild(1, afk_channel=_Chan(555))
    a.guild = b.guild = guild
    a.voice = _VS(channel)
    b.voice = _VS(channel)
    channel.members = [a, b]
    guild._members = {2: a, 3: b}
    lvl = _FakeLeveling(configs={1: _cfg(rate=5)})
    bot = _FakeBot(lvl, fake_pool, guilds=[guild])
    fake_pool.fetch_return = [
        {"guild_id": 1, "user_id": 2, "xp": 11000},
        {"guild_id": 1, "user_id": 3, "xp": 11000},
    ]
    cog = VoiceXP(bot)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    cog._sessions[(1, 3)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    writes = _fetch_calls(fake_pool)
    assert len(writes) == 1
    _method, _query, args = writes[0]
    assert args[0] == [1, 1]
    assert sorted(args[1]) == [2, 3]
    assert args[2] == [25, 25]
    # L6: two credited SESSIONS but ONE guild -> the prune-decision hook fires
    # once, not once per session (see the `{c[0] for c in credits}` dedup).
    assert lvl.prune_calls == [(1, lvl.prune_calls[0][1])]


# ---------------------------------------------------------------------------
# The sweep: L6 period rollups (xp_period) ride the SAME batched write.
# ---------------------------------------------------------------------------
async def test_sweep_credits_two_guilds_prunes_each_guild_once(fake_pool):
    """Credited members in TWO different guilds -> the prune hook fires once
    PER DISTINCT guild, still inside the SAME single batched write."""
    a = _Member(2, bot=False)
    b = _Member(3, bot=False)
    chan_a = _Chan(10)
    chan_b = _Chan(20)
    guild_a = _Guild(1, afk_channel=_Chan(555))
    guild_b = _Guild(2, afk_channel=_Chan(556))
    a.guild, b.guild = guild_a, guild_b
    a.voice, b.voice = _VS(chan_a), _VS(chan_b)
    chan_a.members = [a, _Member(900, bot=False)]  # a 2nd human so `a` is eligible
    chan_b.members = [b, _Member(901, bot=False)]
    guild_a._members = {2: a, 900: _Member(900)}
    guild_b._members = {3: b, 901: _Member(901)}
    lvl = _FakeLeveling(configs={1: _cfg(rate=5), 2: _cfg(rate=5)})
    bot = _FakeBot(lvl, fake_pool, guilds=[guild_a, guild_b])
    fake_pool.fetch_return = [
        {"guild_id": 1, "user_id": 2, "xp": 11000},
        {"guild_id": 2, "user_id": 3, "xp": 11000},
    ]
    cog = VoiceXP(bot)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    cog._sessions[(2, 3)] = _VoiceSession(channel_id=20, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    assert len(_fetch_calls(fake_pool)) == 1  # still ONE round trip
    assert sorted(gid for gid, _now in lvl.prune_calls) == [1, 2]


# ---------------------------------------------------------------------------
# The sweep: a failed grant must not consume anybody's minutes
# ---------------------------------------------------------------------------
#
# The marker is what says "these minutes are paid for". It used to be advanced
# inside the evaluation loop, BEFORE the one batched write and outside every
# guard, so a single blip on that write silently burned the tick's XP for every
# member in voice - nothing raised at the caller, nothing retried, and the
# minutes were marked consumed. Write first, advance after.


class _FailingFetchPool(FakePool):
    """A pool whose batched grant raises; every other call behaves normally."""

    def __init__(self, error=None):
        super().__init__()
        self.error = error or RuntimeError("connection reset by peer")

    async def fetch(self, query, *args):
        self.calls.append(("fetch", query, args))
        raise self.error


async def test_a_failed_grant_leaves_every_credited_marker_untouched():
    """THE regression. The write fails; the minutes stay owed."""
    pool = _FailingFetchPool()
    cog, _lvl, _member, _guild = _wire_sweep(pool, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)  # 300s == a full window, one blip

    assert len(_fetch_calls(pool)) == 1  # it really did try to write
    assert cog._sessions[(1, 2)].last_credit == 700.0  # ... and nothing moved
    assert cog._stats["credited"] == 0  # nor was it counted as credited
    assert cog._stats["writes"] == 0


async def test_the_next_tick_pays_the_window_the_failed_one_could_not(fake_pool):
    """The other half of the same guarantee: unadvanced means RETRIED - and PAID.

    Holding the marker back is not enough on its own, and this is the assertion
    that says so. engine.voice_credit caps a returning window at
    ``interval_seconds // 60`` minutes; feed it the bare sweep interval and the
    cap is exactly one tick, so the retry tick would see two windows, pay ONE and
    consume BOTH - the same XP burnt, one tick later, with the marker dance
    proving nothing. The failed tick therefore records what it could not pay
    (_VoiceSession.owed_seconds) and the retry's cap is widened by exactly that.
    """
    failing = _FailingFetchPool()
    cog, lvl, member, guild = _wire_sweep(failing, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)

    assert cog._sessions[(1, 2)].owed_seconds == 300  # one window, unpaid

    # Same cog, healthy pool, one interval later.
    fake_pool.fetch_return = [{"guild_id": 1, "user_id": 2, "xp": 11000}]
    cog.bot.db_pool = fake_pool
    await cog._run_sweep(now=1300.0)

    _method, _query, args = _fetch_calls(fake_pool)[0]
    # BOTH windows: 10 minutes x 5 XP. Under a one-interval cap this would be 25,
    # which is the failed tick's XP quietly burnt.
    assert args[:3] == ([1], [2], [50])
    assert cog._sessions[(1, 2)].last_credit == 1300.0  # both windows consumed
    assert cog._sessions[(1, 2)].owed_seconds == 0  # ... and nothing still owed


async def test_a_healthy_tick_is_capped_at_one_window_as_before(fake_pool):
    """The counter-test: the widened cap is owed-only, never a free backlog.

    A session that returns after a long gap with nothing owed (a missed sweep, a
    stalled loop) is still paid one interval and no more - the anti-idle rule the
    carry must not become a hole in.
    """
    cog, _lvl, _m, _g = _wire_sweep(fake_pool, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=100.0)

    await cog._run_sweep(now=1000.0)  # 900s == three windows of elapsed time

    _method, _query, args = _fetch_calls(fake_pool)[0]
    assert args[:3] == ([1], [2], [25])  # one window, exactly as before
    assert cog._sessions[(1, 2)].last_credit == 1000.0  # the rest is consumed
    assert cog._sessions[(1, 2)].owed_seconds == 0


async def test_repeated_failures_accrue_and_are_paid_together(fake_pool):
    """Three blips in a row cost a delay, not three windows of XP."""
    failing = _FailingFetchPool()
    cog, _lvl, _m, _g = _wire_sweep(failing, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)
    await cog._run_sweep(now=1300.0)
    await cog._run_sweep(now=1600.0)

    assert cog._sessions[(1, 2)].owed_seconds == 900  # three unpaid windows
    assert cog._sessions[(1, 2)].last_credit == 700.0

    fake_pool.fetch_return = [{"guild_id": 1, "user_id": 2, "xp": 11000}]
    cog.bot.db_pool = fake_pool
    await cog._run_sweep(now=1900.0)

    _method, _query, args = _fetch_calls(fake_pool)[0]
    assert args[:3] == ([1], [2], [100])  # 20 minutes x 5 XP: all four windows
    assert cog._sessions[(1, 2)].owed_seconds == 0


async def test_a_long_outage_stops_accruing_at_the_bound(fake_pool):
    """MAX_OWED_SECONDS: a blip is repaid, an incident is not repaid in full.

    Carrying forever would land half a day of unreachable database as ONE
    colossal grant (and one burst of level-up announcements) the moment it came
    back. Past the bound the tail is dropped on purpose.
    """
    failing = _FailingFetchPool()
    cog, _lvl, _m, _g = _wire_sweep(failing, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    now = 700.0
    for _tick in range(20):  # 20 failed ticks, far past the 6-interval bound
        now += 300.0
        await cog._run_sweep(now=now)

    assert cog._sessions[(1, 2)].owed_seconds == voice_xp.MAX_OWED_SECONDS
    assert voice_xp.MAX_OWED_SECONDS == voice_xp.VOICE_SWEEP_INTERVAL * 6

    fake_pool.fetch_return = [{"guild_id": 1, "user_id": 2, "xp": 11000}]
    cog.bot.db_pool = fake_pool
    now += 300.0
    await cog._run_sweep(now=now)

    _method, _query, args = _fetch_calls(fake_pool)[0]
    # The bound plus this tick's own window: 35 minutes x 5 XP, not the 105
    # minutes the session actually sat through.
    assert args[:3] == ([1], [2], [175])
    assert cog._sessions[(1, 2)].owed_seconds == 0


async def test_an_ineligible_retry_tick_drops_what_was_owed(fake_pool):
    """A carry must not outlive the window it belonged to.

    The failed tick's minutes are owed; the tick that finds the member idle
    consumes them unpaid, like any other ineligible window. Keeping the carry
    would let it be spent the moment they became eligible again - banking
    ineligible time by the back door.
    """
    failing = _FailingFetchPool()
    cog, _lvl, member, _g = _wire_sweep(failing, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    await cog._run_sweep(now=1000.0)
    assert cog._sessions[(1, 2)].owed_seconds == 300

    member.voice.self_mute = True  # idle now: nothing to grant, nothing to fail
    cog.bot.db_pool = fake_pool
    await cog._run_sweep(now=1300.0)

    assert _fetch_calls(fake_pool) == []  # no batch at all
    assert cog._sessions[(1, 2)].last_credit == 1300.0  # consumed unpaid
    assert cog._sessions[(1, 2)].owed_seconds == 0


async def test_a_failed_grant_still_consumes_the_time_nobody_earned(fake_pool):
    """An INELIGIBLE session is advanced on the spot, and must stay that way.

    Its minutes are not in the batch - there is no write for them to wait on -
    and holding them back would bank ineligible time and pay it out the moment
    the member became eligible again, which is the one thing the anti-idle
    rules exist to prevent. A neighbour's failed write must not resurrect it.
    """
    pool = _FailingFetchPool()
    # Two members in the same guild: one alone in a channel (ineligible), one
    # eligible, so the batch exists and fails.
    idle_channel = _Chan(20)
    cog, lvl, member, guild = _wire_sweep(pool, rate=5)
    idle = _Member(3, guild=guild, voice=_VS(idle_channel))
    idle_channel.members = [idle]
    guild._members[3] = idle
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)
    cog._sessions[(1, 3)] = _VoiceSession(channel_id=20, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    assert cog._sessions[(1, 2)].last_credit == 700.0  # owed, so held back
    assert cog._sessions[(1, 3)].last_credit == 1000.0  # earned nothing, consumed


async def test_a_failed_grant_routes_no_level_up(fake_pool):
    """Nothing downstream of the write may run on a write that did not land."""
    pool = _FailingFetchPool()
    cog, lvl, _member, _guild = _wire_sweep(pool, rate=5)
    cog._sessions[(1, 2)] = _VoiceSession(channel_id=10, last_credit=700.0)

    await cog._run_sweep(now=1000.0)

    assert lvl.levelup_calls == []
    assert lvl.prune_calls == []


# ---------------------------------------------------------------------------
# on_ready seeding (the DECIDED soften-the-restart-gap behaviour).
# ---------------------------------------------------------------------------
def _seed_scene(fake_pool):
    human = _Member(2, bot=False)
    a_bot = _Member(3, bot=True)  # bots never earn voice XP
    channel = _Chan(10, members=[human, a_bot])
    on_guild = _Guild(1, voice_channels=[channel])
    # A second guild WITHOUT voice XP - none of its members are seeded.
    off_channel = _Chan(20, members=[_Member(4, bot=False)])
    off_guild = _Guild(2, voice_channels=[off_channel])
    lvl = _FakeLeveling(configs={1: _cfg(), 2: _cfg(voice_on=False)})
    bot = _FakeBot(lvl, fake_pool, guilds=[on_guild, off_guild])
    return VoiceXP(bot)


def test_seed_sessions_opens_only_eligible_humans(fake_pool):
    cog = _seed_scene(fake_pool)
    cog._seed_sessions()
    assert set(cog._sessions) == {(1, 2)}  # the human in the voice-XP guild only
    assert cog._sessions[(1, 2)].channel_id == 10


async def test_on_ready_seeds_exactly_once(fake_pool):
    cog = _seed_scene(fake_pool)
    await cog.on_ready()
    first = dict(cog._sessions)
    # A reconnect fires on_ready again; the once-flag keeps it from re-seeding
    # (and from clobbering markers of sessions that have since advanced).
    cog._sessions[(1, 2)].last_credit = 12345.0
    await cog.on_ready()
    assert cog._sessions[(1, 2)].last_credit == 12345.0
    assert set(cog._sessions) == set(first)


@pytest.mark.parametrize("voice_on", [True, False])
def test_turning_voice_xp_on_counts_who_is_already_there(fake_pool, voice_on):
    """Command and dashboard both end in this cache write."""
    guild = _Guild(1, voice_channels=[_Chan(10, members=[_Member(2)])])
    guild.stage_channels = [_Chan(11, members=[_Member(3), _Member(4, bot=True)])]
    voice = VoiceXP(_FakeBot(None, fake_pool, guilds=[guild]))
    voice._sessions[(1, 2)] = running = voice_xp._VoiceSession(
        channel_id=10, last_credit=5.0
    )
    cog = Leveling(voice.bot)
    voice.bot.get_cog = lambda name: voice if name == "VoiceXP" else None
    row = dict.fromkeys(level_cog._CONFIG_COLUMNS.replace(" ", "").split(","))

    cog._cache_config_row(1, row | {"enabled": True, "voice_xp_enabled": voice_on})

    assert set(voice._sessions) == ({(1, 2), (1, 3)} if voice_on else {(1, 2)})
    assert voice._sessions[(1, 2)] is running and running.last_credit == 5.0
