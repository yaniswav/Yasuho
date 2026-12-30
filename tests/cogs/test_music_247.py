"""Tests for 24/7 music (Yasuho+ M4b, .claude/plans/monetisation/4-plan-retenu.md).

Two layers:

* ``cogs/music/always_on.py`` - the stored cache and the disconnect
  classifier - is pure/async-only and tested directly, no Discord objects.
* ``cogs/music/music.py``'s wiring (the idle sweeper, the empty-channel
  auto-leave, the restore/reconnect rejoin, the command group, the
  ``player_disconnect``/``guild_remove`` listeners) is tested against a
  ``Music`` instance built with ``object.__new__`` - the same "stand-in
  subclass, skip the real __init__" approach ``tests/cogs/
  test_music_playlists_premium.py`` and ``tests/cogs/
  test_rooms_hub_lifecycle.py`` already use, so the real ``_idle_check``
  tick, the real ``_restore_one`` empty-channel gate, and the real command
  callbacks run - not a reimplementation of them.

Every guard below carries a NEGATIVE CONTROL: the same setup with the one
condition under test flipped, proving the guard is guild/condition-specific
rather than a vacuous always-skip (see the project's own "a guard with no
negative control is unproven" rule).
"""

from __future__ import annotations

import asyncio
import time
import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import discord
import pytest
import sonolink

import cogs.music.music as music_mod
from cogs.music import always_on as ao
from cogs.music import failures, lyrics, stage, voteskip
from cogs.music.player import Player
from tools import premium, settings
from tools.quotas import QuotaRegistry

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Shared fakes
# ---------------------------------------------------------------------------


class _StubLimits:
    def __init__(self, music_247):
        self.music_247 = music_247


class _StubPremium:
    """``bot.premium``-shaped stub: one ``music_247`` verdict for every guild
    unless overridden per guild id."""

    def __init__(self, music_247=False, *, per_guild=None):
        self._default = music_247
        self._per_guild = per_guild or {}

    def for_guild(self, guild_id):
        return _StubLimits(self._per_guild.get(guild_id, self._default))


class _FakeMember:
    def __init__(self, member_id, *, bot=False, guild=None):
        self.id = member_id
        self.bot = bot
        self.guild = guild


class _FakeChannel(types.SimpleNamespace):
    """A plain stand-in channel - good enough for everything that only reads
    ``.guild``/``.members``/``.id`` and never needs a real discord.py
    isinstance check (the idle sweeper and the voice-state listener)."""

    def __init__(self, **kwargs):
        kwargs.setdefault("id", 10)
        super().__init__(**kwargs)


class _Deleting:
    """Real-discord-type base for tests that DO need isinstance to pass
    (``_restore_one``, ``_bare_join_247``) - same pattern as
    tests/cogs/test_rooms_hub_lifecycle.py's ``_Voice``: subclass the real
    discord.py channel type but skip its ``__init__`` entirely."""

    def __init__(self, channel_id, *, guild=None, members=()):
        self.id = channel_id
        self.name = "voice"
        self.guild = guild
        self._members = list(members)


class _RealVoiceChannel(_Deleting, discord.VoiceChannel):
    # discord.py's own ``members`` is a read-only property derived from the
    # guild's voice states; we have no real guild, so it is overridden here
    # to read the plain list ``_Deleting.__init__`` stored instead.
    @property
    def members(self):
        return self._members


class _FakeGuild:
    def __init__(self, guild_id, *, channels=None, voice_client=None):
        self.id = guild_id
        self._channels = channels or {}
        self.voice_client = voice_client

    def get_channel(self, channel_id):
        return self._channels.get(channel_id)

    def get_member(self, member_id):
        return None


class _FakePlayer(Player):
    """Duck-typed stand-in satisfying ``isinstance(x, Player)`` - deliberately
    skips ``Player.__init__``/sonolink's own (a real voice/node connection),
    since every test here only needs the attributes the code under test
    actually reads."""

    leaving = None

    def __init__(self, *, channel, current=None, paused=False, queued=()):
        # ``paused``/``current``/``queue`` are READ-ONLY properties on the
        # real sonolink Player (current and queue both derive from
        # ``self._queue``) - write their backing attributes instead.
        self._paused = paused
        self._queue = types.SimpleNamespace(
            tracks=list(queued), current_track=current,
            _history=types.SimpleNamespace(enabled=True),
        )
        self.channel = channel
        self.home = channel
        self.stage = stage.StageEntry(self)
        self.controller = None
        self.idle_since = None
        self.no_listener_since = None
        self.dj = None
        self.volumes = []
        self._autoplay_handler = types.SimpleNamespace(
            _settings=types.SimpleNamespace(mode=sonolink.AutoPlayMode.DISABLED)
        )
        self.disconnect_calls = 0
        self.pause_calls = 0
        self.resume_calls = 0

    async def set_volume(self, value):
        self.volumes.append(value)

    async def disconnect(self, *, force=False):
        self.disconnect_calls += 1

    async def pause(self):
        self.pause_calls += 1
        self._paused = True

    async def resume(self):
        self.resume_calls += 1
        self._paused = False


class _FakeBot:
    def __init__(self, *, pool, premium_resolver, guilds=None):
        self.db_pool = pool
        self.premium = premium_resolver
        self._guilds = guilds or {}
        self.sl_client = types.SimpleNamespace(
            decode_tracks=self._decode_tracks
        )
        self.decode_calls = 0

    async def _decode_tracks(self, *args):
        self.decode_calls += 1
        return [None]  # "could not decode" -> caller clears and returns

    def get_guild(self, guild_id):
        return self._guilds.get(guild_id)


def _make_cog(bot):
    """A ``Music`` instance with every collaborator ``__init__`` sets, minus
    starting the real background loop (``_idle_check.start()``) - tests call
    ``Music._idle_check.coro(cog)`` directly instead, the listener equivalent
    of this suite's ``.callback(cog, ctx, ...)`` command pattern."""
    cog = object.__new__(music_mod.Music)
    cog.bot = bot
    cog._restored = False
    cog._controllers = {}
    cog._controller_locks = {}
    cog.quotas = QuotaRegistry()
    cog.lyrics_sessions = lyrics.LyricsSessions(cog.quotas.synced_lyrics)
    cog.skip_votes = voteskip.SkipVotes()
    cog.track_failures = failures.TrackFailureBursts()
    cog._last_quota_log = time.monotonic()
    cog.always_on = ao.AlwaysOnStore()
    cog._reconnect_rejoin_running = False
    cog._pending_watches = music_mod.vibes.PendingVoiceWatches()
    return cog


