"""Unit tests for ``Leveling.level_for_xp`` (cogs/community/leveling/leveling.py).

``level_for_xp`` is the single source of truth for turning an XP total into a
level, and the ``rank`` command derives its progress bar from the inverse
``level**2 * 100`` threshold math. These tests pin down three properties:

* the origin case ``xp=0`` maps to level ``0``;
* the function is monotonic non-decreasing across a wide XP range (more XP can
  never lower your level);
* it agrees exactly with the ``cur_threshold``/``next_threshold`` arithmetic the
  ``rank`` command uses, so the card's "into level" / "span" figures stay sane.

The method is a ``@staticmethod`` with no dependencies, so it is called directly
on the class - no cog instance, bot, pool, or event loop required.
"""

import asyncio
import datetime
import json
import types

import discord
import pytest

from cogs.community.leveling import engine as leveling
from cogs.community.leveling.leveling import LeaderboardView, Leveling
from tools import cooldowns as cooldowns_module
from tools import settings
from tools.cooldowns import Cooldowns


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    """tools.settings caches user/guild blobs in a process-global singleton
    (see tests/tools/test_settings.py); the new level-up-reward tests below are
    the first in this module to exercise settings.get_user, so an entry left by
    an earlier test (or an earlier run in this same file) must never leak in."""
    settings._cache.clear()
    yield
    settings._cache.clear()


def test_zero_xp_is_level_zero():
    assert Leveling.level_for_xp(0) == 0


def test_monotonic_non_decreasing():
    """More XP must never yield a lower level across a broad range."""
    prev = Leveling.level_for_xp(0)
    for xp in range(0, 100_001):
        level = Leveling.level_for_xp(xp)
        assert level >= prev, f"level dropped at xp={xp}: {level} < {prev}"
        prev = level


def test_matches_rank_threshold_math():
    """Agrees with the ``level**2 * 100`` thresholds used by the rank command.

    For every level, entering XP (``cur_threshold``) and the last XP before the
    next level must both resolve to that level, while ``next_threshold`` rolls
    over to level+1 - exactly what the rank card relies on.
    """
    for level in range(0, 100):
        cur_threshold = level**2 * 100
        next_threshold = (level + 1) ** 2 * 100

        # The threshold math is the inverse of level_for_xp: the entry XP for a
        # level maps back to that same level.
        assert Leveling.level_for_xp(cur_threshold) == level

        # Anywhere inside the band [cur, next) stays on the current level...
        assert Leveling.level_for_xp(next_threshold - 1) == level
        # ...and crossing next_threshold advances exactly one level.
        assert Leveling.level_for_xp(next_threshold) == level + 1


def test_level_boundaries_are_exact():
    """Spot-check the first few hand-computed thresholds and their edges."""
    # (xp, expected level) - boundaries and one below each.
    cases = [
        (0, 0),
        (99, 0),
        (100, 1),
        (399, 1),
        (400, 2),
        (899, 2),
        (900, 3),
        (1599, 3),
        (1600, 4),
    ]
    for xp, expected in cases:
        assert Leveling.level_for_xp(xp) == expected, f"xp={xp}"


def test_is_staticmethod_callable_without_instance():
    """Guard the call contract the rank/leaderboard/on_message paths depend on."""
    assert isinstance(
        Leveling.__dict__["level_for_xp"], staticmethod
    )
    # Callable straight off the class, returning a plain int.
    result = Leveling.level_for_xp(2500)
    assert result == 5
    assert isinstance(result, int)


# ---------------------------------------------------------------------------
# on_message hot-path gate (the leveling XP grant that runs for EVERY message)
# ---------------------------------------------------------------------------
#
# These drive on_message directly against fakes to prove the synchronous gate:
# a disabled guild and a command message must cost ZERO DB round-trips, while an
# organic message in an enabled guild earns XP exactly once per cooldown window.


class _FakeChannel:
    """A message's channel. ``parent_id`` models a THREAD.

    Faithful to discord.py: only ``discord.Thread`` carries ``parent_id`` (a
    plain slot attribute holding the id of the channel or forum it hangs
    under), and a thread's ``category_id`` is its PARENT's category, not one of
    its own - so a thread fake is built with a parent id and, when the parent
    sits in a category, that category's id.
    """

    def __init__(self, channel_id=100, category_id=None, parent_id=None):
        self.id = channel_id
        self.category_id = category_id
        if parent_id is not None:
            self.parent_id = parent_id
        self.sends = []

    async def send(self, *args, **kwargs):
        self.sends.append((args, kwargs))


class _FakeMsgAuthor:
    def __init__(self, uid, is_bot=False, role_ids=(), display_name=None):
        self.id = uid
        self.bot = is_bot
        self.mention = f"<@{uid}>"
        self.display_name = display_name or f"user-{uid}"
        self.roles = [types.SimpleNamespace(id=rid) for rid in role_ids]
        self.dm_sends = []

    async def send(self, *args, **kwargs):
        self.dm_sends.append((args, kwargs))


class _FakeMessage:
    def __init__(
        self,
        content="hello",
        guild_id=1,
        author_id=2,
        is_bot=False,
        channel_id=100,
        category_id=None,
        role_ids=(),
        guild_channels=None,
        parent_id=None,
        display_name=None,
        guild_name="guild",
    ):
        self.content = content
        if guild_id is not None:
            channels = dict(guild_channels or {})
            guild = types.SimpleNamespace(id=guild_id, name=guild_name)
            guild.get_channel = channels.get
            self.guild = guild
        else:
            self.guild = None
        self.author = _FakeMsgAuthor(
            author_id, is_bot, role_ids=role_ids, display_name=display_name
        )
        self.channel = _FakeChannel(channel_id, category_id, parent_id)


def _make_bot(
    fake_pool, prefixes=None, default_prefix="?", bot_user_id=999, get_cog=None
):
    _route_closed_month_fetchval(fake_pool)
    return types.SimpleNamespace(
        db_pool=fake_pool,
        prefixes=prefixes if prefixes is not None else {},
        default_prefix=default_prefix,
        user=types.SimpleNamespace(id=bot_user_id),
        # Cross-cog seam the reward-grant hook uses (bot.get_cog("LevelRewards")).
        # Defaults to "no such cog", matching a bot where LevelRewards never
        # loaded - the on_message path must tolerate that silently.
        get_cog=get_cog or (lambda name: None),
    )


def _enable(cog, guild_id=1, **overrides):
    """Arrange an enabled guild directly in the hot-path config map.

    Membership in cog._configs IS "leveling on for this guild"; overrides let a
    test pin a custom cooldown or xp band (e.g. xp_min=xp_max for a fixed gain).
    """
    cog._configs[guild_id] = leveling.LevelConfig(enabled=True, **overrides)


# The lazy prune's "which month closed?" lookup
# (cogs.community.leveling.engine.LATEST_CLOSED_MONTH_SQL) is recognised by this fragment - it
# is the only fetchval in this cog besides the grant statement.
_CLOSED_MONTH_NEEDLE = "LIKE 'M%'"


def _fetchval_calls(fake_pool):
    """Every fetchval EXCEPT the season closed-month lookup.

    That lookup shares the fetchval method with the grant statement and fires
    on every COLD period marker - i.e. the first grant of any guild after a
    restart - so counting it here would quietly turn "the grant is ONE round
    trip" into an assertion about something else. See _closed_month_lookups for
    the tests that are about the lookup itself.
    """
    return [
        c
        for c in fake_pool.calls
        if c[0] == "fetchval" and _CLOSED_MONTH_NEEDLE not in c[1]
    ]


def _closed_month_lookups(fake_pool):
    """The cold-marker "which month closed?" lookups, in call order."""
    return [
        c
        for c in fake_pool.calls
        if c[0] == "fetchval" and _CLOSED_MONTH_NEEDLE in c[1]
    ]


def _route_closed_month_fetchval(fake_pool, closed_month=None):
    """A query-aware `fetchval` stub, installed for every test by _make_bot.

    Same need as _route_fetch: one method now serves two different queries (the
    grant write and the closed-month lookup), so a single `fetchval_return` -
    an XP total in most tests - would otherwise come back as a period key and
    be compared against one. ``fake_pool.closed_month_return`` is the knob for
    the lookup; the grant keeps reading ``fetchval_return``, so no existing
    test has to know this exists.
    """
    fake_pool.closed_month_return = closed_month

    async def fetchval(query, *args):
        fake_pool.calls.append(("fetchval", query, args))
        if _CLOSED_MONTH_NEEDLE in query:
            return fake_pool.closed_month_return
        return fake_pool.fetchval_return

    fake_pool.fetchval = fetchval


def _route_fetch(fake_pool, no_xp_rows=None, multiplier_rows=None):
    """A query-aware `fetch` stub: routes the no-xp snapshot query and the L4
    xp_multipliers query to their own configured rows. Needed as soon as ANY
    test exercises on_message, since a grant-eligible message loads BOTH
    snapshots (the single global `fetch_return` FakePool offers cannot serve
    two different row shapes in the same test)."""

    async def fetch(query, *args):
        fake_pool.calls.append(("fetch", query, args))
        if "level_no_xp" in query:
            return no_xp_rows or []
        if "xp_multipliers" in query:
            return multiplier_rows or []
        return []

    fake_pool.fetch = fetch


async def test_disabled_guild_grants_no_xp_and_hits_no_db(fake_pool):
    """The default (leveling off) must cost zero awaits and zero DB round-trips."""
    cog = Leveling(_make_bot(fake_pool))  # _configs empty by default
    msg = _FakeMessage(content="hello there", guild_id=1, author_id=2)
    await cog.on_message(msg)
    assert fake_pool.calls == []
    assert len(cog._cooldowns) == 0


async def test_bot_author_is_ignored(fake_pool):
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)
    msg = _FakeMessage(content="hello", guild_id=1, author_id=2, is_bot=True)
    await cog.on_message(msg)
    assert fake_pool.calls == []


async def test_direct_message_is_ignored(fake_pool):
    cog = Leveling(_make_bot(fake_pool))
    msg = _FakeMessage(content="hello", guild_id=None, author_id=2)
    await cog.on_message(msg)
    assert fake_pool.calls == []


async def test_command_message_grants_no_xp(fake_pool):
    """A prefix command must not earn XP nor even start the cooldown."""
    cog = Leveling(_make_bot(fake_pool, default_prefix="?"))
    _enable(cog, 1)
    msg = _FakeMessage(content="?rank", guild_id=1, author_id=2)
    await cog.on_message(msg)
    assert fake_pool.calls == []
    assert len(cog._cooldowns) == 0


async def test_guild_custom_prefix_blocks_xp(fake_pool):
    cog = Leveling(_make_bot(fake_pool, prefixes={1: "y!"}))
    _enable(cog, 1)
    msg = _FakeMessage(content="y!rank", guild_id=1, author_id=2)
    await cog.on_message(msg)
    assert fake_pool.calls == []


async def test_bot_mention_command_grants_no_xp(fake_pool):
    cog = Leveling(_make_bot(fake_pool, bot_user_id=999))
    _enable(cog, 1)
    msg = _FakeMessage(content="<@999> rank", guild_id=1, author_id=2)
    await cog.on_message(msg)
    assert fake_pool.calls == []


async def test_organic_message_grants_xp(fake_pool):
    fake_pool.fetchval_return = 11000  # mid-band: no level-up regardless of gain
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)
    msg = _FakeMessage(content="hello everyone", guild_id=1, author_id=2)
    await cog.on_message(msg)

    writes = _fetchval_calls(fake_pool)
    assert len(writes) == 1
    _method, query, args = writes[0]
    assert "INSERT INTO levels" in query
    guild_id, user_id, gain, week_key, month_key = args
    assert (guild_id, user_id) == (1, 2)
    assert 15 <= gain <= 25
    assert msg.channel.sends == []  # no level-up announce mid-band
    # L6: the same round trip also carries both period keys for xp_period.
    assert week_key.startswith("W")
    assert month_key.startswith("M")