@pytest.fixture
def cog(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    return _make_cog(bot)


# ---------------------------------------------------------------------------
# always_on.AlwaysOnStore - the cache
# ---------------------------------------------------------------------------


async def test_ensure_loaded_populates_cache_from_rows(fake_pool):
    fake_pool.fetch_return = [
        {"guild_id": 1, "channel_id": 10, "enabled_at": datetime(2026, 1, 1, tzinfo=UTC)},
        {"guild_id": 2, "channel_id": 20, "enabled_at": datetime(2026, 1, 2, tzinfo=UTC)},
    ]
    store = ao.AlwaysOnStore()
    await store.ensure_loaded(fake_pool)
    assert store.is_enabled(1) and store.is_enabled(2)
    assert store.channel_id(1) == 10
    assert store.channel_id(2) == 20
    assert store.ordered_guild_ids() == [1, 2]


async def test_ensure_loaded_is_one_shot(fake_pool):
    fake_pool.fetch_return = [
        {"guild_id": 1, "channel_id": 10, "enabled_at": datetime(2026, 1, 1, tzinfo=UTC)}
    ]
    store = ao.AlwaysOnStore()
    await store.ensure_loaded(fake_pool)
    fetch_calls_before = sum(1 for c in fake_pool.calls if c[0] == "fetch")
    await store.ensure_loaded(fake_pool)
    fetch_calls_after = sum(1 for c in fake_pool.calls if c[0] == "fetch")
    assert fetch_calls_before == fetch_calls_after == 1


def test_unconfigured_guild_reads_as_off():
    store = ao.AlwaysOnStore()
    assert not store.is_enabled(999)
    assert store.channel_id(999) is None
    assert not store.is_suspended(999)


async def test_enable_writes_db_and_updates_cache(fake_pool):
    store = ao.AlwaysOnStore()
    await store.enable(fake_pool, 1, 10)
    assert store.is_enabled(1)
    assert store.channel_id(1) == 10
    method, query, args = fake_pool.calls[-1]
    assert method == "execute"
    assert "music_247" in query
    assert args == (1, 10)


async def test_disable_deletes_db_and_evicts_cache(fake_pool):
    store = ao.AlwaysOnStore()
    await store.enable(fake_pool, 1, 10)
    await store.disable(fake_pool, 1)
    assert not store.is_enabled(1)
    method, query, _args = fake_pool.calls[-1]
    assert method == "execute"
    assert "DELETE" in query and "music_247" in query


def test_suspend_is_a_noop_for_an_unconfigured_guild():
    store = ao.AlwaysOnStore()
    assert store.suspend(1) is False
    assert not store.is_suspended(1)


async def test_suspend_and_lift_on_a_configured_guild(fake_pool):
    store = ao.AlwaysOnStore()
    await store.enable(fake_pool, 1, 10)
    assert store.suspend(1) is True
    assert store.is_suspended(1)
    store.lift_suspend(1)
    assert not store.is_suspended(1)


def test_lift_suspend_on_a_never_suspended_guild_is_a_noop():
    store = ao.AlwaysOnStore()
    store.lift_suspend(1)  # must not raise
    assert not store.is_suspended(1)


async def test_evict_drops_cache_with_no_db_write(fake_pool):
    store = ao.AlwaysOnStore()
    await store.enable(fake_pool, 1, 10)
    calls_before = len(fake_pool.calls)
    store.evict(1)
    assert not store.is_enabled(1)
    assert len(fake_pool.calls) == calls_before  # no new DB call


async def test_ordered_guild_ids_is_oldest_enabled_first(fake_pool):
    store = ao.AlwaysOnStore()
    await store.enable(fake_pool, 2, 20)
    await store.enable(fake_pool, 1, 10)
    # 2 was enabled before 1 in THIS process, so it stays first.
    assert store.ordered_guild_ids() == [2, 1]


# ---------------------------------------------------------------------------
# always_on.count_active_sessions
# ---------------------------------------------------------------------------


def _guild_channel_pair(guild_id, channel_id=1):
    guild = types.SimpleNamespace(id=guild_id)
    channel = _FakeChannel(guild=guild, id=channel_id)
    return guild, channel


async def test_count_active_sessions_counts_enabled_connected_guilds(fake_pool):
    store = ao.AlwaysOnStore()
    await store.enable(fake_pool, 1, 10)
    await store.enable(fake_pool, 2, 20)
    _, chan1 = _guild_channel_pair(1)
    _, chan2 = _guild_channel_pair(2)
    bot = types.SimpleNamespace(
        voice_clients=[_FakePlayer(channel=chan1), _FakePlayer(channel=chan2)]
    )
    assert ao.count_active_sessions(bot, store) == 2


async def test_count_active_sessions_excludes_a_suspended_guild(fake_pool):
    # NEGATIVE CONTROL for the count above: suspending one of the two
    # connected, enabled guilds must drop the count by exactly one - proving
    # the function actually reads suspension, not just "is enabled".
    store = ao.AlwaysOnStore()
    await store.enable(fake_pool, 1, 10)
    await store.enable(fake_pool, 2, 20)
    store.suspend(2)
    _, chan1 = _guild_channel_pair(1)
    _, chan2 = _guild_channel_pair(2)
    bot = types.SimpleNamespace(
        voice_clients=[_FakePlayer(channel=chan1), _FakePlayer(channel=chan2)]
    )
    assert ao.count_active_sessions(bot, store) == 1


async def test_count_active_sessions_ignores_a_non_247_player(fake_pool):
    store = ao.AlwaysOnStore()
    await store.enable(fake_pool, 1, 10)
    _, chan1 = _guild_channel_pair(1)
    _, chan2 = _guild_channel_pair(2)  # never enabled
    bot = types.SimpleNamespace(
        voice_clients=[_FakePlayer(channel=chan1), _FakePlayer(channel=chan2)]
    )
    assert ao.count_active_sessions(bot, store) == 1


# ---------------------------------------------------------------------------
# always_on.classify_player_disconnect
# ---------------------------------------------------------------------------


def _event(trigger, extra_data=None):
    return types.SimpleNamespace(trigger=trigger, extra_data=extra_data)


def test_classify_manual_is_own():
    event = _event(sonolink.DisconnectTriggerType.MANUAL)
    assert ao.classify_player_disconnect(event) == ao.OWN


def test_classify_error_with_close_code_is_external():
    ws_closed = types.SimpleNamespace(code=4014, reason="disconnected", by_remote=True)
    event = _event(sonolink.DisconnectTriggerType.ERROR, ws_closed)
    assert ao.classify_player_disconnect(event) == ao.EXTERNAL


def test_classify_error_with_an_exception_is_node_not_external():
    # NEGATIVE CONTROL: same ERROR trigger as the test above, but extra_data
    # has no `.code` - proving the EXTERNAL verdict depends on that attribute,
    # not on the trigger alone.
    event = _event(sonolink.DisconnectTriggerType.ERROR, TimeoutError("no session"))
    assert ao.classify_player_disconnect(event) == ao.NODE


def test_classify_unknown_trigger_is_unknown():
    event = _event(sonolink.DisconnectTriggerType.INACTIVITY)
    assert ao.classify_player_disconnect(event) == ao.UNKNOWN


# ---------------------------------------------------------------------------
# Music._is_247_active
# ---------------------------------------------------------------------------


async def test_is_247_active_true_when_enabled_entitled_not_suspended(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    assert c._is_247_active(1) is True


async def test_is_247_active_false_when_not_enabled(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    assert c._is_247_active(1) is False  # never enabled


async def test_is_247_active_false_when_not_entitled(fake_pool):
    # NEGATIVE CONTROL: configured but the subscription lapsed - "no job"
    # expiry rule (the plan): the setting is kept, but it reads as inactive.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    assert c._is_247_active(1) is False


async def test_is_247_active_false_when_suspended(fake_pool):
    # NEGATIVE CONTROL: configured AND entitled, but suspended - the
    # mechanism that stops an auto-rejoin loop after an external disconnect.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    c.always_on.suspend(1)
    assert c._is_247_active(1) is False


def test_is_247_active_false_for_none_guild_id():
    bot = _FakeBot(pool=None, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    assert c._is_247_active(None) is False


# ---------------------------------------------------------------------------
# The idle sweeper (_idle_check) skips a 24/7-active guild
# ---------------------------------------------------------------------------


async def test_idle_sweep_skips_a_247_active_guild(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)

    guild = types.SimpleNamespace(id=1)
    channel = _FakeChannel(guild=guild, members=[_FakeMember(1, bot=True)])  # empty of humans
    player = _FakePlayer(channel=channel)
    # Idle long past IDLE_TIMEOUT - without the 24/7 guard this would teardown.
    player.idle_since = time.monotonic() - music_mod.IDLE_TIMEOUT - 1
    bot.voice_clients = [player]

    await music_mod.Music._idle_check.coro(c)

    assert player.disconnect_calls == 0
    assert player.idle_since is None  # reset, not frozen


async def test_idle_sweep_still_disconnects_a_non_247_guild(fake_pool):
    # NEGATIVE CONTROL for the test above: same idle setup, 24/7 NOT active -
    # proves the skip is guild-specific, not a vacuous "never teardown".
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)

    guild = types.SimpleNamespace(id=1)
    channel = _FakeChannel(guild=guild, members=[_FakeMember(1, bot=True)])
    player = _FakePlayer(channel=channel)
    player.idle_since = time.monotonic() - music_mod.IDLE_TIMEOUT - 1
    bot.voice_clients = [player]

    await music_mod.Music._idle_check.coro(c)

    assert player.disconnect_calls == 1


async def test_idle_sweep_resumes_normal_timeout_after_expiry(fake_pool):
    # The exact M4b expiry story: while 24/7 is active every tick keeps
    # resetting idle_since to None (see the test above), so the moment
    # entitlement lapses, idle_since is None - not a stale clock - and this
    # tick starts a FRESH IDLE_TIMEOUT countdown rather than disconnecting
    # instantly off a clock that had actually been running underneath.
    stub = _StubPremium(True)
    bot = _FakeBot(pool=fake_pool, premium_resolver=stub)
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)

    guild = types.SimpleNamespace(id=1)
    channel = _FakeChannel(guild=guild, members=[_FakeMember(1, bot=True)])
    player = _FakePlayer(channel=channel)
    player.idle_since = None  # continuously reset while 24/7 was active
    bot.voice_clients = [player]

    stub._default = False  # entitlement lapses
    await music_mod.Music._idle_check.coro(c)
    assert player.disconnect_calls == 0  # not disconnected instantly
    assert player.idle_since is not None  # the fresh clock started

    # A second tick, IDLE_TIMEOUT later with entitlement still lapsed, now
    # disconnects exactly like a normal (never-247) idle guild would.
    player.idle_since = time.monotonic() - music_mod.IDLE_TIMEOUT - 1
    await music_mod.Music._idle_check.coro(c)
    assert player.disconnect_calls == 1


# ---------------------------------------------------------------------------
# The idle sweeper's 24/7 resource guard: pause a player nobody can hear
# (_apply_no_listener_stop)
# ---------------------------------------------------------------------------


async def _noop_snapshot(*_args, **_kwargs):
    """Stand-in for ``Music._snapshot`` - these tests are about the pause
    decision, not the persisted-state write it would otherwise attempt
    against a track stub that only models what the pause check itself reads."""
    return None


class _StubController:
    def __init__(self):
        self.rerender_calls = 0

    async def _rerender(self):
        self.rerender_calls += 1

    async def refresh_progress(self):
        # Also walked by the same tick's refresh_progress_bars (the player
        # is "current is not None", so it is collected into that batch too) -
        # a no-op here keeps this test about the pause decision only.
        return False


def _playing_247_setup(fake_pool, *, members, no_listener_since):
    """A 24/7-active guild 1 whose player has a track CURRENTLY PLAYING."""
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    c._snapshot = _noop_snapshot
    guild = types.SimpleNamespace(id=1)
    channel = _FakeChannel(guild=guild, members=members)
    player = _FakePlayer(channel=channel, current=types.SimpleNamespace(title="T"))
    player.no_listener_since = no_listener_since
    bot.voice_clients = [player]
    return c, player


async def test_no_listener_stop_pauses_past_the_threshold(fake_pool, caplog):
    c, player = _playing_247_setup(
        fake_pool,
        members=[_FakeMember(1, bot=True)],  # empty of humans
        no_listener_since=time.monotonic() - music_mod.NO_LISTENER_STOP_SECONDS - 1,
    )
    await c.always_on.enable(fake_pool, 1, 10)
    controller = _StubController()
    player.controller = controller

    with caplog.at_level("INFO"):
        await music_mod.Music._idle_check.coro(c)

    assert player.pause_calls == 1
    assert player.paused is True
    assert player.disconnect_calls == 0  # paused, NOT disconnected - still connected
    assert player.no_listener_since is None  # consumed, not left stale
    assert controller.rerender_calls == 1  # one quiet edit, no new message
    assert (
        "MUSIC-247-IDLE-STOP guild=1 after={0}s".format(
            music_mod.NO_LISTENER_STOP_SECONDS
        )
        in caplog.text
    )


async def test_no_listener_stop_leaves_a_fresh_absence_untouched(fake_pool):
    # Under the threshold: the clock keeps running, nothing happens yet.
    c, player = _playing_247_setup(
        fake_pool,
        members=[_FakeMember(1, bot=True)],
        no_listener_since=time.monotonic() - 10,
    )
    await c.always_on.enable(fake_pool, 1, 10)
    started_at = player.no_listener_since

    await music_mod.Music._idle_check.coro(c)

    assert player.pause_calls == 0
    assert player.paused is False
    assert player.no_listener_since == started_at  # unchanged, still ticking


async def test_no_listener_stop_resets_the_clock_when_a_human_is_present(fake_pool):
    # NEGATIVE CONTROL: the exact same stale clock as the first test, but a
    # human is in the room - proving the guard is about presence, not just
    # "enough time has passed".
    c, player = _playing_247_setup(
        fake_pool,
        members=[_FakeMember(1, bot=False)],  # a human
        no_listener_since=time.monotonic() - music_mod.NO_LISTENER_STOP_SECONDS - 1,
    )
    await c.always_on.enable(fake_pool, 1, 10)

    await music_mod.Music._idle_check.coro(c)

    assert player.pause_calls == 0
    assert player.paused is False
    assert player.no_listener_since is None  # reset, a fresh window next time


async def test_no_listener_stop_never_auto_resumes_when_a_human_returns(fake_pool):
    # A player this guard already paused, now with a human back in the room:
    # nothing in this codepath ever calls resume() - the human has to press
    # the controller's own Resume button themselves.
    c, player = _playing_247_setup(
        fake_pool,
        members=[_FakeMember(1, bot=False)],  # a human, back already
        no_listener_since=None,
    )
    await c.always_on.enable(fake_pool, 1, 10)
    player._paused = True  # this is what the earlier auto-pause left behind

    await music_mod.Music._idle_check.coro(c)

    assert player.resume_calls == 0
    assert player.paused is True  # still paused - no surprise audio


async def test_no_listener_stop_skips_a_player_with_nothing_playing(fake_pool):
    # NEGATIVE CONTROL: nothing current to stream - there is nothing to pause,
    # so the guard must not touch it even past the threshold.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    guild = types.SimpleNamespace(id=1)
    channel = _FakeChannel(guild=guild, members=[_FakeMember(1, bot=True)])
    player = _FakePlayer(channel=channel, current=None)
    player.no_listener_since = time.monotonic() - music_mod.NO_LISTENER_STOP_SECONDS - 1
    bot.voice_clients = [player]

    await music_mod.Music._idle_check.coro(c)

    assert player.pause_calls == 0
    assert player.no_listener_since is None


async def test_no_listener_stop_skips_an_already_paused_player(fake_pool):
    # NEGATIVE CONTROL: already paused (by a human, or by a previous tick of
    # this very guard) - nothing left to pause, and no re-log.
    c, player = _playing_247_setup(
        fake_pool,
        members=[_FakeMember(1, bot=True)],
        no_listener_since=time.monotonic() - music_mod.NO_LISTENER_STOP_SECONDS - 1,
    )
    player._paused = True
    await c.always_on.enable(fake_pool, 1, 10)

    await music_mod.Music._idle_check.coro(c)

    assert player.pause_calls == 0
    assert player.no_listener_since is None


async def test_no_listener_stop_never_runs_for_a_non_247_guild(fake_pool):
    # NEGATIVE CONTROL for the whole feature: the free-guild path is
    # untouched - a non-247 guild never even reaches _apply_no_listener_stop,
    # it falls straight through to the existing idle/empty-channel teardown.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)
    c._snapshot = _noop_snapshot
    guild = types.SimpleNamespace(id=1)
    channel = _FakeChannel(guild=guild, members=[_FakeMember(1, bot=True)])
    player = _FakePlayer(channel=channel, current=types.SimpleNamespace(title="T"))
    player.no_listener_since = time.monotonic() - music_mod.NO_LISTENER_STOP_SECONDS - 1
    bot.voice_clients = [player]

    await music_mod.Music._idle_check.coro(c)

    assert player.pause_calls == 0  # the pause guard never ran for this guild


# ---------------------------------------------------------------------------
# The empty-channel auto-leave (on_voice_state_update) skips a 24/7 guild
# ---------------------------------------------------------------------------


async def test_empty_channel_autoleave_skips_247_active_guild(fake_pool, monkeypatch):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)

    guild = _FakeGuild(1)
    bot_member = _FakeMember(99, bot=True)
    channel = _FakeChannel(guild=guild, members=[bot_member])
    player = _FakePlayer(channel=channel)
    guild.voice_client = player
    bot.user = bot_member

    async def _boom(*_a, **_kw):
        raise AssertionError("asyncio.sleep must not be reached for a 24/7 guild")

    monkeypatch.setattr(music_mod.asyncio, "sleep", _boom)

    leaving = _FakeMember(5, bot=False, guild=guild)
    before = types.SimpleNamespace(channel=channel)
    after = types.SimpleNamespace(channel=None)
    await c.on_voice_state_update(leaving, before, after)

    assert player.disconnect_calls == 0


async def test_empty_channel_autoleave_still_fires_for_a_non_247_guild(
    fake_pool, monkeypatch
):
    # NEGATIVE CONTROL: identical setup, 24/7 not configured - the sleep IS
    # reached (sped up here) and the normal auto-leave still runs.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)

    guild = _FakeGuild(1)
    bot_member = _FakeMember(99, bot=True)
    channel = _FakeChannel(guild=guild, members=[bot_member])
    player = _FakePlayer(channel=channel)
    guild.voice_client = player
    bot.user = bot_member

    slept = []

    async def _fast_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(music_mod.asyncio, "sleep", _fast_sleep)

    leaving = _FakeMember(5, bot=False, guild=guild)
    before = types.SimpleNamespace(channel=channel)
    after = types.SimpleNamespace(channel=None)
    await c.on_voice_state_update(leaving, before, after)

    assert slept == [music_mod.EMPTY_ROOM_SECONDS]
    assert player.disconnect_calls == 1


async def test_every_time_the_room_empties_the_wait_starts_again(
    fake_pool, monkeypatch
):
    c, guild, channel, player = await _dj_role_session(fake_pool, always_on=False)
    listener, passer_by = _FakeMember(5, guild=guild), _FakeMember(6, guild=guild)
    elsewhere = _FakeChannel(id=11, guild=guild, members=[])
    channel.members.append(listener)
    waits = []

    async def sleep(_seconds):
        waits.append(asyncio.get_running_loop().create_future())
        await waits[-1]

    monkeypatch.setattr(music_mod.asyncio, "sleep", sleep)

    async def walks(*args):
        task = asyncio.create_task(_walks(c, *args))
        for _turn in range(5):
            await asyncio.wait([task], timeout=0)
        return task

    first = await walks(listener, channel, None)
    await walks(passer_by, None, elsewhere)  # does not add a wait of its own
    assert len(waits) == 1
    await walks(listener, None, channel)
    second = await walks(listener, channel, None)
    waits[0].set_result(None)
    await first
    assert player.disconnect_calls == 0  # back in between: the first wait is void
    waits[1].set_result(None)
    await second
    assert player.disconnect_calls == 1
    settings.invalidate_guild(1)


async def test_24_7_turned_on_during_the_wait_keeps_her_there(fake_pool, monkeypatch):
    c, guild, channel, player = await _dj_role_session(fake_pool, always_on=False)
    listener = _FakeMember(5, guild=guild)
    channel.members.append(listener)

    async def sleep(_seconds):
        await c.always_on.enable(fake_pool, 1, 10)

    monkeypatch.setattr(music_mod.asyncio, "sleep", sleep)
    await _walks(c, listener, channel, None)
    assert player.disconnect_calls == 0
    settings.invalidate_guild(1)


# ---------------------------------------------------------------------------
# The DJ role and a session whose DJ walked out (on_voice_state_update)
# ---------------------------------------------------------------------------


async def _dj_role_session(fake_pool, *, always_on):
    """A server with a DJ role nobody here has, and the bot alone in its room."""
    fake_pool.fetchval_return = '{"music_dj_role": 111}'
    settings.invalidate_guild(1)
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    if always_on:
        await c.always_on.enable(fake_pool, 1, 10)
    guild = _FakeGuild(1)
    guild.unavailable = False
    guild.get_role = lambda role_id: types.SimpleNamespace(id=role_id)
    bot.user = _FakeMember(99, bot=True)
    channel = _FakeChannel(guild=guild, members=[bot.user])
    player = _FakePlayer(channel=channel)
    guild.voice_client = player
    return c, guild, channel, player


async def _walks(c, member, before, after):
    """``member`` goes from one room to another, None being out of voice."""
    if before is not None and member in before.members:
        before.members.remove(member)
    if after is not None:
        after.members.append(member)
    await c.on_voice_state_update(
        member,
        types.SimpleNamespace(channel=before),
        types.SimpleNamespace(channel=after),
    )


@pytest.mark.parametrize("always_on", [False, True])
async def test_a_starter_who_comes_back_can_still_pause(
    fake_pool, monkeypatch, always_on
):
    """The server set a DJ role the starter does not have. Alone, they leave (which
    clears the DJ) and come back before the bot leaves, which it never does under
    24/7. They are the DJ again: nobody came in the meantime."""
    c, guild, channel, player = await _dj_role_session(fake_pool, always_on=always_on)
    starter = _FakeMember(5, guild=guild)
    player.dj = starter
    inside = types.SimpleNamespace(channel=channel)
    outside = types.SimpleNamespace(channel=None)

    async def _comes_back(_seconds):
        channel.members.append(starter)

    monkeypatch.setattr(music_mod.asyncio, "sleep", _comes_back)
    await c.on_voice_state_update(starter, inside, outside)
    if always_on:  # no grace period to come back in
        channel.members.append(starter)
    await c.on_voice_state_update(starter, outside, inside)

    assert player.disconnect_calls == 0
    assert player.dj is starter
    assert await c._can_control(player, starter) is True
    settings.invalidate_guild(1)


async def test_controls_opened_to_a_listener_stay_open_when_the_dj_returns(fake_pool):
    c, guild, channel, player = await _dj_role_session(fake_pool, always_on=False)
    starter, visitor = _FakeMember(5, guild=guild), _FakeMember(6, guild=guild)
    player.absent_dj_id = starter.id  # left the room empty, then the visitor came
    channel.members.append(visitor)
    await _walks(c, starter, None, channel)
    assert player.dj is None
    assert await c._can_control(player, visitor) is True
    settings.invalidate_guild(1)


async def test_only_the_dj_who_left_an_empty_247_room_gets_it_back(fake_pool):
    c, guild, channel, player = await _dj_role_session(fake_pool, always_on=True)
    other_room = _FakeChannel(id=11, guild=guild, members=[])
    starter, visitor = _FakeMember(5, guild=guild), _FakeMember(6, guild=guild)
    channel.members.append(starter)
    player.dj = starter

    await _walks(c, starter, channel, other_room)
    await _walks(c, visitor, None, channel)
    assert player.dj is None
    assert await c._can_control(player, visitor) is False

    await _walks(c, starter, other_room, None)
    await _walks(c, starter, None, other_room)  # voice, but not the bot's room
    assert player.dj is None

    await _walks(c, starter, other_room, channel)
    assert player.dj is starter
    assert await c._can_control(player, visitor) is False
    settings.invalidate_guild(1)


@pytest.mark.parametrize(
    ("always_on", "dj_role"), [(False, True), (False, False), (True, False)]
)
async def test_a_returning_dj_does_not_take_open_controls_from_the_room(
    fake_pool, always_on, dj_role
):
    c, guild, channel, player = await _dj_role_session(fake_pool, always_on=always_on)
    if not dj_role:
        fake_pool.fetchval_return = "{}"
        settings.invalidate_guild(1)
    starter, visitor = _FakeMember(5, guild=guild), _FakeMember(6, guild=guild)
    player.absent_dj_id = starter.id  # left the room empty, then the visitor came
    channel.members.append(visitor)
    assert await c._can_control(player, visitor) is True

    await _walks(c, starter, None, channel)

    assert await c._can_control(player, visitor) is True
    assert await c._can_control(player, starter) is True
    settings.invalidate_guild(1)


async def test_a_dj_whose_role_was_taken_over_does_not_get_it_back(fake_pool):
    c, guild, channel, player = await _dj_role_session(fake_pool, always_on=True)
    starter, heir = _FakeMember(5, guild=guild), _FakeMember(6, guild=guild)
    channel.members += [starter, heir]
    player.dj = starter

    await _walks(c, starter, channel, None)
    await _walks(c, starter, None, channel)
    assert player.dj is heir

    await _walks(c, starter, channel, None)
    await _walks(c, heir, channel, None)  # the last DJ is now the heir
    await _walks(c, starter, None, channel)
    assert player.dj is None
    settings.invalidate_guild(1)


async def test_a_247_session_nobody_started_gives_no_one_the_controls(fake_pool):
    c, guild, channel, player = await _dj_role_session(fake_pool, always_on=True)
    listener = _FakeMember(5, guild=guild)

    for _ in range(2):
        await _walks(c, listener, None, channel)
        assert player.dj is None
        assert await c._can_control(player, listener) is False
        await _walks(c, listener, channel, None)
    settings.invalidate_guild(1)


# ---------------------------------------------------------------------------
# _restore_one's empty-channel exception for 24/7
# ---------------------------------------------------------------------------


def _restore_row(guild_id, channel_id):
    return {
        "guild_id": guild_id,
        "voice_channel_id": channel_id,
        "home_channel_id": None,
        "dj_id": None,
        "volume": 100,
        "loop_mode": 0,
        "position_ms": 0,
        "paused": False,
        "current_track": "ENCODED",
        "queue": [],
        "controller_message_id": None,
        "autoplay": True,
        "radio_genre": None,
        "effect": None,
    }


async def test_restore_one_proceeds_for_an_empty_channel_when_247_active(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)

    channel = _RealVoiceChannel(10, members=[_FakeMember(1, bot=True)])
    guild = _FakeGuild(1, channels={10: channel})
    channel.guild = guild
    bot._guilds = {1: guild}

    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = _restore_row(1, 10)
    row["updated_at"] = now

    await c._restore_one(row, now)

    assert bot.decode_calls == 1  # reached decode_tracks - gate did NOT block


async def test_restore_one_clears_an_empty_channel_when_not_247(fake_pool):
    # NEGATIVE CONTROL: same empty channel, 24/7 not configured - today's
    # behaviour (do not rejoin an empty room) is unchanged.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)

    channel = _RealVoiceChannel(10, members=[_FakeMember(1, bot=True)])
    guild = _FakeGuild(1, channels={10: channel})
    channel.guild = guild
    bot._guilds = {1: guild}

    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = _restore_row(1, 10)
    row["updated_at"] = now

    await c._restore_one(row, now)

    assert bot.decode_calls == 0  # blocked at the empty-channel gate


# ---------------------------------------------------------------------------
# _restore_one starts an empty-channel 24/7 restore PAUSED (never blasts
# audio to nobody right after a restart)
# ---------------------------------------------------------------------------


class _RestoreQueue:
    def __init__(self):
        self._items = []
        self.mode = None
        self.current_track = None

    @property
    def tracks(self):
        return list(self._items)

    @property
    def autoplay_tracks(self):
        return []

    def put(self, item):
        if isinstance(item, list):
            self._items.extend(item)
        else:
            self._items.append(item)


class _RestorePlayer(Player):
    """Enough of a Player to drive ``_restore_one``'s ``play()`` call with no
    node or gateway connection - ``autoplay``/``controller`` are redeclared as
    plain class attributes to shadow the real sonolink descriptors, mirroring
    ``tests/cogs/test_music_queue_cap.py``'s own ``_RestorePlayer``."""

    autoplay = None
    controller = None

    def __init__(self, *, channel):
        self.channel = channel
        self.home = None
        self.dj = None
        self.radio_genre = None
        self.played_ids = types.SimpleNamespace(add=lambda *a, **k: None)
        self._queue = _RestoreQueue()
        self.play_calls = []

    @property
    def queue(self):
        return self._queue

    @property
    def current(self):
        return self._queue.current_track

    async def play(self, track, **kwargs):
        self.play_calls.append((track, kwargs))
        self._queue.current_track = track


class _RestoreTrack:
    def __init__(self, encoded):
        self.encoded = encoded
        self.length = 100000
        self.title = "Track"
        self.author = "Artist"


class _DecodingBot(_FakeBot):
    """A ``_FakeBot`` whose ``decode_tracks`` hands back real (fake) tracks
    instead of ``[None]``, so ``_restore_one`` runs all the way to
    ``player.play()`` instead of stopping at the "could not decode" gate."""

    async def _decode_tracks(self, *args):
        self.decode_calls += 1
        return [_RestoreTrack(a) for a in args]


async def _no_sponsorblock(*_args, **_kwargs):
    return False


def _restore_cog_for_play(fake_pool, monkeypatch, *, members):
    """A cog + already-connected player ready to run ``_restore_one`` all the
    way through, for guild 1's channel 10 with the given voice members."""
    monkeypatch.setattr(
        music_mod.guild_config, "sponsorblock_enabled", _no_sponsorblock
    )
    bot = _DecodingBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)

    async def _send_controller(player, *, dedupe=False):
        pass

    c._send_controller = _send_controller

    channel = _RealVoiceChannel(10, members=members)
    player = _RestorePlayer(channel=channel)
    guild = _FakeGuild(1, channels={10: channel}, voice_client=player)
    channel.guild = guild
    bot._guilds = {1: guild}
    return c, player