async def test_grant_honours_per_guild_xp_range(fake_pool):
    """The XP gain is drawn from the guild's own xp band, not a hard-coded 15-25."""
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=7, xp_max=7)  # degenerate band -> gain is exactly 7
    await cog.on_message(_FakeMessage(content="hello", guild_id=1, author_id=2))
    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 7


async def test_cooldown_blocks_second_message(fake_pool):
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)  # default 60s cooldown
    await cog.on_message(_FakeMessage(content="hi", guild_id=1, author_id=2))
    await cog.on_message(_FakeMessage(content="hey again", guild_id=1, author_id=2))
    assert len(_fetchval_calls(fake_pool)) == 1  # only the first earned XP


async def test_zero_cooldown_lets_every_message_earn(fake_pool):
    """A per-guild cooldown of 0 disables debouncing - proving the value is used."""
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, cooldown_seconds=0)
    await cog.on_message(_FakeMessage(content="one", guild_id=1, author_id=2))
    await cog.on_message(_FakeMessage(content="two", guild_id=1, author_id=2))
    assert len(_fetchval_calls(fake_pool)) == 2  # both earned: 0s window = no wait


# ---------------------------------------------------------------------------
# level_config load + toggle seam (the JSONB -> table read-through migration)
# ---------------------------------------------------------------------------


def _level_config_row(guild_id, **overrides):
    """A full level_config row as the DB would return it, defaults overridable."""
    row = {
        "guild_id": guild_id,
        "enabled": True,
        "cooldown_seconds": 60,
        "xp_min": 15,
        "xp_max": 25,
        "announce_mode": "channel",
        "announce_channel_id": None,
        "announce_template": None,
    }
    row.update(overrides)
    return row


async def test_cog_load_prefers_level_config_row_over_legacy_jsonb(fake_pool):
    """A level_config row wins over the legacy JSONB, and disabled rows stay off.

    Guild 10 has an enabled row with a custom cooldown AND a legacy JSONB true -
    the row must win (custom cooldown kept, not resurrected as a default). Guild 11
    has a disabled row -> off. Guild 20 has only the legacy bool -> default-enabled.
    """
    level_rows = [
        _level_config_row(10, cooldown_seconds=30),
        _level_config_row(11, enabled=False),
    ]
    legacy_rows = [{"guild_id": 20}, {"guild_id": 10}]  # 10 also in the legacy set

    async def fetch(query, *args):
        fake_pool.calls.append(("fetch", query, args))
        return level_rows if "level_config" in query else legacy_rows

    fake_pool.fetch = fetch
    cog = Leveling(_make_bot(fake_pool))
    await cog.cog_load()

    assert set(cog._configs) == {10, 20}
    assert cog._configs[10].cooldown_seconds == 30  # row wins over the JSONB default
    assert cog._configs[20] == leveling.LevelConfig(enabled=True)  # legacy fallback


async def test_cog_load_survives_db_error(fake_pool):
    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    fake_pool.fetch = boom
    cog = Leveling(_make_bot(fake_pool))
    await cog.cog_load()  # must not raise
    assert cog._configs == {}


async def test_set_enabled_on_writes_row_and_caches_config(fake_pool):
    fake_pool.fetchrow_return = _level_config_row(1)
    cog = Leveling(_make_bot(fake_pool))
    await cog.set_enabled(1, True)

    assert cog.is_enabled(1)
    writes = [c for c in fake_pool.calls if c[0] == "fetchrow"]
    assert len(writes) == 1
    _method, query, args = writes[0]
    assert "INSERT INTO level_config" in query
    assert args == (1, True)


async def test_set_enabled_off_removes_from_cache(fake_pool):
    fake_pool.fetchrow_return = _level_config_row(1, enabled=False)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)  # start enabled
    await cog.set_enabled(1, False)
    assert not cog.is_enabled(1)


def test_is_enabled_reflects_the_config_map(fake_pool):
    cog = Leveling(_make_bot(fake_pool))
    assert cog.is_enabled(5) is False
    _enable(cog, 5)
    assert cog.is_enabled(5) is True


# ---------------------------------------------------------------------------
# Level-reward announce integration (cross-cog seam: bot.get_cog("LevelRewards"))
# ---------------------------------------------------------------------------
#
# The pure add/remove decision math lives in cogs/community/leveling/reward_rules.py and the
# cog-level role application in tests/cogs/test_level_rewards.py; these tests
# only pin the Leveling side of the seam: the reward cog is called on every
# level-up (never per message), roles are granted regardless of the announce
# opt-out, the announce message gains a suffix only when something was granted
# AND announcing is on, and a rewards-cog failure never breaks the announce.


class _FakeGrantedRole:
    def __init__(self, role_id):
        self.id = role_id
        self.mention = f"<@&{role_id}>"


class _FakeRewardsCog:
    """Stand-in for cogs.community.leveling.level_rewards.LevelRewards."""

    def __init__(self, granted=None, raises=None):
        self.granted = list(granted or [])
        self.raises = raises
        self.calls = []

    async def grant_for_levelup(self, guild, member, old_level, new_level):
        self.calls.append((guild.id, member.id, old_level, new_level))
        if self.raises is not None:
            raise self.raises
        return self.granted


def _route_fetchval(fake_pool, xp_value, user_settings_raw=None):
    """A query-aware fetchval stub: routes the XP upsert and the settings.get_user
    read to their own configured return values (the single global
    ``fetchval_return`` FakePool offers cannot serve both in the same test, since
    a level-up in on_message calls fetchval twice for two different purposes).
    """

    async def fetchval(query, *args):
        fake_pool.calls.append(("fetchval", query, args))
        if "INSERT INTO levels" in query:
            return xp_value
        if "user_settings" in query:
            return user_settings_raw
        return None

    fake_pool.fetchval = fetchval


async def test_levelup_grants_roles_and_appends_announce_suffix(fake_pool):
    reward_role = _FakeGrantedRole(55)
    rewards_cog = _FakeRewardsCog(granted=[reward_role])
    bot = _make_bot(
        fake_pool,
        get_cog=lambda name: rewards_cog if name == "LevelRewards" else None,
    )
    cog = Leveling(bot)
    _enable(cog, 1, xp_min=1, xp_max=1)  # deterministic +1 XP per message
    _route_fetchval(fake_pool, xp_value=10000)  # old=9999 (lvl 9) -> new=10000 (lvl 10)

    msg = _FakeMessage(content="hello", guild_id=1, author_id=2)
    await cog.on_message(msg)

    assert rewards_cog.calls == [(1, 2, 9, 10)]  # old_level, new_level passed through
    assert len(msg.channel.sends) == 1
    text = msg.channel.sends[0][0][0]
    assert "reached level **10**" in text
    assert "<@&55>" in text  # the granted role's mention is in the suffix

    # The reward-role mention must NOT mass-ping every holder of that role: the
    # send suppresses role/@everyone pings while keeping the leveler's own ping.
    # ``users`` is the leveler HERSELF and nobody else (it used to be True,
    # i.e. "ping whoever the text parses to", which a display name could
    # steer - see test_levelup_never_pings_a_user_named_in_a_display_name).
    allowed = msg.channel.sends[0][1]["allowed_mentions"]
    assert allowed.roles is False
    assert allowed.everyone is False
    assert allowed.users == [msg.author]


async def test_levelup_opt_out_still_grants_roles_but_skips_announce(fake_pool):
    """The announce opt-out controls only the announce MESSAGE - reward roles
    are granted either way (grant_for_levelup runs outside the opt-out gate)."""
    reward_role = _FakeGrantedRole(55)
    rewards_cog = _FakeRewardsCog(granted=[reward_role])
    bot = _make_bot(
        fake_pool,
        get_cog=lambda name: rewards_cog if name == "LevelRewards" else None,
    )
    cog = Leveling(bot)
    _enable(cog, 1, xp_min=1, xp_max=1)
    _route_fetchval(
        fake_pool,
        xp_value=10000,
        user_settings_raw=json.dumps({"levelup_announce": False}),
    )

    msg = _FakeMessage(content="hello", guild_id=1, author_id=3)
    await cog.on_message(msg)

    assert rewards_cog.calls == [(1, 3, 9, 10)]  # still granted
    assert msg.channel.sends == []  # but nothing announced


async def test_levelup_without_rewards_cog_announces_plain(fake_pool):
    """No LevelRewards cog loaded: get_cog returns None, announce is unaffected."""
    bot = _make_bot(fake_pool)  # default get_cog -> always None
    cog = Leveling(bot)
    _enable(cog, 1, xp_min=1, xp_max=1)
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(content="hello", guild_id=1, author_id=4)
    await cog.on_message(msg)

    assert len(msg.channel.sends) == 1
    text = msg.channel.sends[0][0][0]
    assert "reached level **10**" in text
    assert "earned" not in text


async def test_rewards_cog_failure_does_not_break_the_announce(fake_pool):
    rewards_cog = _FakeRewardsCog(raises=RuntimeError("boom"))
    bot = _make_bot(
        fake_pool,
        get_cog=lambda name: rewards_cog if name == "LevelRewards" else None,
    )
    cog = Leveling(bot)
    _enable(cog, 1, xp_min=1, xp_max=1)
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(content="hello", guild_id=1, author_id=5)
    await cog.on_message(msg)  # must not raise

    assert len(msg.channel.sends) == 1
    text = msg.channel.sends[0][0][0]
    assert "reached level **10**" in text
    assert "earned" not in text  # the failed grant produced no roles to suffix


async def test_no_levelup_never_calls_the_rewards_cog(fake_pool):
    """Mid-band messages (no level crossed) must not touch the rewards seam at
    all - grants happen on level-up only, never per message (SCALE STORY)."""
    rewards_cog = _FakeRewardsCog(granted=[_FakeGrantedRole(55)])
    bot = _make_bot(
        fake_pool,
        get_cog=lambda name: rewards_cog if name == "LevelRewards" else None,
    )
    cog = Leveling(bot)
    _enable(cog, 1)
    fake_pool.fetchval_return = 11000  # mid-band, no level crossed (see above)

    msg = _FakeMessage(content="hello", guild_id=1, author_id=6)
    await cog.on_message(msg)

    assert rewards_cog.calls == []


# ---------------------------------------------------------------------------
# No-XP zones (L3) hot-path integration.
# ---------------------------------------------------------------------------
#
# The pure decision (is_no_xp_message) is covered in
# tests/cogs/test_leveling_engine.py; these tests pin the COG side of the
# seam: the snapshot is loaded from the DB at most ONCE per guild (a genuine
# cache, not a per-message query), a muted channel/category/role blocks the
# grant AND never even starts the cooldown, and refresh_no_xp_snapshot (the
# cross-cog hook cogs/community/leveling/level_config_ui.py calls after every write)
# makes a change visible on the very next message.


def _no_xp_fetch_calls(fake_pool):
    return [c for c in fake_pool.calls if c[0] == "fetch" and "level_no_xp" in c[1]]


async def test_no_xp_snapshot_is_loaded_once_then_cached(fake_pool):
    """A guild with no no-xp rows configured (fetch_return == [], the default)
    still costs exactly one `fetch` for its first message and zero for later
    ones - the cache holds the EMPTY snapshot, not a sentinel that re-queries."""
    fake_pool.fetchval_return = 11000  # mid-band, no level-up noise
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(content="one", guild_id=1, author_id=2))
    await cog.on_message(_FakeMessage(content="two", guild_id=1, author_id=3))

    assert len(_no_xp_fetch_calls(fake_pool)) == 1
    assert 1 in cog._no_xp


async def test_no_xp_channel_blocks_grant_and_never_touches_cooldown(fake_pool):
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "channel", "target_id": 100}])
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    msg = _FakeMessage(content="hi", guild_id=1, author_id=2, channel_id=100)
    await cog.on_message(msg)

    assert _fetchval_calls(fake_pool) == []  # no XP grant query at all
    assert len(cog._cooldowns) == 0  # the cooldown was never started either


async def test_no_xp_category_blocks_every_channel_inside_it(fake_pool):
    # a category id
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "channel", "target_id": 50}])
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    msg = _FakeMessage(
        content="hi", guild_id=1, author_id=2, channel_id=999, category_id=50
    )
    await cog.on_message(msg)

    assert _fetchval_calls(fake_pool) == []


async def test_no_xp_role_blocks_grant(fake_pool):
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "role", "target_id": 77}])
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    msg = _FakeMessage(content="hi", guild_id=1, author_id=2, role_ids=[77, 88])
    await cog.on_message(msg)

    assert _fetchval_calls(fake_pool) == []


async def test_no_xp_zone_does_not_affect_an_unrelated_channel(fake_pool):
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "channel", "target_id": 100}])
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    msg = _FakeMessage(content="hi", guild_id=1, author_id=2, channel_id=200)
    await cog.on_message(msg)

    assert len(_fetchval_calls(fake_pool)) == 1  # earned XP normally


async def test_a_muted_channel_mutes_the_threads_under_it(fake_pool):
    """P2, end to end on the hot path. #general is muted; a member opens a
    thread inside it and talks there. Before the parent lookup the thread's own
    id matched nothing and the message earned XP - a one-click XP farm in the
    very channel a moderator had just silenced."""
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "channel", "target_id": 100}])
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    msg = _FakeMessage(
        content="hi", guild_id=1, author_id=2, channel_id=777, parent_id=100
    )
    await cog.on_message(msg)

    assert _fetchval_calls(fake_pool) == []  # no XP grant query at all
    assert len(cog._cooldowns) == 0  # and the cooldown never started


async def test_a_thread_under_an_unmuted_channel_earns_normally(fake_pool):
    """The counter-test: the parent lookup must not mute what nobody muted."""
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "channel", "target_id": 100}])
    fake_pool.fetchval_return = 11000  # mid-band, no level-up noise
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    msg = _FakeMessage(
        content="hi", guild_id=1, author_id=2, channel_id=777, parent_id=200
    )
    await cog.on_message(msg)

    assert len(_fetchval_calls(fake_pool)) == 1  # earned XP normally


async def test_a_thread_can_be_muted_on_its_own_id(fake_pool):
    """A rule aimed at the thread itself still decides its own case."""
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "channel", "target_id": 777}])
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    msg = _FakeMessage(
        content="hi", guild_id=1, author_id=2, channel_id=777, parent_id=100
    )
    await cog.on_message(msg)

    assert _fetchval_calls(fake_pool) == []


async def test_resolving_a_threads_parent_costs_the_hot_path_no_round_trip(
    fake_pool,
):
    """THE hot-path bar for P2: on_message runs for every message in every
    guild, so closing the thread hole had to cost ZERO new awaits and ZERO new
    DB reads. A thread message and a plain-channel message in the same guild
    must therefore hit the pool exactly the same number of times - the parent
    id is one attribute read off the channel object already in hand, never a
    fetch of the parent channel."""
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "channel", "target_id": 999}])
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, cooldown_seconds=0)

    # Warm both snapshots (the one-per-guild cold reads) before counting.
    await cog.on_message(_FakeMessage(guild_id=1, author_id=2, channel_id=100))
    baseline = len(fake_pool.calls)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=3, channel_id=100))
    plain_cost = len(fake_pool.calls) - baseline

    before_thread = len(fake_pool.calls)
    await cog.on_message(
        _FakeMessage(guild_id=1, author_id=4, channel_id=777, parent_id=100)
    )
    thread_cost = len(fake_pool.calls) - before_thread

    assert thread_cost == plain_cost


async def test_a_boost_on_a_channel_follows_into_its_threads(fake_pool):
    """The multiplier half of P2. A 0.0 factor on #general is the sharpest
    probe available: it zeroes the grant, and a zeroed grant skips the write
    entirely - so the absence of the INSERT proves the thread inherited the
    parent's factor instead of silently falling back to 1.0."""
    _route_fetch(
        fake_pool,
        multiplier_rows=[{"kind": "channel", "target_id": 100, "factor": 0.0}],
    )
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    msg = _FakeMessage(
        content="hi", guild_id=1, author_id=2, channel_id=777, parent_id=100
    )
    await cog.on_message(msg)

    assert _fetchval_calls(fake_pool) == []


async def test_refresh_no_xp_snapshot_reloads_from_the_db(fake_pool):
    """The cross-cog hook: after a level_no_xp write, the caller re-reads the
    guild's rows and the NEW snapshot takes effect immediately, no restart."""
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2, channel_id=100))
    assert 1 in cog._no_xp
    assert cog._no_xp[1].channels == frozenset()

    # A channel gets muted; the config UI cog calls this after the DB write.
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "channel", "target_id": 100}])
    await cog.refresh_no_xp_snapshot(1)
    assert cog._no_xp[1].channels == frozenset({100})

    # The NEXT message in that channel is blocked without any further fetch.
    fetches_before = len(_no_xp_fetch_calls(fake_pool))
    msg = _FakeMessage(guild_id=1, author_id=3, channel_id=100)
    await cog.on_message(msg)
    assert len(_no_xp_fetch_calls(fake_pool)) == fetches_before  # cache hit
    assert msg.channel.sends == []


async def test_no_xp_empty_snapshot_short_circuits_before_the_membership_test(
    fake_pool, monkeypatch
):
    """HOT PATH allocation guard: a guild that configured NO zones must not even
    CALL is_no_xp_message (so the role-id generator is never built and
    Member.roles is never touched) - the `no_xp.channels or no_xp.roles` guard
    `and`-short-circuits first. This is the proxy for "zero allocations in the
    common case": the membership test, and the generator handed to it, are
    skipped entirely."""
    calls = []
    real = leveling.is_no_xp_message
    monkeypatch.setattr(
        leveling,
        "is_no_xp_message",
        lambda *a, **k: (calls.append(a), real(*a, **k))[1],
    )
    _route_fetch(fake_pool)  # no zones -> the EMPTY snapshot is cached
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2, role_ids=[7, 8]))

    assert calls == []  # short-circuited before is_no_xp_message
    assert len(_fetchval_calls(fake_pool)) == 1  # still earned XP normally


async def test_no_xp_nonempty_snapshot_does_run_the_membership_test(
    fake_pool, monkeypatch
):
    """The other side of the guard: a guild that DID configure a zone reaches
    is_no_xp_message (here with an unrelated role, so the message still earns)."""
    calls = []
    real = leveling.is_no_xp_message
    monkeypatch.setattr(
        leveling,
        "is_no_xp_message",
        lambda *a, **k: (calls.append(a), real(*a, **k))[1],
    )
    _route_fetch(fake_pool, no_xp_rows=[{"kind": "role", "target_id": 999}])
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2, role_ids=[7, 8]))

    assert len(calls) == 1  # the membership test ran (unrelated role -> allowed)
    assert len(_fetchval_calls(fake_pool)) == 1


# ---------------------------------------------------------------------------
# Announce control (L3): mode routing + the levelup_ping "no ping" flavour.
# ---------------------------------------------------------------------------
#
# resolve_announce_target/render_announce_template's pure decisions are
# covered in tests/cogs/test_leveling_engine.py; these drive
# _announce_levelup end to end through on_message against fakes for each
# route, proving the opt-out gate applies in every mode and levelup_ping
# swaps a mention for plain text without changing anything else.


def _route_fetchval_multi(fake_pool, xp_value, user_prefs):
    """Like _route_fetchval but serves DISTINCT per-user settings blobs, so a
    test can pin both levelup_announce and levelup_ping independently. Reads
    the level_config-less path: only the XP upsert and user_settings queries
    are routed (the cog never reads level_config directly - config is already
    in cog._configs for these tests, per _enable)."""

    async def fetchval(query, *args):
        fake_pool.calls.append(("fetchval", query, args))
        if "INSERT INTO levels" in query:
            return xp_value
        if "user_settings" in query:
            user_id = args[0]
            return json.dumps(user_prefs.get(user_id, {}))
        return None

    fake_pool.fetchval = fetchval


async def test_announce_mode_off_grants_roles_but_sends_nothing(fake_pool):
    reward_role = _FakeGrantedRole(55)
    rewards_cog = _FakeRewardsCog(granted=[reward_role])
    bot = _make_bot(
        fake_pool, get_cog=lambda name: rewards_cog if name == "LevelRewards" else None
    )
    cog = Leveling(bot)
    _enable(cog, 1, xp_min=1, xp_max=1, announce_mode="off")
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(guild_id=1, author_id=2)
    await cog.on_message(msg)

    assert rewards_cog.calls == [(1, 2, 9, 10)]  # roles still granted
    assert msg.channel.sends == []


async def test_announce_mode_dm_sends_to_the_member_not_the_channel(fake_pool):
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=1, xp_max=1, announce_mode="dm")
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(guild_id=1, author_id=2)
    await cog.on_message(msg)

    assert msg.channel.sends == []
    assert len(msg.author.dm_sends) == 1
    assert "reached level **10**" in msg.author.dm_sends[0][0][0]


async def test_announce_mode_dm_closed_dms_is_quiet(fake_pool):
    """discord.Forbidden on the DM (closed DMs) never breaks the level-up."""

    class _ClosedDMAuthor(_FakeMsgAuthor):
        async def send(self, *args, **kwargs):
            raise discord.Forbidden(
                types.SimpleNamespace(status=403, reason="Forbidden"), "Cannot send"
            )

    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=1, xp_max=1, announce_mode="dm")
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(guild_id=1, author_id=2)
    msg.author = _ClosedDMAuthor(2)
    await cog.on_message(msg)  # must not raise


async def test_announce_mode_fixed_sends_to_the_configured_channel(fake_pool):
    fixed_channel = _FakeChannel(channel_id=555)
    cog = Leveling(_make_bot(fake_pool))
    _enable(
        cog, 1, xp_min=1, xp_max=1, announce_mode="fixed", announce_channel_id=555
    )
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(guild_id=1, author_id=2, guild_channels={555: fixed_channel})
    await cog.on_message(msg)

    assert msg.channel.sends == []  # NOT the message's own channel
    assert len(fixed_channel.sends) == 1
    assert "reached level **10**" in fixed_channel.sends[0][0][0]


async def test_announce_mode_fixed_with_deleted_channel_is_quiet(fake_pool):
    """The fixed channel is missing from the guild cache (deleted) - no crash,
    no fallback send anywhere else (roles are still granted by the caller)."""
    cog = Leveling(_make_bot(fake_pool))
    _enable(
        cog, 1, xp_min=1, xp_max=1, announce_mode="fixed", announce_channel_id=555
    )
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(guild_id=1, author_id=2)  # no channel 555 registered
    await cog.on_message(msg)  # must not raise

    assert msg.channel.sends == []


async def test_announce_opt_out_applies_in_dm_mode_too(fake_pool):
    """The per-user opt-out is checked before the mode routing, so it silences
    every route, not just the default channel one."""
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=1, xp_max=1, announce_mode="dm")
    _route_fetchval(
        fake_pool, xp_value=10000, user_settings_raw=json.dumps({"levelup_announce": False})
    )

    msg = _FakeMessage(guild_id=1, author_id=2)
    await cog.on_message(msg)

    assert msg.channel.sends == []
    assert msg.author.dm_sends == []