@pytest.mark.parametrize(
    ("dj_id", "on_247", "home_id", "provisional"),
    [
        (None, True, 10, True),  # a 24/7 session nobody started
        (5, True, 10, False),  # a member started this one, there
        (None, False, 10, False),
        (5, True, None, True),  # the saved channel is gone: voice fallback
    ],
)
async def test_restore_does_not_pin_a_home_nobody_chose(
    fake_pool, monkeypatch, dj_id, on_247, home_id, provisional
):
    c, player = _restore_cog_for_play(
        fake_pool, monkeypatch, members=[_FakeMember(5)]
    )
    if on_247:
        await c.always_on.enable(fake_pool, 1, 10)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = {
        **_restore_row(1, 10),
        "updated_at": now,
        "dj_id": dj_id,
        "home_channel_id": home_id,
    }

    await c._restore_one(row, now)

    assert player.home is player.channel
    assert player.home_provisional is provisional


async def test_restore_one_forces_paused_when_the_channel_is_empty(
    fake_pool, monkeypatch
):
    c, player = _restore_cog_for_play(
        fake_pool, monkeypatch, members=[_FakeMember(1, bot=True)]
    )
    await c.always_on.enable(fake_pool, 1, 10)

    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = _restore_row(1, 10)
    row["updated_at"] = now
    row["paused"] = False  # was genuinely playing when it was saved

    await c._restore_one(row, now)

    assert len(player.play_calls) == 1
    _, kwargs = player.play_calls[0]
    assert kwargs["paused"] is True  # forced - nobody is in the room