async def test_announce_opt_out_applies_in_fixed_mode_too(fake_pool):
    """Fixed mode is gated by the SAME opt-out: an opted-out member gets nothing
    in the fixed channel, the origin channel, or a DM (roles still granted)."""
    fixed_channel = _FakeChannel(channel_id=555)
    cog = Leveling(_make_bot(fake_pool))
    _enable(
        cog, 1, xp_min=1, xp_max=1, announce_mode="fixed", announce_channel_id=555
    )
    _route_fetchval(
        fake_pool,
        xp_value=10000,
        user_settings_raw=json.dumps({"levelup_announce": False}),
    )

    msg = _FakeMessage(guild_id=1, author_id=2, guild_channels={555: fixed_channel})
    await cog.on_message(msg)

    assert fixed_channel.sends == []
    assert msg.channel.sends == []
    assert msg.author.dm_sends == []


async def test_levelup_ping_off_is_plain_text_in_dm_mode_too(fake_pool):
    """ping-off applies in every mode: a DM announce names the member without a
    mention just like the channel route does."""
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=1, xp_max=1, announce_mode="dm")
    _route_fetchval_multi(
        fake_pool, xp_value=10000, user_prefs={2: {"levelup_ping": False}}
    )

    msg = _FakeMessage(guild_id=1, author_id=2)
    await cog.on_message(msg)

    assert msg.channel.sends == []
    text = msg.author.dm_sends[0][0][0]
    assert msg.author.mention not in text
    assert msg.author.display_name in text


async def test_levelup_ping_off_names_the_member_without_mentioning_them(fake_pool):
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=1, xp_max=1)
    _route_fetchval_multi(
        fake_pool, xp_value=10000, user_prefs={2: {"levelup_ping": False}}
    )

    msg = _FakeMessage(guild_id=1, author_id=2)
    await cog.on_message(msg)

    text = msg.channel.sends[0][0][0]
    assert msg.author.mention not in text
    assert msg.author.display_name in text


async def test_a_display_name_can_never_make_the_bot_ping_someone_else(fake_pool):
    """P3. The announce quotes a MEMBER-WRITTEN display name, so a member who
    renames themselves to "<@victim>" had the bot ping that victim on every
    single level-up of theirs - from a name no moderator reads as an exploit.
    Two guards, both required: the send allows no user mention at all when the
    leveler asked not to be pinged, and the name itself is defused so its
    markdown cannot forge a link the bot appears to endorse."""
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=1, xp_max=1)
    _route_fetchval_multi(
        fake_pool, xp_value=10000, user_prefs={2: {"levelup_ping": False}}
    )

    msg = _FakeMessage(
        guild_id=1,
        author_id=2,
        display_name="<@1337> [click](https://evil.example)",
    )
    await cog.on_message(msg)

    args, kwargs = msg.channel.sends[0]
    # The ping guard: nobody at all, since this member opted out of their own.
    assert kwargs["allowed_mentions"].users is False
    assert kwargs["allowed_mentions"].roles is False
    assert kwargs["allowed_mentions"].everyone is False
    # The markup guard: the link is broken open into visible text.
    assert "\\[click]" in args[0]


async def test_the_announce_allows_only_the_levelers_own_mention(fake_pool):
    """With the ping ON, ``users`` names the leveler instead of saying True.
    True means "honour every user mention this text parses to", and the text
    also carries values the bot does not own - the guild name here, a display
    name in the test above - so a mention smuggled into one of them would ping
    a stranger. A one-element list allows the one mention this message is
    about and renders every other id as inert text."""
    cog = Leveling(_make_bot(fake_pool))
    _enable(
        cog,
        1,
        xp_min=1,
        xp_max=1,
        announce_template="{user} hit {level} in {guild}",
    )
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(guild_id=1, author_id=2, guild_name="<@1337>")
    await cog.on_message(msg)

    args, kwargs = msg.channel.sends[0]
    assert "<@1337>" in args[0]  # the smuggled id IS in the text ...
    assert kwargs["allowed_mentions"].users == [msg.author]  # ... and inert


async def test_levelup_ping_default_on_mentions_the_member(fake_pool):
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=1, xp_max=1)
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(guild_id=1, author_id=2)
    await cog.on_message(msg)

    assert msg.author.mention in msg.channel.sends[0][0][0]


async def test_custom_announce_template_is_rendered_with_the_roles_suffix(fake_pool):
    reward_role = _FakeGrantedRole(55)
    rewards_cog = _FakeRewardsCog(granted=[reward_role])
    bot = _make_bot(
        fake_pool, get_cog=lambda name: rewards_cog if name == "LevelRewards" else None
    )
    cog = Leveling(bot)
    _enable(
        cog,
        1,
        xp_min=1,
        xp_max=1,
        announce_template="Woo {user}, level {level} in {guild}!",
    )
    _route_fetchval(fake_pool, xp_value=10000)

    msg = _FakeMessage(guild_id=1, author_id=2)
    await cog.on_message(msg)

    text = msg.channel.sends[0][0][0]
    assert "Woo <@2>, level 10 in guild!" in text
    assert "and earned <@&55>" in text


# ---------------------------------------------------------------------------
# set_announce_mode / set_announce_template: the level_config writers used by
# cogs/community/leveling/level_config_ui.py. Mirrors set_enabled's own tests plus the
# `enabled`-seeded-from-legacy-JSONB upsert shape level_rewards_mode pins.
# ---------------------------------------------------------------------------


async def test_set_announce_mode_writes_row_and_caches_config(fake_pool):
    fake_pool.fetchrow_return = _level_config_row(
        1, announce_mode="dm", announce_channel_id=None
    )
    cog = Leveling(_make_bot(fake_pool))
    await cog.set_announce_mode(1, "dm")

    assert cog._configs[1].announce_mode == "dm"
    writes = [c for c in fake_pool.calls if c[0] == "fetchrow"]
    assert len(writes) == 1
    _method, query, args = writes[0]
    assert "INSERT INTO level_config" in query
    assert "COALESCE" in query  # enabled seeded from legacy JSONB, never clobbered
    assert "enabled = " not in query.split("RETURNING")[0].split("DO UPDATE")[1]
    assert args == (1, "dm", None)


async def test_set_announce_mode_fixed_stores_the_channel_id(fake_pool):
    fake_pool.fetchrow_return = _level_config_row(
        1, announce_mode="fixed", announce_channel_id=999
    )
    cog = Leveling(_make_bot(fake_pool))
    await cog.set_announce_mode(1, "fixed", 999)

    assert cog._configs[1].announce_mode == "fixed"
    assert cog._configs[1].announce_channel_id == 999


async def test_set_announce_mode_disabled_row_drops_the_guild_from_the_cache(fake_pool):
    fake_pool.fetchrow_return = _level_config_row(1, enabled=False)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)
    await cog.set_announce_mode(1, "channel")
    assert not cog.is_enabled(1)


async def test_set_announce_template_writes_row_and_caches_config(fake_pool):
    fake_pool.fetchrow_return = _level_config_row(
        1, announce_template="gg {user}"
    )
    cog = Leveling(_make_bot(fake_pool))
    await cog.set_announce_template(1, "gg {user}")

    assert cog._configs[1].announce_template == "gg {user}"
    writes = [c for c in fake_pool.calls if c[0] == "fetchrow"]
    _method, query, args = writes[0]
    assert "INSERT INTO level_config" in query
    assert args == (1, "gg {user}")


async def test_set_announce_template_none_resets_it(fake_pool):
    fake_pool.fetchrow_return = _level_config_row(1, announce_template=None)
    cog = Leveling(_make_bot(fake_pool))
    await cog.set_announce_template(1, None)
    assert cog._configs[1].announce_template is None


# ---------------------------------------------------------------------------
# Voice XP level-up routing (credit_voice_levelup): the seam the VoiceXP cog
# calls per credited member who crossed a level. It must behave IDENTICALLY to a
# message level-up - grant reward roles regardless of the announce opt-out, and
# announce per the guild's announce_mode - only here the origin "channel" is the
# VOICE channel's own text chat (the `channel` passed in).
# ---------------------------------------------------------------------------


def _voice_guild(guild_id=1, channels=None):
    channels = channels or {}
    return types.SimpleNamespace(
        id=guild_id, name="guild", get_channel=channels.get
    )


async def test_credit_voice_levelup_announces_to_the_voice_channel_and_grants(
    fake_pool,
):
    reward_role = _FakeGrantedRole(55)
    rewards_cog = _FakeRewardsCog(granted=[reward_role])
    bot = _make_bot(
        fake_pool,
        get_cog=lambda name: rewards_cog if name == "LevelRewards" else None,
    )
    cog = Leveling(bot)
    member = _FakeMsgAuthor(2)
    voice_channel = _FakeChannel(channel_id=777)  # a voice channel's text chat
    guild = _voice_guild(1)
    config = leveling.LevelConfig(enabled=True, announce_mode="channel")

    await cog.credit_voice_levelup(
        guild=guild,
        member=member,
        channel=voice_channel,
        config=config,
        old_xp=9975,  # level 9
        new_xp=10000,  # level 10 -> crossed
    )

    assert rewards_cog.calls == [(1, 2, 9, 10)]  # old_level, new_level passed
    assert len(voice_channel.sends) == 1
    text = voice_channel.sends[0][0][0]
    assert "reached level **10**" in text
    assert "<@&55>" in text  # granted role mention in the suffix
    # Role/@everyone pings stay suppressed (no mass ping of the reward role).
    allowed = voice_channel.sends[0][1]["allowed_mentions"]
    assert allowed.roles is False and allowed.everyone is False


async def test_credit_voice_levelup_no_threshold_crossed_is_a_noop(fake_pool):
    rewards_cog = _FakeRewardsCog(granted=[_FakeGrantedRole(55)])
    bot = _make_bot(
        fake_pool,
        get_cog=lambda name: rewards_cog if name == "LevelRewards" else None,
    )
    cog = Leveling(bot)
    member = _FakeMsgAuthor(2)
    voice_channel = _FakeChannel(channel_id=777)
    config = leveling.LevelConfig(enabled=True, announce_mode="channel")

    # Both totals sit inside level 10 -> not a level-up.
    await cog.credit_voice_levelup(
        guild=_voice_guild(1),
        member=member,
        channel=voice_channel,
        config=config,
        old_xp=10975,
        new_xp=11000,
    )

    assert rewards_cog.calls == []  # the reward seam is never touched
    assert voice_channel.sends == []  # nothing announced


async def test_credit_voice_levelup_respects_announce_off(fake_pool):
    """announce_mode 'off' still grants roles but sends nothing (parity with the
    message path)."""
    reward_role = _FakeGrantedRole(55)
    rewards_cog = _FakeRewardsCog(granted=[reward_role])
    bot = _make_bot(
        fake_pool,
        get_cog=lambda name: rewards_cog if name == "LevelRewards" else None,
    )
    cog = Leveling(bot)
    member = _FakeMsgAuthor(2)
    voice_channel = _FakeChannel(channel_id=777)
    config = leveling.LevelConfig(enabled=True, announce_mode="off")

    await cog.credit_voice_levelup(
        guild=_voice_guild(1),
        member=member,
        channel=voice_channel,
        config=config,
        old_xp=9975,
        new_xp=10000,
    )

    assert rewards_cog.calls == [(1, 2, 9, 10)]  # roles still granted
    assert voice_channel.sends == []  # but nothing announced


# ---------------------------------------------------------------------------
# XP multipliers (L4) hot-path integration.
# ---------------------------------------------------------------------------
#
# The pure stacking rule (compute_multiplier) is covered in
# tests/cogs/test_leveling_engine.py; these tests pin the COG side of the
# seam: the snapshot (xp_multipliers rows + the level_config event columns) is
# loaded at most ONCE per guild (a genuine cache), a boost scales the grant, a
# 0x boost skips the write entirely (but still starts the cooldown), and
# refresh_multiplier_snapshot (the cross-cog hook
# cogs/community/leveling/level_config_ui.py calls after every boost/event write) makes
# a change visible on the very next message.