async def test_restore_one_does_not_force_paused_with_a_human_present(
    fake_pool, monkeypatch
):
    # NEGATIVE CONTROL: identical restore, but a human is already in the
    # channel - proving the forced pause is about the empty room, not a
    # blanket override of every 24/7 restore.
    c, player = _restore_cog_for_play(
        fake_pool, monkeypatch, members=[_FakeMember(1, bot=False)]
    )
    await c.always_on.enable(fake_pool, 1, 10)

    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = _restore_row(1, 10)
    row["updated_at"] = now
    row["paused"] = False

    await c._restore_one(row, now)

    assert len(player.play_calls) == 1
    _, kwargs = player.play_calls[0]
    assert kwargs["paused"] is False  # not forced - someone is listening


def _http_error():
    """The sonolink error Lavalink's /decodetrack(s) answers a bad blob with."""
    import json

    from sonolink.rest.errors import HTTPException

    return HTTPException(
        json.dumps(
            {
                "timestamp": 0,
                "status": 500,
                "error": "Internal Server Error",
                "message": "x",
                "path": "/v4/decodetracks",
            }
        ).encode()
    )


def _refusing_client(bad):
    """/v4/decodetracks refuses the WHOLE batch on one bad blob (sonolink
    never yields None entries); /v4/decodetrack refuses only that blob."""

    async def decode_tracks(*blobs):
        if any(blob in bad for blob in blobs):
            raise _http_error()
        return [_RestoreTrack(blob) for blob in blobs]

    async def decode_track(blob):
        if blob in bad:
            raise _http_error()
        return _RestoreTrack(blob)

    return types.SimpleNamespace(decode_tracks=decode_tracks, decode_track=decode_track)


def _restore_with_bad_blobs(fake_pool, monkeypatch, bad):
    c, player = _restore_cog_for_play(
        fake_pool, monkeypatch, members=[_FakeMember(1, bot=False)]
    )
    c.bot.sl_client = _refusing_client(bad)
    cleared = []

    async def _clear(guild_id):
        cleared.append(guild_id)

    c._clear = _clear
    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = _restore_row(1, 10)
    row["updated_at"] = now
    row["queue"] = ["Q1", "STALE", "Q2"]
    return c, player, row, now, cleared


async def test_restore_one_skips_an_undecodable_queued_blob(fake_pool, monkeypatch):
    """Regression: one bad queued blob failed the bulk decode and aborted the
    whole restore; now only that track is lost."""
    c, player, row, now, cleared = _restore_with_bad_blobs(
        fake_pool, monkeypatch, {"STALE"}
    )

    await c._restore_one(row, now)

    assert cleared == []
    assert [t.encoded for t, _kw in player.play_calls] == ["ENCODED"]
    assert [t.encoded for t in player.queue.tracks] == ["Q1", "Q2"]


async def test_restore_one_clears_when_the_current_blob_is_undecodable(
    fake_pool, monkeypatch
):
    c, player, row, now, cleared = _restore_with_bad_blobs(
        fake_pool, monkeypatch, {"ENCODED"}
    )

    await c._restore_one(row, now)

    assert cleared == [1]
    assert player.play_calls == []


async def test_restore_one_without_a_node_raises_and_keeps_the_session(
    fake_pool, monkeypatch
):
    c, player, row, now, cleared = _restore_with_bad_blobs(
        fake_pool, monkeypatch, set()
    )

    async def no_node(*_blobs):
        raise RuntimeError("no node")

    c.bot.sl_client = types.SimpleNamespace(decode_tracks=no_node)

    with pytest.raises(RuntimeError):
        await c._restore_one(row, now)

    assert cleared == []
    assert player.play_calls == []


# ---------------------------------------------------------------------------
# _bare_join_247 / _turn_off_247
# ---------------------------------------------------------------------------


async def test_bare_join_turns_off_247_when_channel_is_gone(fake_pool, caplog):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)  # channel 10 does not exist
    guild = _FakeGuild(1, channels={})
    bot._guilds = {1: guild}

    with caplog.at_level("WARNING"):
        await c._bare_join_247(1)

    assert not c.always_on.is_enabled(1)
    assert "MUSIC-247-OFF guild=1 reason=channel-deleted" in caplog.text


async def test_bare_join_turns_off_247_on_forbidden(fake_pool, caplog, monkeypatch):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    guild = _FakeGuild(1, channels={10: channel})
    bot._guilds = {1: guild}

    async def _refused(_channel):
        response = types.SimpleNamespace(status=403, reason="Forbidden")
        raise discord.Forbidden(response, "missing Connect")

    monkeypatch.setattr(music_mod, "connect_player", _refused)

    with caplog.at_level("WARNING"):
        await c._bare_join_247(1)

    assert not c.always_on.is_enabled(1)
    assert "MUSIC-247-OFF guild=1 reason=no-permission" in caplog.text


async def test_bare_join_succeeds_and_keeps_247_enabled(fake_pool, monkeypatch):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    guild = _FakeGuild(1, channels={10: channel})
    bot._guilds = {1: guild}

    joined = _FakePlayer(channel=channel)

    async def _connect(_channel):
        return joined

    monkeypatch.setattr(music_mod, "connect_player", _connect)

    await c._bare_join_247(1)

    assert c.always_on.is_enabled(1)  # still on - a successful join
    assert joined.home is channel


@pytest.fixture
def server_music_settings(fake_pool, monkeypatch):
    """Guild 1 saved a volume and turned autoplay off; records SponsorBlock."""
    fake_pool.fetchval_return = (
        '{"music_default_volume": 35, "music_autoplay": false}'
    )
    settings.invalidate_guild(1)
    armed = []
    monkeypatch.setattr(music_mod.sponsorblock, "schedule_apply", armed.append)
    yield armed
    settings.invalidate_guild(1)


async def test_bare_join_applies_the_server_settings(
    fake_pool, monkeypatch, server_music_settings
):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    guild = _FakeGuild(1, channels={10: channel})
    channel.guild = guild
    bot._guilds = {1: guild}
    joined = _FakePlayer(channel=channel)
    joined._autoplay_handler._settings.mode = sonolink.AutoPlayMode.ENABLED
    joined.default_effect_done = False  # what Player.__init__ sets

    async def _connect(_channel):
        return joined

    monkeypatch.setattr(music_mod, "connect_player", _connect)

    await c._bare_join_247(1)

    assert joined.volumes == [35]
    assert music_mod._autoplay_on(joined) is False
    assert server_music_settings == [joined]
    # Left for the first track start, which applies the saved effect.
    assert joined.default_effect_done is False
    assert joined.home_provisional is True


@pytest.mark.parametrize("stored, on", [("{}", False), ('{"music_autoplay": true}', True)])
async def test_a_247_join_plays_recommendations_only_when_the_server_chose_so(
    fake_pool, monkeypatch, stored, on
):
    fake_pool.fetchval_return = stored
    settings.invalidate_guild(1)
    monkeypatch.setattr(music_mod.sponsorblock, "schedule_apply", lambda _player: None)
    c = _make_cog(_FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True)))
    player = _FakePlayer(channel=_FakeChannel(guild=_FakeGuild(1)))

    await c._apply_server_defaults(player)

    assert music_mod._autoplay_on(player) is on
    settings.invalidate_guild(1)


# ---------------------------------------------------------------------------
# _admit_and_join: the global ceiling
# ---------------------------------------------------------------------------


async def test_admit_and_join_skips_guilds_past_the_ceiling(fake_pool, monkeypatch, caplog):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    bot.voice_clients = []
    monkeypatch.setattr(ao, "MAX_247_SESSIONS", 1)

    for guild_id in (1, 2, 3):
        await c.always_on.enable(fake_pool, guild_id, 10)

    joined = []

    async def _fake_bare_join(guild_id, **_kw):
        joined.append(guild_id)

    monkeypatch.setattr(c, "_bare_join_247", _fake_bare_join)

    with caplog.at_level("WARNING"):
        await c._admit_and_join([1, 2, 3], {}, label="test")

    assert joined == [1]  # only the budget's worth, oldest-first order kept
    assert "MUSIC-247-CEILING skipped=2 admitted=1 max=1 label=test" in caplog.text


async def test_admit_and_join_admits_everything_under_the_ceiling(fake_pool, monkeypatch):
    # NEGATIVE CONTROL: raise the ceiling well above the candidate count -
    # nothing is skipped, proving the skip above was the ceiling, not a bug.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    bot.voice_clients = []
    monkeypatch.setattr(ao, "MAX_247_SESSIONS", 300)

    for guild_id in (1, 2, 3):
        await c.always_on.enable(fake_pool, guild_id, 10)

    joined = []

    async def _fake_bare_join(guild_id, **_kw):
        joined.append(guild_id)

    monkeypatch.setattr(c, "_bare_join_247", _fake_bare_join)

    await c._admit_and_join([1, 2, 3], {}, label="test")

    assert joined == [1, 2, 3]


# ---------------------------------------------------------------------------
# on_sonolink_player_disconnect
# ---------------------------------------------------------------------------


async def test_player_disconnect_external_suspends_when_channel_still_exists(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    guild = _FakeGuild(1, channels={10: channel})
    channel.guild = guild
    bot._guilds = {1: guild}

    player = _FakePlayer(channel=channel)
    ws_closed = types.SimpleNamespace(code=4014, reason="disconnected", by_remote=True)
    event = _event(sonolink.DisconnectTriggerType.ERROR, ws_closed)

    await c.on_sonolink_player_disconnect(player, event)

    assert c.always_on.is_suspended(1)
    assert c.always_on.is_enabled(1)  # suspended, not disabled


async def test_player_disconnect_external_turns_off_when_channel_is_gone(fake_pool, caplog):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)  # channel 10 does not exist
    guild = _FakeGuild(1, channels={})
    bot._guilds = {1: guild}

    channel = _FakeChannel(guild=guild, id=10)  # the player's OWN last-known channel
    player = _FakePlayer(channel=channel)
    ws_closed = types.SimpleNamespace(code=4014, reason="disconnected", by_remote=True)
    event = _event(sonolink.DisconnectTriggerType.ERROR, ws_closed)

    with caplog.at_level("WARNING"):
        await c.on_sonolink_player_disconnect(player, event)

    assert not c.always_on.is_enabled(1)
    assert "MUSIC-247-OFF guild=1 reason=channel-deleted" in caplog.text