def _multiplier_fetch_calls(fake_pool):
    return [c for c in fake_pool.calls if c[0] == "fetch" and "xp_multipliers" in c[1]]


def _event_fetchrow_calls(fake_pool):
    return [
        c for c in fake_pool.calls if c[0] == "fetchrow" and "event_factor" in c[1]
    ]


async def test_multiplier_snapshot_is_loaded_once_then_cached(fake_pool):
    """A guild with no boosts/event configured (the default empty rows/row)
    still costs exactly one xp_multipliers fetch + one event fetchrow for its
    first message, and zero for later ones."""
    fake_pool.fetchval_return = 11000  # mid-band, no level-up noise
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(content="one", guild_id=1, author_id=2))
    await cog.on_message(_FakeMessage(content="two", guild_id=1, author_id=3))

    assert len(_multiplier_fetch_calls(fake_pool)) == 1
    assert len(_event_fetchrow_calls(fake_pool)) == 1
    assert 1 in cog._multipliers
    assert cog._multipliers[1].is_trivial


async def test_multiplier_global_boost_scales_the_grant(fake_pool):
    fake_pool.fetchval_return = 11000
    _route_fetch(
        fake_pool,
        multiplier_rows=[
            {"kind": "global", "target_id": 0, "factor": 2.0}
        ],
    )
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)  # deterministic +10 XP before boost

    await cog.on_message(_FakeMessage(content="hi", guild_id=1, author_id=2))

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 20  # 10 base x 2.0 global boost


async def test_multiplier_channel_boost_beats_no_boost_elsewhere(fake_pool):
    fake_pool.fetchval_return = 11000
    _route_fetch(
        fake_pool,
        multiplier_rows=[{"kind": "channel", "target_id": 100, "factor": 3.0}],
    )
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)

    msg = _FakeMessage(content="hi", guild_id=1, author_id=2, channel_id=100)
    await cog.on_message(msg)

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 30  # 10 base x 3.0 channel boost


async def test_multiplier_role_boost_uses_the_highest_matching_role(fake_pool):
    fake_pool.fetchval_return = 11000
    _route_fetch(
        fake_pool,
        multiplier_rows=[
            {"kind": "role", "target_id": 7, "factor": 2.0},
            {"kind": "role", "target_id": 8, "factor": 4.0},
        ],
    )
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)

    msg = _FakeMessage(
        content="hi", guild_id=1, author_id=2, role_ids=[7, 8]
    )
    await cog.on_message(msg)

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 40  # highest of the two matching roles (4.0), not a product


async def test_multiplier_zero_factor_skips_the_write_but_starts_the_cooldown(fake_pool):
    _route_fetch(
        fake_pool,
        multiplier_rows=[{"kind": "global", "target_id": 0, "factor": 0.0}],
    )
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)

    msg = _FakeMessage(content="hi", guild_id=1, author_id=2)
    await cog.on_message(msg)

    assert _fetchval_calls(fake_pool) == []  # no INSERT INTO levels at all
    assert len(cog._cooldowns) == 1  # but the cooldown DID start


async def test_multiplier_trivial_snapshot_short_circuits_compute_multiplier(
    fake_pool, monkeypatch
):
    """HOT PATH allocation guard: a guild with no multiplier configuration at
    all must not even CALL compute_multiplier (so the role-id generator is
    never built) - mirrors the no-xp empty-snapshot short circuit."""
    calls = []
    real = leveling.compute_multiplier
    monkeypatch.setattr(
        leveling,
        "compute_multiplier",
        lambda *a, **k: (calls.append(a), real(*a, **k))[1],
    )
    fake_pool.fetchval_return = 11000
    _route_fetch(fake_pool)  # no boosts, no event
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2, role_ids=[7, 8]))

    assert calls == []
    assert len(_fetchval_calls(fake_pool)) == 1  # still earned XP normally


async def test_multiplier_nontrivial_snapshot_does_call_compute_multiplier(
    fake_pool, monkeypatch
):
    calls = []
    real = leveling.compute_multiplier
    monkeypatch.setattr(
        leveling,
        "compute_multiplier",
        lambda *a, **k: (calls.append(a), real(*a, **k))[1],
    )
    fake_pool.fetchval_return = 11000
    _route_fetch(
        fake_pool, multiplier_rows=[{"kind": "global", "target_id": 0, "factor": 1.5}]
    )
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    assert len(calls) == 1


async def test_refresh_multiplier_snapshot_reloads_from_the_db(fake_pool):
    """The cross-cog hook: after an xp_multipliers/event write, the caller
    re-reads the guild's rows and the NEW snapshot takes effect immediately,
    no restart."""
    fake_pool.fetchval_return = 11000
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))
    assert 1 in cog._multipliers
    assert cog._multipliers[1].is_trivial

    # A global boost gets added; the config UI cog calls this after the write.
    _route_fetch(
        fake_pool, multiplier_rows=[{"kind": "global", "target_id": 0, "factor": 2.0}]
    )
    await cog.refresh_multiplier_snapshot(1)
    assert cog._multipliers[1].global_factor == 2.0

    # The NEXT message picks up the boost without any further fetch.
    fetches_before = len(_multiplier_fetch_calls(fake_pool))
    msg = _FakeMessage(guild_id=1, author_id=3)
    await cog.on_message(msg)
    assert len(_multiplier_fetch_calls(fake_pool)) == fetches_before  # cache hit
    (_method, _query, args), = [
        c
        for c in _fetchval_calls(fake_pool)
        if c[2][1] == 3  # the second author's grant
    ]
    assert args[2] == 20  # 10 base x 2.0 boost


async def test_expired_event_is_lazily_nulled_and_ignored(fake_pool):
    """An event whose stored end time has already passed is treated as absent
    AND lazily nulled in level_config (no background timer needed)."""
    past = discord.utils.utcnow() - datetime.timedelta(hours=1)
    fake_pool.fetchval_return = 11000
    fake_pool.fetchrow_return = {"event_factor": 2.0, "event_ends_at": past}
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    assert cog._multipliers[1].event_factor is None
    assert cog._multipliers[1].event_ends_at is None
    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 10  # unaffected by the expired event

    nulls = [
        c
        for c in fake_pool.calls
        if c[0] == "execute" and "event_factor = NULL" in c[1]
    ]
    assert len(nulls) == 1
    assert nulls[0][2] == (1,)


async def test_active_event_boosts_the_grant(fake_pool):
    future = discord.utils.utcnow() + datetime.timedelta(hours=1)
    fake_pool.fetchval_return = 11000
    fake_pool.fetchrow_return = {"event_factor": 2.0, "event_ends_at": future}
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 20  # 10 base x 2.0 active event
    nulls = [
        c
        for c in fake_pool.calls
        if c[0] == "execute" and "event_factor = NULL" in c[1]
    ]
    assert nulls == []  # a still-active event is never nulled


# ---------------------------------------------------------------------------
# Period leaderboards (L6): the grant query gaining period rows, the lazy
# prune marker (maybe_prune_expired_periods), and the /top weekly|monthly
# read shaping.
# ---------------------------------------------------------------------------
#
# Period-key maths itself (ISO week edges, month rollover) is covered in
# tests/cogs/test_leveling_engine.py; these pin the COG side: a message
# grant carries BOTH period keys in the SAME round trip as the lifetime
# levels write (one fetchval call, never two), the lazy prune fires only
# once per rolled-over period (a cache hit is zero DB), and the `levels`
# command's period branch reads xp_period and shapes entries WITHOUT a
# "level" key while leaving the bare invocation byte-for-byte unchanged.


def _execute_calls(fake_pool):
    return [c for c in fake_pool.calls if c[0] == "execute"]


def _xp_period_deletes(fake_pool):
    return [c for c in _execute_calls(fake_pool) if "xp_period" in c[1]]


async def test_organic_message_grant_query_is_one_round_trip_for_all_three_writes(
    fake_pool,
):
    """One fetchval call carries the lifetime levels write AND both period
    upserts (a single multi-CTE SQL command), never three separate queries."""
    fake_pool.fetchval_return = 11000  # mid-band, no level-up noise
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    writes = _fetchval_calls(fake_pool)
    assert len(writes) == 1
    _method, query, _args = writes[0]
    assert "INSERT INTO levels" in query
    assert query.count("INSERT INTO xp_period") == 2  # the week AND month CTEs


async def test_maybe_prune_expired_periods_fires_on_first_check_for_a_guild(
    fake_pool,
):
    cog = Leveling(_make_bot(fake_pool))
    now = discord.utils.utcnow()

    await cog.maybe_prune_expired_periods(1, now)

    deletes = _xp_period_deletes(fake_pool)
    assert len(deletes) == 1
    assert deletes[0][2][0] == 1  # guild_id
    assert cog._period_markers.get(1) == leveling.current_period_keys(now)


async def test_maybe_prune_expired_periods_is_a_cache_hit_when_unchanged(fake_pool):
    cog = Leveling(_make_bot(fake_pool))
    now = discord.utils.utcnow()
    await cog.maybe_prune_expired_periods(1, now)
    fake_pool.calls.clear()

    await cog.maybe_prune_expired_periods(1, now)  # same instant -> same period

    assert fake_pool.calls == []  # zero DB on the cache-hit path


async def test_maybe_prune_expired_periods_refires_when_the_period_rolls_over(
    fake_pool,
):
    cog = Leveling(_make_bot(fake_pool))
    now = discord.utils.utcnow()
    await cog.maybe_prune_expired_periods(1, now)
    fake_pool.calls.clear()

    later = now + datetime.timedelta(days=8)  # rolls the ISO week (and maybe month)
    await cog.maybe_prune_expired_periods(1, later)

    assert len(_xp_period_deletes(fake_pool)) == 1
    assert cog._period_markers.get(1) == leveling.current_period_keys(later)


async def test_maybe_prune_expired_periods_survives_db_error(fake_pool):
    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    fake_pool.execute = boom
    cog = Leveling(_make_bot(fake_pool))

    await cog.maybe_prune_expired_periods(1)  # must not raise

    # The marker is still set despite the failed DELETE, so a persistently
    # failing guild does not retry the DELETE on every single message.
    assert cog._period_markers.get(1) is not None


async def test_on_message_grant_triggers_the_first_period_prune(fake_pool):
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    assert len(_xp_period_deletes(fake_pool)) == 1
    assert 1 in cog._period_markers


async def test_on_message_second_grant_same_period_skips_the_prune(fake_pool):
    fake_pool.fetchval_return = 11000
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, cooldown_seconds=0)  # both messages earn

    await cog.on_message(_FakeMessage(content="one", guild_id=1, author_id=2))
    await cog.on_message(_FakeMessage(content="two", guild_id=1, author_id=3))

    assert len(_xp_period_deletes(fake_pool)) == 1  # only the first grant fired it


# ---------------------------------------------------------------------------
# Season rollover dispatch (S1): the SAME in-memory period marker that gates
# the lazy prune also decides when a guild's MONTH closed, and hands that
# closed season to the Seasons cog. The engine itself (podium snapshot,
# champion role, announce) lives in tests/cogs/test_seasons.py; these pin the
# leveling side only - it must cost nothing when nothing rolled over, fire
# exactly once per month per guild, and never break a grant.
# ---------------------------------------------------------------------------


class _FakeSeasonsCog:
    def __init__(self, raises=None):
        self.calls = []
        self.raises = raises

    async def ensure_season_snapshot(self, guild, period_key=None, *, now=None):
        self.calls.append((getattr(guild, "id", None), period_key, now))
        if self.raises is not None:
            raise self.raises
        return []


def _make_season_bot(fake_pool, seasons_cog, guild_id=1, guild=None):
    """A bot exposing both cross-cog seams the dispatch uses."""
    bot = _make_bot(
        fake_pool,
        get_cog=lambda name: seasons_cog if name == "Seasons" else None,
    )
    resolved = guild if guild is not None else types.SimpleNamespace(id=guild_id)
    bot.get_guild = lambda gid: resolved if gid == guild_id else None
    return bot


async def _drain(cog):
    """Let the scheduled season tasks run to completion.

    The dispatch is deliberately NOT awaited by maybe_prune_expired_periods
    (it schedules a tracked task instead, so neither the level-up announce nor
    the voice sweep ever waits on rate-limited role moves), so every assertion
    about the engine has to yield to the loop first.
    """
    while cog._season_tasks:
        await asyncio.gather(*list(cog._season_tasks), return_exceptions=True)


async def test_month_rollover_dispatches_the_closed_season(fake_pool):
    """A cold marker with NO closed month in the data (a brand new guild):
    nothing to name, nothing to protect, and the engine short-circuits."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    now = discord.utils.utcnow()

    await cog.maybe_prune_expired_periods(1, now)
    await _drain(cog)

    assert len(seasons.calls) == 1
    guild_id, period_key, passed_now = seasons.calls[0]
    assert guild_id == 1
    assert period_key is None
    assert passed_now == now


# --- the COLD marker path (every restart, since the LRU starts empty) -------
#
# The marker is in memory only and the deploy is continuous, so "cold" is not
# an edge case: it is what EVERY guild looks like on its first grant of a new
# month after a restart. That branch has to resolve the closed month from the
# DATA, and it has to do it BEFORE the retention DELETE - the whole point of
# the clamp is to protect rows the DELETE would otherwise take with it.


async def test_cold_marker_resolves_the_closed_month_before_pruning(fake_pool):
    """A guild last active in JANUARY, first message in MAY, after a restart.

    Plain retention would cut at M2026-02 and delete January's rows - the very
    rows the season snapshot is about to read - and the marker cannot say
    otherwise because it is empty. So the month is read from xp_period first,
    then used BOTH as the prune's clamp and as the season handed over.
    """
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    _route_closed_month_fetchval(fake_pool, closed_month="M2026-01")
    may = datetime.datetime(2026, 5, 2, tzinfo=datetime.timezone.utc)

    await cog.maybe_prune_expired_periods(1, may)
    await _drain(cog)

    lookups = _closed_month_lookups(fake_pool)
    assert len(lookups) == 1
    assert lookups[0][2] == (1, "M2026-05")  # everything strictly before NOW
    deletes = _xp_period_deletes(fake_pool)
    assert deletes[0][2][2] == "M2026-01"  # clamped, not the M2026-02 cutoff
    # Order is the whole fix: resolve, THEN delete.
    assert fake_pool.calls.index(lookups[0]) < fake_pool.calls.index(deletes[0])
    assert [c[1] for c in seasons.calls] == ["M2026-01"]


async def test_cold_marker_lookup_failure_still_dispatches_the_rollover(fake_pool):
    """A DB hiccup on the resolution must not swallow the season: the dispatch
    still fires with None, which makes the engine resolve it for itself."""

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    fake_pool.fetchval = boom
    now = datetime.datetime(2026, 5, 2, tzinfo=datetime.timezone.utc)

    await cog.maybe_prune_expired_periods(1, now)  # must not raise
    await _drain(cog)

    deletes = _xp_period_deletes(fake_pool)
    # Nothing could be named, so nothing is clamped - the plain cutoff stands.
    assert deletes[0][2][2] == leveling.monthly_prune_cutoff_key(now)
    assert [c[1] for c in seasons.calls] == [None]


async def test_a_warm_marker_never_pays_the_closed_month_lookup(fake_pool):
    """The lookup is the COLD branch's price, once per guild per process. A
    guild whose marker is warm already knows the month for free."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    cog._period_markers[1] = ("W2026-26", "M2026-06")
    august = datetime.datetime(2026, 8, 3, tzinfo=datetime.timezone.utc)

    await cog.maybe_prune_expired_periods(1, august)
    await _drain(cog)

    assert _closed_month_lookups(fake_pool) == []
    assert [c[1] for c in seasons.calls] == ["M2026-06"]


async def test_a_week_only_rollover_never_pays_the_closed_month_lookup(fake_pool):
    """No month closed, so there is no season to protect or freeze - and the
    prune must not start paying a lookup several times a month."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    now = datetime.datetime(2026, 7, 20, tzinfo=datetime.timezone.utc)
    _week_key, month_key = leveling.current_period_keys(now)
    cog._period_markers[1] = ("W2026-29", month_key)

    await cog.maybe_prune_expired_periods(1, now)

    assert _closed_month_lookups(fake_pool) == []
    assert seasons.calls == []


async def test_dispatch_is_scheduled_not_awaited(fake_pool):
    """The season rollover must never be on the caller's await path: the
    message path would delay the first level-up announce of the month, and the
    voice sweep would serialize EVERY credited guild's rollover into the same
    tick right after midnight UTC on the 1st."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))

    await cog.maybe_prune_expired_periods(1, discord.utils.utcnow())

    assert seasons.calls == []  # scheduled, not run yet
    assert len(cog._season_tasks) == 1
    await _drain(cog)
    assert len(seasons.calls) == 1
    assert cog._season_tasks == set()  # the done callback discards it


async def test_dormant_guild_closes_the_month_its_marker_knows(fake_pool):
    """A guild active in June and TOTALLY silent in July: its first message in
    August must close JUNE, not the empty July that 'the month before now'
    would name. The marker is the only witness of what actually closed."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    cog._period_markers[1] = ("W2026-26", "M2026-06")
    august = datetime.datetime(2026, 8, 3, tzinfo=datetime.timezone.utc)

    await cog.maybe_prune_expired_periods(1, august)
    await _drain(cog)

    assert [c[1] for c in seasons.calls] == ["M2026-06"]


async def test_prune_never_eats_the_month_it_is_about_to_snapshot(fake_pool):
    """The retention DELETE runs FIRST, so its monthly cutoff is clamped to the
    marker's month: a guild dormant for more than PRUNE_PERIODS_BACK months
    must not have its podium rows deleted by the very call that closes it."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    cog._period_markers[1] = ("W2026-05", "M2026-01")
    may = datetime.datetime(2026, 5, 2, tzinfo=datetime.timezone.utc)

    await cog.maybe_prune_expired_periods(1, may)
    await _drain(cog)

    deletes = _xp_period_deletes(fake_pool)
    assert len(deletes) == 1
    # Unclamped this would be M2026-02 and January's rows would be gone.
    assert deletes[0][2][2] == "M2026-01"
    assert [c[1] for c in seasons.calls] == ["M2026-01"]


async def test_prune_cutoff_is_unclamped_when_no_season_rolled(fake_pool):
    """The clamp is only ever for a month awaiting its snapshot: a week-only
    rollover must keep the full retention cutoff."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    now = datetime.datetime(2026, 7, 20, tzinfo=datetime.timezone.utc)
    _week_key, month_key = leveling.current_period_keys(now)
    cog._period_markers[1] = ("W2026-29", month_key)

    await cog.maybe_prune_expired_periods(1, now)

    deletes = _xp_period_deletes(fake_pool)
    assert deletes[0][2][2] == leveling.monthly_prune_cutoff_key(now)


async def test_week_only_rollover_does_not_close_a_season(fake_pool):
    """A week rolls several times a month; only the MONTH component closing
    may dispatch a season."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    # Seed the marker by hand with the same month but the previous ISO week,
    # so exactly one component moves.
    now = datetime.datetime(2026, 7, 20, tzinfo=datetime.timezone.utc)
    week_key, month_key = leveling.current_period_keys(now)
    cog._period_markers[1] = ("W2026-29", month_key)

    await cog.maybe_prune_expired_periods(1, now)

    assert len(_xp_period_deletes(fake_pool)) == 1  # the prune still fired
    assert seasons.calls == []  # ...but no season closed


async def test_second_grant_in_the_same_month_never_re_dispatches(fake_pool):
    fake_pool.fetchval_return = 11000
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    _enable(cog, 1, cooldown_seconds=0)

    await cog.on_message(_FakeMessage(content="one", guild_id=1, author_id=2))
    await cog.on_message(_FakeMessage(content="two", guild_id=1, author_id=3))
    await _drain(cog)

    assert len(seasons.calls) == 1  # only the first grant of the month


async def test_unchanged_marker_never_reaches_the_seasons_cog(fake_pool):
    """The hot path's guarantee: with nothing rolled over, the marker test
    short-circuits BEFORE any await - no cog lookup, no DB, no dispatch."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    now = discord.utils.utcnow()
    await cog.maybe_prune_expired_periods(1, now)
    await _drain(cog)
    fake_pool.calls.clear()
    seasons.calls.clear()

    await cog.maybe_prune_expired_periods(1, now)

    assert fake_pool.calls == []
    assert seasons.calls == []
    assert cog._season_tasks == set()  # nothing was even scheduled


async def test_season_dispatch_failure_never_breaks_the_grant(fake_pool):
    fake_pool.fetchval_return = 11000
    seasons = _FakeSeasonsCog(raises=RuntimeError("seasons down"))
    cog = Leveling(_make_season_bot(fake_pool, seasons))
    _enable(cog, 1)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))  # must not raise
    await _drain(cog)  # the task swallows it too, into the log

    assert len(_fetchval_calls(fake_pool)) == 1  # the XP write still landed
    assert len(seasons.calls) == 1


async def test_cog_unload_cancels_an_in_flight_rollover(fake_pool):
    """A snapshot task outliving its cog would keep a stale cog alive and could
    announce after a reload replaced it."""
    seasons = _FakeSeasonsCog()
    cog = Leveling(_make_season_bot(fake_pool, seasons))

    await cog.maybe_prune_expired_periods(1, discord.utils.utcnow())
    tasks = list(cog._season_tasks)
    cog.cog_unload()
    await asyncio.gather(*tasks, return_exceptions=True)

    assert all(t.cancelled() for t in tasks)
    assert seasons.calls == []


async def test_missing_seasons_cog_is_a_noop(fake_pool):
    """A bot without the Seasons extension loaded pays one dict read: the cog
    lookup comes FIRST, so this bot's missing get_guild is never touched."""
    cog = Leveling(_make_bot(fake_pool))  # get_cog returns None, no get_guild

    await cog.maybe_prune_expired_periods(1, discord.utils.utcnow())

    assert len(_xp_period_deletes(fake_pool)) == 1


async def test_uncached_guild_is_skipped_without_calling_the_engine(fake_pool):
    seasons = _FakeSeasonsCog()
    bot = _make_season_bot(fake_pool, seasons, guild_id=1)
    cog = Leveling(bot)

    await cog.maybe_prune_expired_periods(999, discord.utils.utcnow())  # not cached

    assert seasons.calls == []


# ---------------------------------------------------------------------------
# /top weekly|monthly reads (the `levels` command's LeaderboardView).
# ---------------------------------------------------------------------------


class _FakeLBMember:
    def __init__(self, uid, name):
        self.id = uid
        self.display_name = name
        self.display_avatar = types.SimpleNamespace(url=f"https://avatar/{uid}")


class _FakeLBGuild:
    def __init__(self, guild_id=1, name="guild", members=None):
        self.id = guild_id
        self.name = name
        self._members = {m.id: m for m in (members or [])}

    def get_member(self, uid):
        return self._members.get(uid)

    async def query_members(self, *, user_ids, limit, cache):
        self.asked = user_ids
        return [m for m in getattr(self, "away", ()) if m.id in user_ids]


def _lb_route_fetch(fake_pool, levels_rows=None, period_rows=None):
    """Routes `fetch` by target table, mirroring `_route_fetch` above."""

    async def fetch(query, *args):
        fake_pool.calls.append(("fetch", query, args))
        if "FROM xp_period" in query:
            return period_rows or []
        if "FROM levels" in query:
            return levels_rows or []
        return []

    fake_pool.fetch = fetch