async def test_player_disconnect_own_manual_does_not_suspend(fake_pool):
    # NEGATIVE CONTROL: OUR OWN disconnect (trigger MANUAL - every call this
    # codebase ever makes to player.disconnect()) must never suspend 24/7.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    guild = _FakeGuild(1, channels={10: channel})
    channel.guild = guild
    bot._guilds = {1: guild}
    player = _FakePlayer(channel=channel)
    event = _event(sonolink.DisconnectTriggerType.MANUAL)

    await c.on_sonolink_player_disconnect(player, event)

    assert not c.always_on.is_suspended(1)
    assert c.always_on.is_enabled(1)


async def test_player_disconnect_node_error_does_not_suspend(fake_pool):
    # NEGATIVE CONTROL: a Lavalink/session failure (NODE), not a human action -
    # recovery is the reconnect-rejoin pass, never a suspend.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    guild = _FakeGuild(1, channels={10: channel})
    channel.guild = guild
    bot._guilds = {1: guild}
    player = _FakePlayer(channel=channel)
    event = _event(sonolink.DisconnectTriggerType.ERROR, TimeoutError("session lost"))

    await c.on_sonolink_player_disconnect(player, event)

    assert not c.always_on.is_suspended(1)
    assert c.always_on.is_enabled(1)


async def test_player_disconnect_ignores_a_guild_without_247(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)  # never enabled for guild 1
    channel = _FakeChannel(guild=types.SimpleNamespace(id=1), id=10)
    player = _FakePlayer(channel=channel)
    ws_closed = types.SimpleNamespace(code=4014, reason="x", by_remote=True)
    event = _event(sonolink.DisconnectTriggerType.ERROR, ws_closed)

    await c.on_sonolink_player_disconnect(player, event)  # must not raise

    assert not c.always_on.is_suspended(1)


# A disconnect no call site of ours initiated must clear the session itself:
# nothing else runs _clear for it, so the music_state row would let a restart
# rejoin and replay, and an effect slot would leak.


class _PanelMessage:
    def __init__(self):
        self.deleted = False

    async def delete(self):
        self.deleted = True


class _Panel:
    def __init__(self):
        self.stopped = False
        self.message = _PanelMessage()

    def stop(self):
        self.stopped = True


def _ended_session(fake_pool, *, voice_client=None):
    """A guild-1 session whose player sonolink just disconnected (so it is no
    longer the guild's voice client), holding an effect slot and a panel."""
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    channel = _RealVoiceChannel(10)
    guild = _FakeGuild(1, channels={10: channel}, voice_client=voice_client)
    channel.guild = guild
    bot._guilds = {1: guild}
    player = _FakePlayer(channel=channel)
    player.controller = _Panel()
    c._controllers[1] = player.controller
    assert c.quotas.filtered_players.acquire(1)
    return c, player


def _cleared(fake_pool):
    return any(
        call[0] == "execute" and "DELETE FROM music_state" in call[1]
        for call in fake_pool.calls
    )


def _kicked():
    ws_closed = types.SimpleNamespace(code=4014, reason="disconnected", by_remote=True)
    return _event(sonolink.DisconnectTriggerType.ERROR, ws_closed)


async def test_player_disconnect_external_clears_a_non_247_session(fake_pool):
    c, player = _ended_session(fake_pool)
    panel = player.controller

    await c.on_sonolink_player_disconnect(player, _kicked())

    assert _cleared(fake_pool)
    assert 1 not in c.quotas.filtered_players
    assert panel.stopped and panel.message.deleted
    assert player.controller is None
    assert 1 not in c._controllers


async def test_player_disconnect_external_clears_and_suspends_a_247_session(fake_pool):
    c, player = _ended_session(fake_pool)
    await c.always_on.enable(fake_pool, 1, 10)

    await c.on_sonolink_player_disconnect(player, _kicked())

    assert _cleared(fake_pool)
    assert 1 not in c.quotas.filtered_players
    assert c.always_on.is_suspended(1)


async def test_player_disconnect_node_error_clears_a_non_247_session(fake_pool):
    c, player = _ended_session(fake_pool)
    event = _event(sonolink.DisconnectTriggerType.ERROR, TimeoutError("session lost"))

    await c.on_sonolink_player_disconnect(player, event)

    assert _cleared(fake_pool)
    assert 1 not in c.quotas.filtered_players


async def test_player_disconnect_node_error_keeps_a_247_guilds_row(fake_pool):
    # NEGATIVE CONTROL: the reconnect-rejoin pass restores a 24/7 queue from
    # this row, so a node failure must leave it in place.
    c, player = _ended_session(fake_pool)
    await c.always_on.enable(fake_pool, 1, 10)
    event = _event(sonolink.DisconnectTriggerType.ERROR, TimeoutError("session lost"))

    await c.on_sonolink_player_disconnect(player, event)

    assert not _cleared(fake_pool)
    assert 1 in c.quotas.filtered_players


async def test_player_disconnect_own_manual_leaves_clearing_to_its_call_site(fake_pool):
    c, player = _ended_session(fake_pool)

    await c.on_sonolink_player_disconnect(
        player, _event(sonolink.DisconnectTriggerType.MANUAL)
    )

    assert not _cleared(fake_pool)
    assert not player.controller.stopped


async def test_player_disconnect_external_spares_a_session_already_replaced(fake_pool):
    # NEGATIVE CONTROL: _clear is keyed by guild, so once a NEW player is the
    # guild's voice client, clearing would wipe that session instead.
    new = _FakePlayer(channel=None)
    c, player = _ended_session(fake_pool, voice_client=new)
    registered = c._controllers[1]

    await c.on_sonolink_player_disconnect(player, _kicked())

    assert not _cleared(fake_pool)
    assert 1 in c.quotas.filtered_players
    assert not registered.stopped
    assert c._controllers[1] is registered


# ---------------------------------------------------------------------------
# /music alwayson enable|disable|status
# ---------------------------------------------------------------------------


class _FakeCtx:
    def __init__(self, guild, author_id=1):
        self.guild = guild
        self.channel = types.SimpleNamespace(id=999)
        self.author = types.SimpleNamespace(id=author_id)
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))

    def last_text(self):
        args, kwargs = self.sent[-1]
        return args[0] if args else kwargs.get("content", "")


async def test_enable_refuses_without_entitlement(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)
    guild = _FakeGuild(1)
    ctx = _FakeCtx(guild)
    channel = _RealVoiceChannel(10, guild=guild)

    await music_mod.Music.alwayson_enable.callback(c, ctx, channel)

    assert "/premium" in ctx.last_text()
    assert not c.always_on.is_enabled(1)
    assert not any("music_247" in call[1] for call in fake_pool.calls if call[0] == "execute")


async def test_enable_stores_and_joins_when_entitled(fake_pool, monkeypatch):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    bot.voice_clients = []
    c = _make_cog(bot)
    guild = _FakeGuild(1)
    ctx = _FakeCtx(guild)
    channel = _RealVoiceChannel(10, guild=guild)

    joined = _FakePlayer(channel=channel)

    async def _connect(_channel):
        return joined

    monkeypatch.setattr(music_mod, "connect_player", _connect)

    await music_mod.Music.alwayson_enable.callback(c, ctx, channel)

    assert c.always_on.is_enabled(1)
    assert c.always_on.channel_id(1) == 10
    assert joined.home is ctx.channel
    assert joined.home_provisional is True


async def test_only_the_join_a_member_asked_for_may_talk_about_a_stage(
    fake_pool, monkeypatch
):
    """/music alwayson enable may say that the bot is in a Stage's audience; the
    24/7 join after a restart may not, or every restart would repeat it."""
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    bot.voice_clients = []
    c = _make_cog(bot)
    channel = _RealVoiceChannel(10, guild=None)
    guild = _FakeGuild(1, channels={10: channel})
    bot._guilds = {1: guild}
    joined = _FakePlayer(channel=channel)
    joined.stage = types.SimpleNamespace(member_started=AsyncMock())

    async def _connect(_channel):
        return joined

    monkeypatch.setattr(music_mod, "connect_player", _connect)

    await c._bare_join_247(1, channel=channel)
    assert joined.home is channel
    joined.stage.member_started.assert_not_awaited()

    await music_mod.Music.alwayson_enable.callback(c, _FakeCtx(guild), channel)
    joined.stage.member_started.assert_awaited_once()


async def test_enable_applies_the_server_settings(
    fake_pool, monkeypatch, server_music_settings
):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    bot.voice_clients = []
    c = _make_cog(bot)
    guild = _FakeGuild(1)
    channel = _RealVoiceChannel(10, guild=guild)
    joined = _FakePlayer(channel=channel)

    async def _connect(_channel):
        return joined

    monkeypatch.setattr(music_mod, "connect_player", _connect)

    await music_mod.Music.alwayson_enable.callback(c, _FakeCtx(guild), channel)

    assert joined.volumes == [35]
    assert server_music_settings == [joined]


async def test_enable_refuses_past_the_global_ceiling(fake_pool, monkeypatch):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    bot.voice_clients = []
    c = _make_cog(bot)
    guild = _FakeGuild(1)
    ctx = _FakeCtx(guild)
    channel = _RealVoiceChannel(10, guild=guild)

    monkeypatch.setattr(ao, "count_active_sessions", lambda *_a, **_kw: ao.MAX_247_SESSIONS)

    await music_mod.Music.alwayson_enable.callback(c, ctx, channel)

    assert not c.always_on.is_enabled(1)
    assert "capacity" in ctx.last_text()