async def test_levels_bare_invocation_reads_the_lifetime_table_and_shows_levels(
    fake_pool, make_context
):
    member = _FakeLBMember(2, "Ada")
    _lb_route_fetch(fake_pool, levels_rows=[{"user_id": 2, "xp": 2500}])
    cog = Leveling(_make_bot(fake_pool))
    ctx = make_context(guild=_FakeLBGuild(1, members=[member]))

    await cog.leaderboard.callback(cog, ctx, period=None)

    fetches = [c for c in fake_pool.calls if c[0] == "fetch"]
    assert len(fetches) == 1
    query, args = fetches[0][1], fetches[0][2]
    assert "FROM levels" in query and "xp_period" not in query
    assert args == (1,)  # only guild_id - unchanged from before L6
    view = ctx.sends[0][1]["view"]
    container = view.children[0]
    assert "Leaderboard | guild" in container.children[0].content
    # A single entry -> no remainder, so the podium Section sits at index 2
    # (title TextDisplay, Separator, Section).
    assert "Level **5**" in container.children[2].children[0].content


async def test_levels_weekly_reads_xp_period_for_the_current_week_and_hides_level(
    fake_pool, make_context
):
    member = _FakeLBMember(2, "Ada")
    now = discord.utils.utcnow()
    week_key, _month_key = leveling.current_period_keys(now)
    _lb_route_fetch(fake_pool, period_rows=[{"user_id": 2, "xp": 300}])
    cog = Leveling(_make_bot(fake_pool))
    ctx = make_context(guild=_FakeLBGuild(1, members=[member]))

    await cog.leaderboard.callback(cog, ctx, period="weekly")

    fetches = [c for c in fake_pool.calls if c[0] == "fetch"]
    assert len(fetches) == 1
    query, args = fetches[0][1], fetches[0][2]
    assert "FROM xp_period" in query
    assert args == (1, week_key)
    view = ctx.sends[0][1]["view"]
    text = view.children[0].children[2].children[0].content
    assert "Level" not in text  # period views show XP, never a lifetime level
    assert "300 XP" in text


@pytest.mark.parametrize("period", [None, "weekly"])
async def test_the_leaderboard_names_members_the_bot_has_not_seen(
    fake_pool, make_context, period
):
    """It starts without the member lists; only those who really left stay a number."""
    rows = [{"user_id": uid, "xp": 300} for uid in (2, 3, 4)]
    _lb_route_fetch(fake_pool, levels_rows=rows, period_rows=rows)
    cog = Leveling(_make_bot(fake_pool))
    guild = _FakeLBGuild(1, members=[_FakeLBMember(2, "Ada")])
    guild.away = [_FakeLBMember(3, "Grace")]
    ctx = make_context(guild=guild)

    await cog.leaderboard.callback(cog, ctx, period=period)

    names = [entry["name"] for entry in ctx.sends[0][1]["view"].entries]
    assert names == ["Ada", "Grace", "User 4"]
    assert guild.asked == [3, 4]


async def test_levels_monthly_empty_period_sends_the_period_specific_empty_embed(
    fake_pool, make_context
):
    now = discord.utils.utcnow()
    _week_key, month_key = leveling.current_period_keys(now)
    _lb_route_fetch(fake_pool, period_rows=[])
    cog = Leveling(_make_bot(fake_pool))
    cog._configs[1] = {}
    ctx = make_context(guild=_FakeLBGuild(1))

    await cog.leaderboard.callback(cog, ctx, period="monthly")

    fetches = [c for c in fake_pool.calls if c[0] == "fetch"]
    assert fetches[0][2] == (1, month_key)
    embed = ctx.sends[0][1]["embed"]
    assert "this month" in embed.description


@pytest.mark.parametrize("period", [None, "weekly", "monthly"])
async def test_an_empty_leaderboard_says_when_levels_are_off(
    fake_pool, make_context, period
):
    _lb_route_fetch(fake_pool, period_rows=[])
    cog = Leveling(_make_bot(fake_pool))
    ctx = make_context(guild=_FakeLBGuild(1))
    await cog.leaderboard.callback(cog, ctx, period=period)
    assert "Levels are off in this server" in ctx.sends[0][1]["embed"].description


# ---------------------------------------------------------------------------
# Admin XP routing (L5): apply_admin_xp_change - the seam the /levelconfig xp cog
# calls after a manual XP write. A level UP grants roles + announces (like a
# message level-up); a level DOWN reconciles roles and NEVER announces; no
# crossing is a no-op. Admin edits never touch xp_period (the /levelconfig xp
# cog's own DB writes prove that; this seam only concerns the lifetime level).
# ---------------------------------------------------------------------------


class _ReconcileRewardsCog(_FakeRewardsCog):
    """A rewards cog that also records reconcile_for_level (the level-DOWN seam)."""

    def __init__(self, granted=None):
        super().__init__(granted=granted)
        self.reconcile_calls = []

    async def reconcile_for_level(self, guild, member, level):
        self.reconcile_calls.append((guild.id, member.id, level))
        return [], []


async def test_apply_admin_xp_change_up_grants_roles_and_announces(fake_pool):
    reward_role = _FakeGrantedRole(55)
    rewards_cog = _ReconcileRewardsCog(granted=[reward_role])
    bot = _make_bot(
        fake_pool, get_cog=lambda n: rewards_cog if n == "LevelRewards" else None
    )
    cog = Leveling(bot)
    _enable(cog, 1)  # config present -> announce enabled
    member = _FakeMsgAuthor(2)
    channel = _FakeChannel(channel_id=100)

    await cog.apply_admin_xp_change(
        guild=_voice_guild(1), member=member, channel=channel,
        old_xp=9975, new_xp=10000,  # level 9 -> 10
    )

    assert rewards_cog.calls == [(1, 2, 9, 10)]  # grant_for_levelup, up span
    assert rewards_cog.reconcile_calls == []  # not the down path
    assert len(channel.sends) == 1
    text = channel.sends[0][0][0]
    assert "reached level **10**" in text
    assert "<@&55>" in text


async def test_apply_admin_xp_change_up_without_config_grants_but_no_announce(
    fake_pool,
):
    """Leveling OFF for the guild: reward roles still apply (a separate opt-in),
    but there is no cached config to route an announce, so nothing is sent."""
    rewards_cog = _ReconcileRewardsCog(granted=[_FakeGrantedRole(55)])
    bot = _make_bot(
        fake_pool, get_cog=lambda n: rewards_cog if n == "LevelRewards" else None
    )
    cog = Leveling(bot)  # NOT enabled -> get_config returns None
    member = _FakeMsgAuthor(2)
    channel = _FakeChannel(channel_id=100)

    await cog.apply_admin_xp_change(
        guild=_voice_guild(1), member=member, channel=channel,
        old_xp=9975, new_xp=10000,
    )

    assert rewards_cog.calls == [(1, 2, 9, 10)]  # roles granted regardless
    assert channel.sends == []  # but no announce without a config


async def test_apply_admin_xp_change_down_reconciles_and_never_announces(fake_pool):
    rewards_cog = _ReconcileRewardsCog()
    bot = _make_bot(
        fake_pool, get_cog=lambda n: rewards_cog if n == "LevelRewards" else None
    )
    cog = Leveling(bot)
    _enable(cog, 1)
    member = _FakeMsgAuthor(2)
    channel = _FakeChannel(channel_id=100)

    await cog.apply_admin_xp_change(
        guild=_voice_guild(1), member=member, channel=channel,
        old_xp=10000, new_xp=9900,  # level 10 -> 9
    )

    assert rewards_cog.reconcile_calls == [(1, 2, 9)]  # reconcile to the new level
    assert rewards_cog.calls == []  # grant_for_levelup NOT called on a down move
    assert channel.sends == []  # a downward move is never announced


async def test_apply_admin_xp_change_no_crossing_is_a_noop(fake_pool):
    rewards_cog = _ReconcileRewardsCog(granted=[_FakeGrantedRole(55)])
    bot = _make_bot(
        fake_pool, get_cog=lambda n: rewards_cog if n == "LevelRewards" else None
    )
    cog = Leveling(bot)
    _enable(cog, 1)
    member = _FakeMsgAuthor(2)
    channel = _FakeChannel(channel_id=100)

    await cog.apply_admin_xp_change(
        guild=_voice_guild(1), member=member, channel=channel,
        old_xp=10500, new_xp=10600,  # both level 10
    )

    assert rewards_cog.calls == []
    assert rewards_cog.reconcile_calls == []
    assert channel.sends == []


async def test_apply_admin_xp_change_down_without_rewards_cog_is_quiet(fake_pool):
    """No LevelRewards cog loaded: a level-down reconcile is skipped silently."""
    cog = Leveling(_make_bot(fake_pool))  # default get_cog -> None
    member = _FakeMsgAuthor(2)
    channel = _FakeChannel(channel_id=100)

    await cog.apply_admin_xp_change(
        guild=_voice_guild(1), member=member, channel=channel,
        old_xp=10000, new_xp=0,
    )  # must not raise

    assert channel.sends == []


# ---------------------------------------------------------------------------
# Leaderboard pagination (L5): LeaderboardView pages of 15. Page 0 keeps the
# podium (avatar Sections); page 1+ is a plain ranked list. Prev/Next are
# author-gated (AuthorLayoutView) and only appear past one page.
# ---------------------------------------------------------------------------


def _lb_entries(n, with_level=True):
    entries = []
    for i in range(1, n + 1):
        entry = {"rank": i, "name": f"u{i}", "xp": 100000 - i, "avatar_url": f"a{i}"}
        if with_level:
            entry["level"] = 5
        entries.append(entry)
    return entries


def _action_rows(container):
    return [c for c in container.children if isinstance(c, discord.ui.ActionRow)]


def _sections(container):
    return [c for c in container.children if isinstance(c, discord.ui.Section)]


def test_leaderboard_single_page_has_no_pager():
    view = LeaderboardView(1, "Board", _lb_entries(15))  # exactly one page
    container = view.children[0]
    assert _action_rows(container) == []  # no Prev/Next on a single page
    assert len(_sections(container)) == 5  # podium still present


def test_leaderboard_multipage_page_zero_has_podium_and_pager():
    view = LeaderboardView(1, "Board", _lb_entries(30))
    container = view.children[0]
    rows = _action_rows(container)
    assert len(rows) == 1
    buttons = list(rows[0].children)
    assert len(buttons) == 2
    assert buttons[0].disabled is True   # Prev disabled on page 0
    assert buttons[1].disabled is False  # Next enabled
    assert len(_sections(container)) == 5  # page 0 keeps the podium


async def test_leaderboard_next_drops_podium_for_a_plain_list(make_interaction):
    view = LeaderboardView(1, "Board", _lb_entries(30))
    interaction = make_interaction(user_id=1)

    await view._next(interaction)

    assert view.page == 1
    container = view.children[0]
    assert _sections(container) == []  # page 1+ is a plain ranked list, no avatars
    # The plain list carries the page's absolute ranks (16..30).
    list_text = container.children[2].content
    assert "**#16**" in list_text
    assert "**#30**" in list_text
    buttons = list(_action_rows(container)[0].children)
    assert buttons[0].disabled is False  # Prev now enabled
    assert buttons[1].disabled is True   # Next disabled on the last page (2 of 2)
    assert interaction.edits  # edited in place


async def test_leaderboard_prev_from_page_one_returns_to_podium(make_interaction):
    view = LeaderboardView(1, "Board", _lb_entries(30))
    view.page = 1
    view._build()

    await view._prev(make_interaction(user_id=1))

    assert view.page == 0
    assert len(_sections(view.children[0])) == 5  # podium is back


def test_leaderboard_period_entries_paginate_without_a_level_key():
    """Period views omit the 'level' key; a later page still renders each row."""
    view = LeaderboardView(1, "Board", _lb_entries(20, with_level=False))
    view.page = 1
    view._build()
    container = view.children[0]
    list_text = container.children[2].content
    assert "**#16**" in list_text
    assert "level" not in list_text.lower()  # period rows show XP, never a level


@pytest.mark.parametrize("direction", ["_next", "_prev"])
async def test_a_page_flip_never_re_arms_the_mentions(direction, make_interaction):
    """P3. The board names its ranks with member-written display names, and the
    initial send suppresses mentions - but an EDIT re-evaluates them, and
    discord.py folds the client-wide default (users=True) into any edit that
    does not say otherwise. So a member named "<@victim>" pinged that victim
    again on every page flip, of every member's leaderboard. Both directions
    have to say it, because either can be the flip that renders their row."""
    view = LeaderboardView(1, "Board", _lb_entries(30))
    if direction == "_prev":
        view.page = 1
        view._build()
    interaction = make_interaction(user_id=1)

    await getattr(view, direction)(interaction)

    assert interaction.edits, "the flip must still edit the message"
    allowed = interaction.edits[0][1]["allowed_mentions"]
    assert allowed.users is False
    assert allowed.roles is False
    assert allowed.everyone is False


def test_leaderboard_is_author_gated():
    """The pager is author-gated (AuthorLayoutView), so only the invoker drives it."""
    view = LeaderboardView(4242, "Board", _lb_entries(30))
    assert view.author_id == 4242


async def test_levels_builds_every_row_and_paginates(fake_pool, make_context):
    members = [_FakeLBMember(i, f"u{i}") for i in range(1, 21)]
    rows = [{"user_id": i, "xp": 50000 - i} for i in range(1, 21)]
    _lb_route_fetch(fake_pool, levels_rows=rows)
    cog = Leveling(_make_bot(fake_pool))
    ctx = make_context(guild=_FakeLBGuild(1, members=members))

    await cog.leaderboard.callback(cog, ctx, period=None)

    view = ctx.sends[0][1]["view"]
    assert len(view.entries) == 20  # ALL rows built, not sliced to one page
    assert view.author_id == ctx.author.id  # pager bound to the invoker
    assert len(_action_rows(view.children[0])) == 1  # 20 > 15 -> pager present


# ---------------------------------------------------------------------------
# Top.gg vote boost (V1) - the one USER-scoped factor on the XP paths.
# ---------------------------------------------------------------------------
#
# The vote itself (payload, upsert, hand-off) is covered in
# tests/cogs/test_votes.py; the SQL's own semantics were proven against a real
# Postgres. What is guarded HERE is the half that lives in this cog: the boot
# read, the in-memory map's lifecycle, the stacking rule against the guild
# multiplier, and above all the cost of the read on a path that runs for every
# message that clears the cooldown.


def _boost(cog, user_id, hours=12):
    """Arm a boost the way a vote would, without going near the DB."""
    cog._vote_boosts[user_id] = discord.utils.utcnow() + datetime.timedelta(
        hours=hours
    )


async def test_a_voter_earns_the_boosted_grant(fake_pool):
    fake_pool.fetchval_return = 11000
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)
    _boost(cog, 2)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 15  # 10 base x 1.5 vote boost


async def test_a_non_voter_earns_exactly_what_they_did_before(fake_pool):
    """The additive rule: with no boost armed, the grant is untouched."""
    fake_pool.fetchval_return = 11000
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 10
    assert cog._vote_boosts == {}


async def test_the_boost_only_follows_the_user_who_voted(fake_pool):
    fake_pool.fetchval_return = 11000
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)
    _boost(cog, 2)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=3))

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 10


async def test_the_boost_multiplies_what_the_guild_maths_produced(fake_pool):
    """The stacking rule, pinned: guild product FIRST, vote boost on top."""
    fake_pool.fetchval_return = 11000
    _route_fetch(
        fake_pool,
        multiplier_rows=[{"kind": "global", "target_id": 0, "factor": 2.0}],
    )
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)
    _boost(cog, 2)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 30  # (10 x 2.0 guild) x 1.5 vote


async def test_a_muted_zone_stays_muted_for_a_voter(fake_pool):
    """A guild that zeroed XP here keeps it zero: the boost is applied AFTER
    the zero-gain early return, so it can never resurrect a muted grant."""
    _route_fetch(
        fake_pool,
        multiplier_rows=[{"kind": "global", "target_id": 0, "factor": 0.0}],
    )
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)
    _boost(cog, 2)

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    assert _fetchval_calls(fake_pool) == []
    assert len(cog._cooldowns) == 1  # the cooldown still started


async def test_an_expired_boost_neither_boosts_nor_lingers(fake_pool):
    """Delete-on-read: a lapsed voter is back to normal AND stops costing
    memory the next time they speak."""
    fake_pool.fetchval_return = 11000
    _route_fetch(fake_pool)
    cog = Leveling(_make_bot(fake_pool))
    _enable(cog, 1, xp_min=10, xp_max=10)
    _boost(cog, 2, hours=-1)  # expired an hour ago

    await cog.on_message(_FakeMessage(guild_id=1, author_id=2))

    (_method, _query, args), = _fetchval_calls(fake_pool)
    assert args[2] == 10
    assert cog._vote_boosts == {}


async def test_a_boosted_voter_costs_the_hot_path_no_extra_round_trip(fake_pool):
    """SCALE: the boost is read from memory, so a voter's message costs exactly
    the same number of DB calls as a non-voter's."""
    fake_pool.fetchval_return = 11000
    _route_fetch(fake_pool)
    plain = Leveling(_make_bot(fake_pool))
    _enable(plain, 1, xp_min=10, xp_max=10)
    await plain.on_message(_FakeMessage(guild_id=1, author_id=2))
    baseline = len(fake_pool.calls)

    fake_pool.calls.clear()
    voter = Leveling(_make_bot(fake_pool))
    _enable(voter, 1, xp_min=10, xp_max=10)
    _boost(voter, 2)
    await voter.on_message(_FakeMessage(guild_id=1, author_id=2))

    assert len(fake_pool.calls) == baseline


def test_the_boost_read_is_a_plain_synchronous_dict_lookup():
    """HOT PATH guard. apply_vote_boost sits between the multiplier maths and
    the XP write on a path taken by every message that clears the cooldown, so
    it must be a plain def: no await, no DB, no clock read of its own (it is
    handed the `now` on_message already read), and ONE dict lookup."""
    import ast
    import inspect
    import textwrap

    source = textwrap.dedent(inspect.getsource(Leveling.apply_vote_boost))
    func = ast.parse(source).body[0]

    assert isinstance(func, ast.FunctionDef)  # NOT an async def
    assert not [
        node
        for node in ast.walk(func)
        if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith))
    ]
    assert "utcnow" not in source  # the caller's clock reading, not a second one
    lookups = [
        node
        for node in ast.walk(func)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
    ]
    assert len(lookups) == 1


def test_the_hot_path_reads_the_boost_between_the_multiplier_and_the_write():
    """Order guard, on the SOURCE: the call must sit after the multiplier block
    (so the guild product is what gets multiplied, and a zeroed grant has
    already returned) and before the grant statement."""
    import inspect

    source = inspect.getsource(Leveling.on_message)
    boost = source.index("apply_vote_boost")
    assert source.index("apply_multiplier") < boost
    assert boost < source.index("INSERT INTO levels")


async def test_the_boot_read_loads_only_the_boosts_still_running(fake_pool):
    expiry = discord.utils.utcnow() + datetime.timedelta(hours=5)
    fake_pool.fetch_return = [{"user_id": 7, "boost_expires_at": expiry}]
    cog = Leveling(_make_bot(fake_pool))

    await cog.reload_vote_boosts()

    (_method, query, _args), = [c for c in fake_pool.calls if c[0] == "fetch"]
    assert "FROM topgg_votes" in query
    assert "boost_expires_at > now()" in query  # expired rows never enter memory
    assert cog._vote_boosts == {7: expiry}


async def test_a_failed_boost_read_never_costs_the_guild_config(fake_pool):
    """cog_load guards the two loads separately: leveling must come up even
    with no boosts, and vice versa."""
    calls = []

    async def fetch(query, *args):
        calls.append(query)
        if "topgg_votes" in query:
            raise RuntimeError("db down")
        return []

    fake_pool.fetch = fetch
    cog = Leveling(_make_bot(fake_pool))

    await cog.cog_load()  # must not raise

    assert any("topgg_votes" in q for q in calls)
    assert cog._configs == {}  # loaded (empty), not left unbuilt
    assert cog._vote_boosts == {}


def test_arming_a_vote_sweeps_the_lapsed_boosts_with_it():
    """The map's only sweep, on its only writer: a vote is rare, so an O(n)
    pass here is what saves both XP hot paths from ever needing more than one
    dict.get - and is why no timer exists."""
    cog = Leveling(types.SimpleNamespace())
    now = discord.utils.utcnow()
    cog._vote_boosts = {
        1: now - datetime.timedelta(hours=1),  # lapsed
        2: now + datetime.timedelta(hours=3),  # live
    }

    cog.note_vote_boost(9, now + datetime.timedelta(hours=12))

    assert sorted(cog._vote_boosts) == [2, 9]


def test_arming_the_same_voter_twice_replaces_their_deadline():
    cog = Leveling(types.SimpleNamespace())
    first = discord.utils.utcnow() + datetime.timedelta(hours=12)
    second = first + datetime.timedelta(hours=12)

    cog.note_vote_boost(5, first)
    cog.note_vote_boost(5, second)

    assert cog._vote_boosts == {5: second}


def test_forgetting_a_voter_drops_their_boost_and_is_idempotent():
    """The erasure seam, reached from cogs.community.votes.forget_vote_boost
    after privacy.delete_user_profile removed the row."""
    cog = Leveling(types.SimpleNamespace())
    _boost(cog, 3)

    assert cog.forget_vote_boost(3) is True
    assert cog._vote_boosts == {}
    assert cog.forget_vote_boost(3) is False  # no row, no error


async def test_a_sweep_cannot_grant_xp_early_in_a_long_cooldown_guild(
    fake_pool, monkeypatch
):
    """REGRESSION: the debounce map is shared by every guild the bot is in, so
    an entry seated under the INSTANCE default (60s) is what the sweep judges,
    no matter what window the guild actually configured. A guild on a 300s
    cooldown therefore had its still-cooling key evicted by a sweep tripped by
    unrelated traffic, and the very next message granted XP again roughly four
    minutes early. The hot path now names the guild window on touch as well as
    on the check, so the entry is judged by the window that governs it."""
    clock = {"t": 0.0}
    monkeypatch.setattr(
        cooldowns_module, "time", types.SimpleNamespace(monotonic=lambda: clock["t"])
    )

    cog = Leveling(_make_bot(fake_pool))
    # sweep_at=1 so the unrelated traffic below trips the sweep immediately.
    cog._cooldowns = Cooldowns(leveling.DEFAULT_COOLDOWN_SECONDS, sweep_at=1)
    _enable(cog, 1, xp_min=10, xp_max=10, cooldown_seconds=300)

    await cog.on_message(_FakeMessage(content="hi", guild_id=1, author_id=2))
    assert len(_fetchval_calls(fake_pool)) == 1

    # Unrelated traffic 70s later: past the 60s default, well inside the 300s
    # this guild configured. Two touches trip the sweep past sweep_at=1.
    clock["t"] = 70.0
    cog._cooldowns.touch(("other", 1))
    cog._cooldowns.touch(("other", 2))

    assert cog._cooldowns.is_active((1, 2), seconds=300) is True
    await cog.on_message(_FakeMessage(content="again", guild_id=1, author_id=2))
    assert len(_fetchval_calls(fake_pool)) == 1  # still refused, no second grant