async def test_disable_turns_off_and_status_reflects_it(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    guild = _FakeGuild(1, channels={10: _RealVoiceChannel(10, guild=None)})
    await c.always_on.enable(fake_pool, 1, 10)
    ctx = _FakeCtx(guild)

    await music_mod.Music.alwayson_disable.callback(c, ctx)
    assert not c.always_on.is_enabled(1)

    ctx2 = _FakeCtx(guild)
    await c._send_alwayson_status(ctx2)
    assert "off" in ctx2.last_text().lower()


async def test_status_shows_inactive_needs_premium_when_lapsed(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)
    channel = _RealVoiceChannel(10, guild=None)
    guild = _FakeGuild(1, channels={10: channel})
    await c.always_on.enable(fake_pool, 1, 10)
    ctx = _FakeCtx(guild)

    await c._send_alwayson_status(ctx)

    assert "Yasuho+" in ctx.last_text()
    assert "inactive" in ctx.last_text().lower()


# ---------------------------------------------------------------------------
# on_guild_remove
# ---------------------------------------------------------------------------


async def test_on_guild_remove_evicts_and_logs(fake_pool, caplog):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    guild = types.SimpleNamespace(id=1)

    with caplog.at_level("WARNING"):
        await c.on_guild_remove(guild)

    assert not c.always_on.is_enabled(1)
    assert "MUSIC-247-OFF guild=1 reason=bot-removed" in caplog.text


async def test_on_guild_remove_is_silent_for_a_guild_without_247(fake_pool, caplog):
    # NEGATIVE CONTROL: a guild that never had 24/7 produces no log line at
    # all - the listener only reacts to guilds it actually tracked.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    guild = types.SimpleNamespace(id=42)

    with caplog.at_level("WARNING"):
        await c.on_guild_remove(guild)

    assert "MUSIC-247-OFF" not in caplog.text


# ---------------------------------------------------------------------------
# tools/retention.py: the new table rides the usual guild-departure purge
# ---------------------------------------------------------------------------


def test_retention_deletes_music_247_on_guild_purge():
    from tools import retention

    tables = [name for name, _query in retention.GUILD_DELETE_QUERIES]
    assert "music_247" in tables
    query = dict(retention.GUILD_DELETE_QUERIES)["music_247"]
    assert "DELETE FROM music_247 WHERE guild_id = $1" == query


def test_retention_stored_guild_ids_includes_music_247():
    from tools import retention

    assert "music_247" in retention.STORED_GUILD_IDS_QUERY


# ---------------------------------------------------------------------------
# Drift guard: premium.py's catalog already carries music_247 (M4a); this
# lot must not have touched the catalog values, only consumed the field.
# ---------------------------------------------------------------------------


def test_premium_catalog_still_has_the_expected_free_and_premium_values():
    assert premium.GUILD_FREE.music_247 is False
    assert premium.GUILD_PREMIUM.music_247 is True


# ---------------------------------------------------------------------------
# Review fixes (M4b fresh review): the reconnect pass, permissions, messages
# ---------------------------------------------------------------------------


class _LeavingPlayer(_FakePlayer):
    """A player whose disconnect really leaves, like sonolink's does (its
    cleanup() drops the voice client, so guild.voice_client reads None)."""

    def __init__(self, *, guild, **kwargs):
        super().__init__(**kwargs)
        self._guild_ref = guild

    async def disconnect(self, *, force=False):
        self.disconnect_calls += 1
        self._guild_ref.voice_client = None


def _perms(*, view=True, connect=True):
    return types.SimpleNamespace(view_channel=view, connect=connect)


def _reconnect_setup(fake_pool, monkeypatch, *, rows, player_channel_id=10):
    """24/7 guild 1 configured on channel 10, currently connected (to
    ``player_channel_id``), entitled. Returns (cog, guild, player, connects)."""
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    bot.voice_clients = []
    c = _make_cog(bot)
    configured = _RealVoiceChannel(10)
    moved = _RealVoiceChannel(20)
    guild = _FakeGuild(1, channels={10: configured, 20: moved})
    configured.guild = moved.guild = guild
    bot._guilds = {1: guild}
    player = _LeavingPlayer(
        guild=guild, channel=guild.get_channel(player_channel_id)
    )
    guild.voice_client = player

    async def _rows(_pool):
        return rows

    monkeypatch.setattr(music_mod.music_state, "load_all_states", _rows)

    connects = []

    async def _connect(channel):
        connects.append(channel.id)
        joined = _FakePlayer(channel=channel)
        guild.voice_client = joined
        return joined

    monkeypatch.setattr(music_mod, "connect_player", _connect)
    return c, guild, player, connects


async def test_reconnect_pass_bare_joins_when_the_saved_row_is_stale(
    fake_pool, monkeypatch
):
    # THE common 24/7 case: the queue ended long ago, a natural queue end
    # never clears music_state, so the row is older than RESTORE_MAX_AGE.
    # _restore_one gives up on it - the pass must still bring the bot back,
    # it has just force-disconnected it.
    row = _restore_row(1, 10)
    row["updated_at"] = datetime(2000, 1, 1, tzinfo=UTC)
    c, guild, player, connects = _reconnect_setup(
        fake_pool, monkeypatch, rows=[row]
    )
    await c.always_on.enable(fake_pool, 1, 10)

    await c._rejoin_247_after_reconnect()

    assert player.disconnect_calls == 1
    assert connects == [10]
    assert isinstance(guild.voice_client, Player)


async def test_reconnect_pass_without_a_row_bare_joins(fake_pool, monkeypatch):
    # NEGATIVE CONTROL for the fallback: no row at all takes the plain bare
    # join path - one connect, not two (the fallback never doubles a join).
    c, guild, player, connects = _reconnect_setup(fake_pool, monkeypatch, rows=[])
    await c.always_on.enable(fake_pool, 1, 10)

    await c._rejoin_247_after_reconnect()

    assert connects == [10]


def _non_247_reconnect_setup(fake_pool, monkeypatch, *, members, current="T"):
    """Guild 1 without 24/7, its Player live in channel 10 with ``members``,
    playing ``current``, and a fresh saved row. Returns (cog, player,
    connects)."""
    row = _restore_row(1, 10)
    row["updated_at"] = datetime.now(UTC)
    c, guild, player, connects = _reconnect_setup(
        fake_pool, monkeypatch, rows=[row]
    )
    player._queue.current_track = current
    guild.get_channel(10)._members = list(members)
    c.bot.voice_clients = [player]
    return c, player, connects


async def test_reconnect_pass_restores_a_non_247_session_with_a_listener(
    fake_pool, monkeypatch
):
    # The node came back with resume_timeout=0: Lavalink dropped this
    # player, so the local one is a silent zombie. It must be rebuilt from
    # its saved row, like a 24/7 session, not left playing nothing.
    c, player, connects = _non_247_reconnect_setup(
        fake_pool, monkeypatch, members=[_FakeMember(5)]
    )

    await c._rejoin_247_after_reconnect()

    assert player.disconnect_calls == 1
    assert c.bot.decode_calls == 1  # _restore_one ran on the saved row
    assert connects == []  # never a 24/7 bare join


async def test_reconnect_pass_drops_a_non_247_session_in_an_empty_room(
    fake_pool, monkeypatch
):
    # NEGATIVE CONTROL: nobody left to listen - the zombie is still cleared,
    # but _restore_one's listener check does not rejoin the room.
    c, player, connects = _non_247_reconnect_setup(
        fake_pool, monkeypatch, members=[_FakeMember(9, bot=True)]
    )

    await c._rejoin_247_after_reconnect()

    assert player.disconnect_calls == 1
    assert c.bot.decode_calls == 0
    assert connects == []


async def test_reconnect_pass_does_not_restore_a_session_whose_queue_ended(
    fake_pool, monkeypatch
):
    # NEGATIVE CONTROL: a natural queue end keeps a fresh row, but nothing
    # was playing - restoring it would replay the last track's tail and
    # start autoplay in a room that had gone quiet.
    c, player, connects = _non_247_reconnect_setup(
        fake_pool, monkeypatch, members=[_FakeMember(5)], current=None
    )

    await c._rejoin_247_after_reconnect()

    assert player.disconnect_calls == 1
    assert c.bot.decode_calls == 0
    assert connects == []


async def test_reconnect_pass_keeps_a_session_started_while_the_bot_was_away(
    fake_pool, monkeypatch
):
    # A listener ran /play once the zombie left: their new session owns the
    # guild, and the old row must not replace its track, queue and DJ.
    c, player, connects = _non_247_reconnect_setup(
        fake_pool, monkeypatch, members=[_FakeMember(5)]
    )
    guild = player._guild_ref
    fresh = _FakePlayer(channel=guild.get_channel(10))

    async def _leave_then_replay(*, force=False):
        player.disconnect_calls += 1
        guild.voice_client = fresh

    player.disconnect = _leave_then_replay

    await c._rejoin_247_after_reconnect()

    assert player.disconnect_calls == 1
    assert c.bot.decode_calls == 0  # the old row was not restored over it
    assert guild.voice_client is fresh


async def test_reconnect_pass_still_restores_when_the_stale_player_lingers(
    fake_pool, monkeypatch
):
    # NEGATIVE CONTROL: disconnect(force=True) raised and the zombie is still
    # the voice client. It is the player we tore down, not a new session, so
    # the saved row is still restored instead of leaving a silent zombie.
    c, player, connects = _non_247_reconnect_setup(
        fake_pool, monkeypatch, members=[_FakeMember(5)]
    )

    async def _fails(*, force=False):
        player.disconnect_calls += 1
        raise RuntimeError("node gone")

    player.disconnect = _fails

    await c._rejoin_247_after_reconnect()

    assert player.disconnect_calls >= 1
    assert c.bot.decode_calls == 1


async def test_reconnect_pass_keeps_a_moved_bot_where_it_was_put(
    fake_pool, monkeypatch
):
    # A moderator moved the bot from 10 to 20 this session. A node blink must
    # not drag it back to the configured channel.
    c, guild, player, connects = _reconnect_setup(
        fake_pool, monkeypatch, rows=[], player_channel_id=20
    )
    await c.always_on.enable(fake_pool, 1, 10)

    await c._rejoin_247_after_reconnect()

    assert connects == [20]


async def test_reconnect_pass_falls_back_to_configured_if_moved_room_is_gone(
    fake_pool, monkeypatch
):
    # NEGATIVE CONTROL: the room it was moved to no longer resolves - the
    # configured channel is used, not an auto-off.
    c, guild, player, connects = _reconnect_setup(
        fake_pool, monkeypatch, rows=[], player_channel_id=20
    )
    await c.always_on.enable(fake_pool, 1, 10)
    del guild._channels[20]

    await c._rejoin_247_after_reconnect()

    assert connects == [10]
    assert c.always_on.is_enabled(1)


async def test_reconnect_pass_reruns_when_node_ready_lands_mid_pass(
    fake_pool, monkeypatch
):
    c, guild, player, connects = _reconnect_setup(fake_pool, monkeypatch, rows=[])
    await c.always_on.enable(fake_pool, 1, 10)
    passes = []

    async def _pass():
        passes.append(1)
        if len(passes) == 1:
            # A second node_ready arrives while the first pass is running.
            await c._rejoin_247_after_reconnect()

    monkeypatch.setattr(c, "_rejoin_247_pass", _pass)

    await c._rejoin_247_after_reconnect()

    assert len(passes) == 2
    assert c._reconnect_rejoin_running is False


async def test_reconnect_pass_runs_once_without_an_overlapping_event(
    fake_pool, monkeypatch
):
    # NEGATIVE CONTROL for the rerun: no overlapping event, exactly one pass.
    c, guild, player, connects = _reconnect_setup(fake_pool, monkeypatch, rows=[])
    passes = []

    async def _pass():
        passes.append(1)

    monkeypatch.setattr(c, "_rejoin_247_pass", _pass)

    await c._rejoin_247_after_reconnect()

    assert len(passes) == 1


async def test_node_ready_with_a_resumed_session_skips_the_rejoin_pass(
    fake_pool, monkeypatch
):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    c._restored = True  # the startup restore already ran: this is a reconnect
    calls = []

    async def _noop(*_a, **_kw):
        return None

    async def _rejoin():
        calls.append(1)

    monkeypatch.setattr(music_mod.music_state, "save_session", _noop)
    monkeypatch.setattr(c, "_maybe_restore", _noop)
    monkeypatch.setattr(c, "_rejoin_247_after_reconnect", _rejoin)

    await c.on_sonolink_node_ready(types.SimpleNamespace(session_id="s", resumed=True))
    assert calls == []

    # NEGATIVE CONTROL: a fresh (non-resumed) session does run the pass.
    await c.on_sonolink_node_ready(types.SimpleNamespace(session_id="s", resumed=False))
    assert calls == [1]


async def test_bare_join_turns_off_when_the_bot_cannot_connect(
    fake_pool, caplog, monkeypatch
):
    # discord.py joins over the gateway: a missing Connect never raises
    # Forbidden, it only times out. The permission must be read up front.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    channel.permissions_for = lambda _member: _perms(connect=False)
    guild = _FakeGuild(1, channels={10: channel})
    guild.me = object()
    bot._guilds = {1: guild}

    async def _connect(_channel):
        raise AssertionError("must not try a join that can only time out")

    monkeypatch.setattr(music_mod, "connect_player", _connect)

    with caplog.at_level("WARNING"):
        await c._bare_join_247(1)

    assert not c.always_on.is_enabled(1)
    assert "MUSIC-247-OFF guild=1 reason=no-permission" in caplog.text


async def test_bare_join_proceeds_when_the_bot_can_connect(fake_pool, monkeypatch):
    # NEGATIVE CONTROL: same setup with Connect granted - the join happens.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    channel.permissions_for = lambda _member: _perms()
    guild = _FakeGuild(1, channels={10: channel})
    guild.me = object()
    bot._guilds = {1: guild}
    connects = []

    async def _connect(ch):
        connects.append(ch.id)
        return _FakePlayer(channel=ch)

    monkeypatch.setattr(music_mod, "connect_player", _connect)

    await c._bare_join_247(1)

    assert connects == [10]
    assert c.always_on.is_enabled(1)


async def _join_times_out(cls=None, timeout=None):
    raise ConnectionError("Connecting exceeded the 15.00 seconds timeout")


async def test_bare_join_keeps_247_on_a_connect_timeout(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    channel.connect = _join_times_out
    guild = _FakeGuild(1, channels={10: channel})
    bot._guilds = {1: guild}

    await c._bare_join_247(1)  # must not raise

    assert c.always_on.is_enabled(1)


@pytest.mark.parametrize("cause", ["full", "no-speak"])
async def test_only_a_missing_connect_turns_247_off(fake_pool, cause):
    # connect_player refuses these two at once, but they are not a reason to
    # forget the setting: the next pass tries again.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)
    channel = _RealVoiceChannel(10)
    perms = types.SimpleNamespace(
        view_channel=True, connect=True, move_members=False, speak=cause == "full"
    )
    channel.permissions_for = lambda _member: perms
    channel.user_limit = 1 if cause == "full" else 0
    guild = _FakeGuild(1, channels={10: channel})
    guild.me = types.SimpleNamespace(id=7)
    guild._voice_states = {5: types.SimpleNamespace(channel=channel)}
    channel.guild = guild
    bot._guilds = {1: guild}
    tried = []

    async def _connect(cls=None, timeout=None):
        tried.append(cls)

    channel.connect = _connect

    await c._bare_join_247(1)

    assert tried == []
    assert c.always_on.is_enabled(1)


async def test_enable_refuses_without_connect_and_stores_nothing(
    fake_pool, monkeypatch
):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    bot.voice_clients = []
    c = _make_cog(bot)
    guild = _FakeGuild(1)
    guild.me = object()
    ctx = _FakeCtx(guild)
    channel = _RealVoiceChannel(10, guild=guild)
    channel.permissions_for = lambda _member: _perms(connect=False)

    async def _connect(_channel):
        raise AssertionError("must not try a join that can only time out")

    monkeypatch.setattr(music_mod, "connect_player", _connect)

    await music_mod.Music.alwayson_enable.callback(c, ctx, channel)

    assert not c.always_on.is_enabled(1)
    assert "permission" in ctx.last_text()
    assert not any(
        "music_247" in call[1] for call in fake_pool.calls if call[0] == "execute"
    )


async def test_enable_answers_a_connect_timeout_and_keeps_the_setting(fake_pool):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    bot.voice_clients = []
    c = _make_cog(bot)
    guild = _FakeGuild(1)
    ctx = _FakeCtx(guild)
    channel = _RealVoiceChannel(10, guild=guild)
    channel.connect = _join_times_out

    await music_mod.Music.alwayson_enable.callback(c, ctx, channel)

    assert c.always_on.is_enabled(1)
    assert "could not join yet" in ctx.last_text()
    assert "problem is on my side" in ctx.last_text()


async def _run_disconnect(c, guild, monkeypatch):
    player = _FakePlayer(channel=_FakeChannel(guild=guild, members=[]))

    async def _require(_ctx, **_kw):
        return player

    monkeypatch.setattr(c, "_require_player", _require)
    ctx = _FakeCtx(guild)
    await music_mod.Music.disconnect.callback(c, ctx)
    return ctx


async def test_disconnect_mentions_the_pause_only_while_247_is_active(
    fake_pool, monkeypatch
):
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)

    ctx = await _run_disconnect(c, _FakeGuild(1), monkeypatch)

    assert "24/7 is paused" in ctx.last_text()
    assert c.always_on.is_suspended(1)


async def test_disconnect_is_plain_for_a_lapsed_247_server(fake_pool, monkeypatch):
    # NEGATIVE CONTROL: the row is kept after Yasuho+ lapsed, but 24/7 is not
    # what kept the bot there - the free server gets the plain message.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)

    ctx = await _run_disconnect(c, _FakeGuild(1), monkeypatch)

    assert ctx.last_text() == "Disconnected from the voice channel."


async def _press_controller_disconnect(c, guild, monkeypatch, make_interaction):
    from cogs.music import views

    async def _allowed(*_a, **_kw):
        return True

    monkeypatch.setattr(views, "_ensure_can_control", _allowed)
    player = _FakePlayer(channel=_FakeChannel(guild=guild, members=[]))
    stopped = []

    async def _fail(_interaction):
        raise AssertionError("the disconnect button must not fail here")

    view = types.SimpleNamespace(
        cog=c,
        player=player,
        _build=lambda **_kw: None,
        stop=lambda: stopped.append(1),
        _report_failure=_fail,
    )
    view._leave = types.MethodType(views.MusicController._leave, view)
    interaction = make_interaction()
    edits = []

    async def edit_original_response(**kwargs):
        edits.append(kwargs["view"])

    interaction.edit_original_response = edit_original_response
    await views.MusicController._disconnect(view, interaction)
    assert edits == [view]
    assert player.disconnect_calls == 1
    assert stopped == [1]


async def test_controller_disconnect_button_pauses_247(
    fake_pool, monkeypatch, make_interaction
):
    # Same rule as /music disconnect: otherwise the next Lavalink reconnect
    # pass would pull the bot straight back into the room it was sent out of.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(True))
    c = _make_cog(bot)
    await c.always_on.enable(fake_pool, 1, 10)

    await _press_controller_disconnect(c, _FakeGuild(1), monkeypatch, make_interaction)

    assert c.always_on.is_suspended(1)
    assert not c._is_247_active(1)


async def test_controller_disconnect_button_without_247_suspends_nothing(
    fake_pool, monkeypatch, make_interaction
):
    # NEGATIVE CONTROL: a free server's button press leaves no suspension.
    bot = _FakeBot(pool=fake_pool, premium_resolver=_StubPremium(False))
    c = _make_cog(bot)

    await _press_controller_disconnect(c, _FakeGuild(1), monkeypatch, make_interaction)

    assert not c.always_on.is_suspended(1)
