"""Unit tests for the dashboard->bot cache-sync cog (``cogs.system.dashboard_sync``).

These exercise the PURE invalidation dispatch - the part that turns a Postgres
NOTIFY payload into an update of the SAME in-memory structure the bot's own
commands mutate - with in-memory stand-ins for the only boundaries: a fake bot
exposing the ``prefixes`` / ``autoroles`` / ``muteroles`` caches (as the real bot
does), a fake asyncpg pool returning a row or ``None`` per table, and a fake
ModLog cog. The network / LISTEN connection and the reconnect supervisor are NOT
exercised here (they touch a real socket); only the dispatch is, which is where
all the cache-coherence logic lives.

Runs on the 3.7 box against discord.py 1.5.1: the cog module imports cleanly
there (``from discord.ext import commands`` + a ``commands.Cog`` subclass), and
the dispatch path never touches any 2.x-only Discord API, so it is fully
runnable here as well as on the 3.12 target.
"""

from __future__ import annotations

import pytest

from cogs.system import dashboard_sync
from tools import settings

# ---------------------------------------------------------------------------
# In-memory fakes (mirror the real bot's caches / pool shape).
# ---------------------------------------------------------------------------


class SyncPool:
    """Fake pool: fetchval returns the seeded value for the queried table;
    fetchrow returns the seeded ``starboard`` row (as a dict, ``row["col"]``
    style, like an asyncpg Record) or ``None``."""

    def __init__(self):
        self.calls = []
        self.prefixes = {}
        self.autorole = {}
        self.muterole = {}
        # gid -> (channel_id, threshold); absent => no starboard row.
        self.starboard = {}
        # gid -> {"antilink": bool, "antispam": bool}; absent => no automod row.
        self.automod = {}
        # Leveling stores read by the Leveling cog's refresh hooks (below).
        # gid -> dict row (Record-like) or absent => no level_config row.
        self.level_config = {}
        # gid -> list of {"kind", "target_id"} rows; absent => no rows.
        self.level_no_xp = {}
        # gid -> list of {"kind", "target_id", "factor"} rows; absent => no rows.
        self.xp_multipliers = {}

    async def fetchval(self, query, *args):
        self.calls.append(("fetchval", query, args))
        gid = args[0]
        if "FROM prefixes" in query:
            return self.prefixes.get(gid)
        if "FROM muterole" in query:
            return self.muterole.get(gid)
        raise AssertionError(f"unexpected fetchval: {query!r}")  # pragma: no cover

    async def fetchrow(self, query, *args):
        self.calls.append(("fetchrow", query, args))
        gid = args[0]
        if "FROM autorole" in query:
            return self.autorole.get(gid)
        if "FROM starboard" in query:
            cfg = self.starboard.get(gid)
            if cfg is None:
                return None
            channel_id, threshold = cfg
            return {"channel_id": channel_id, "threshold": threshold}
        if "FROM automod" in query:
            # dict (Record-like) or None, exactly as get_settings caches it.
            return self.automod.get(gid)
        if "FROM level_config" in query:
            return self.level_config.get(gid)
        raise AssertionError(f"unexpected fetchrow: {query!r}")  # pragma: no cover

    async def fetch(self, query, *args):
        self.calls.append(("fetch", query, args))
        gid = args[0]
        if "FROM level_no_xp" in query:
            return self.level_no_xp.get(gid, [])
        if "FROM xp_multipliers" in query:
            return self.xp_multipliers.get(gid, [])
        raise AssertionError(f"unexpected fetch: {query!r}")  # pragma: no cover


class FakeModLog:
    """Stand-in for the ModLog cog exposing only its ``_channels`` cache."""

    def __init__(self):
        self._channels = {}


class FakeStarboard:
    """Stand-in for the Starboard cog exposing only its ``_config`` cache.

    The real cog's ``_config`` is a NEGATIVE cache: ``(channel_id, threshold)``
    when configured, ``None`` when looked-up-and-empty.
    """

    def __init__(self):
        self._config = {}


class FakeAutoMod:
    """Stand-in for the AutoMod cog exposing only its ``_settings`` cache.

    The real cog's ``_settings`` is a NEGATIVE cache: the fetched ``automod``-table
    Record when configured, ``None`` when looked-up-and-empty (get_settings).
    """

    def __init__(self):
        self._settings = {}


class FakeLeveling:
    """Stand-in for the Leveling cog exposing its three refresh hooks + caches.

    The real cog keeps ``self._configs`` (a plain dict of LevelConfig), plus
    ``self._no_xp`` and ``self._multipliers`` (BoundedLRUs of snapshots); each is
    refreshed by the SAME public method ``level_config_ui.py`` calls after a
    write. Here each hook RE-READS from the fake pool and updates its cache (or
    pops it when the config row is gone), so the dispatch test proves the
    invalidator refreshes all three from the DB.
    """

    def __init__(self, pool):
        self._pool = pool
        self._configs = {}
        self._no_xp = {}
        self._multipliers = {}

    async def refresh_guild_config(self, gid):
        row = await self._pool.fetchrow(
            "SELECT enabled FROM level_config WHERE guild_id = $1", gid
        )
        if row is not None:
            self._configs[gid] = row
        else:
            self._configs.pop(gid, None)

    async def refresh_no_xp_snapshot(self, gid):
        rows = await self._pool.fetch(
            "SELECT kind, target_id FROM level_no_xp WHERE guild_id = $1", gid
        )
        snapshot = frozenset((r["kind"], r["target_id"]) for r in rows)
        self._no_xp[gid] = snapshot
        return snapshot

    async def refresh_multiplier_snapshot(self, gid):
        rows = await self._pool.fetch(
            "SELECT kind, target_id, factor FROM xp_multipliers WHERE guild_id = $1",
            gid,
        )
        snapshot = tuple((r["kind"], r["target_id"], r["factor"]) for r in rows)
        self._multipliers[gid] = snapshot
        return snapshot


class FakeCustomCommands:
    """Stand-in for the CustomCommands cog exposing its three per-guild caches.

    The real cog's ``save_command``/``delete_command`` pop the guild's entry
    from ``_cache`` (``{name: response}``) and ``_uses`` (``{name: uses}``),
    and drop every ``_cd`` (per-command cooldown clock) entry whose key's first
    element is that guild - see ``cogs/config/customcommands.py``.
    """

    def __init__(self):
        self._cache = {}
        self._uses = {}
        self._cd = {}


class FakeTemporaryRooms:
    """Stand-in for the TemporaryRooms cog: the two methods the invalidator drives.

    The real cog re-reads its hub list from settings (``_load_hubs``) and points
    the derived ``_hub_index`` at it (``_index_guild``) - the SAME pair
    ``cogs/system/events.py`` runs on a guild rejoin and the cog's ``_save_hubs``
    runs after a bot-side write. ``_index_guild`` here is a faithful copy of the
    real one (map by ``hub_channel_id``, drop the guild when empty) so the
    assertion is about real behaviour; ``_load_hubs`` also records whether the
    settings blob was ALREADY evicted when it was called, which is what pins the
    invalidator's ordering.
    """

    def __init__(self, hubs=None):
        self.hubs = list(hubs or [])
        self.loaded = []
        self._hub_index = {}

    async def _load_hubs(self, gid):
        self.loaded.append((gid, (settings._GUILD[0], gid) in settings._cache))
        return [dict(hub) for hub in self.hubs]

    def _index_guild(self, gid, hubs):
        mapping = {h["hub_channel_id"]: h for h in hubs if h.get("hub_channel_id")}
        if mapping:
            self._hub_index[gid] = mapping
        else:
            self._hub_index.pop(gid, None)


class FakeBot:
    def __init__(
        self,
        pool,
        modlog=None,
        starboard=None,
        automod=None,
        leveling=None,
        custom_commands=None,
        rooms=None,
    ):
        self.db_pool = pool
        self.prefixes = {}
        self.autoroles = {}
        self.muteroles = {}
        self._cogs = {}
        if modlog is not None:
            self._cogs["ModLog"] = modlog
        if starboard is not None:
            self._cogs["Starboard"] = starboard
        if automod is not None:
            self._cogs["AutoMod"] = automod
        if leveling is not None:
            self._cogs["Leveling"] = leveling
        if custom_commands is not None:
            self._cogs["CustomCommands"] = custom_commands
        if rooms is not None:
            self._cogs["TemporaryRooms"] = rooms
        # guild_id -> guild; the AutoMod invalidator pushes native rules for
        # guilds the bot is in (none by default).
        self.guilds_by_id = {}

    def get_guild(self, guild_id):
        return self.guilds_by_id.get(guild_id)

    def get_cog(self, name):
        return self._cogs.get(name)


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    """The tools.settings LRU is process-global; keep it from leaking across tests."""
    settings._cache.clear()
    yield
    settings._cache.clear()


def _payload(kind, guild_id):
    import json

    return json.dumps({"kind": kind, "guildId": str(guild_id)})


# ---------------------------------------------------------------------------
# _parse_payload: defensive parsing.
# ---------------------------------------------------------------------------


def test_parse_valid_numeric_string_guild_id():
    assert dashboard_sync._parse_payload(_payload("prefix", 100)) == ("prefix", 100)


def test_parse_valid_int_guild_id():
    import json

    assert dashboard_sync._parse_payload(
        json.dumps({"kind": "modlog", "guildId": 42})
    ) == ("modlog", 42)


@pytest.mark.parametrize(
    "payload",
    [
        "not json at all",
        "",
        "[1, 2, 3]",  # valid JSON but not an object
        "42",  # valid JSON but not an object
        '{"kind": "prefix"}',  # missing guildId
        '{"guildId": "100"}',  # missing kind
        '{"kind": "unknown", "guildId": "100"}',  # unknown kind
        '{"kind": "prefix", "guildId": "abc"}',  # non-numeric guild id
        '{"kind": "prefix", "guildId": null}',  # null guild id
        None,  # not even a string
        123,  # not a string
    ],
)
def test_parse_rejects_bad_payloads(payload):
    assert dashboard_sync._parse_payload(payload) is None


# ---------------------------------------------------------------------------
# dispatch: prefix / autorole / muterole re-read + set-or-pop.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind, cache_attr, pool_attr",
    [
        ("prefix", "prefixes", "prefixes"),
        ("autorole", "autoroles", "autorole"),
        ("muterole", "muteroles", "muterole"),
    ],
)
async def test_dispatch_sets_cache_from_db_row(kind, cache_attr, pool_attr):
    pool = SyncPool()
    bot = FakeBot(pool)
    # DB has an authoritative value for guild 100.
    row, expected = {
        "prefix": ("yo!", "yo!"),
        "autorole": ({"role_id": 555, "more": '["556"]'}, (555, 556)),
        "muterole": (555, 555),
    }[kind]
    getattr(pool, pool_attr)[100] = row

    handled = await dashboard_sync.dispatch(bot, _payload(kind, 100))

    assert handled == kind
    assert getattr(bot, cache_attr)[100] == expected


@pytest.mark.parametrize(
    "kind, cache_attr",
    [
        ("prefix", "prefixes"),
        ("autorole", "autoroles"),
        ("muterole", "muteroles"),
    ],
)
async def test_dispatch_pops_cache_when_db_empty(kind, cache_attr):
    pool = SyncPool()  # DB has no row for guild 100
    bot = FakeBot(pool)
    # Seed a stale in-memory value the dashboard just deleted from the DB.
    getattr(bot, cache_attr)[100] = "stale" if kind == "prefix" else 999

    handled = await dashboard_sync.dispatch(bot, _payload(kind, 100))

    assert handled == kind
    assert 100 not in getattr(bot, cache_attr)


# ---------------------------------------------------------------------------
# dispatch: modlog invalidation (pop the ModLog cog's _channels entry AND evict
# the settings LRU blob, since the dashboard also writes modlog_events there).
# ---------------------------------------------------------------------------


async def test_dispatch_modlog_pops_channels_entry():
    modlog = FakeModLog()
    modlog._channels[100] = 202  # negative/positive cached entry to evict
    bot = FakeBot(SyncPool(), modlog=modlog)

    handled = await dashboard_sync.dispatch(bot, _payload("modlog", 100))

    assert handled == "modlog"
    assert 100 not in modlog._channels


async def test_dispatch_modlog_evicts_settings_blob():
    # modlog_events lives in the guild_settings JSONB blob (served by the
    # tools.settings LRU, not the ModLog cog's _channels dict), so a
    # dashboard events-only change must evict it too or it never applies.
    modlog = FakeModLog()
    bot = FakeBot(SyncPool(), modlog=modlog)
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"modlog_events": ["join"]}

    handled = await dashboard_sync.dispatch(bot, _payload("modlog", 100))

    assert handled == "modlog"
    assert key not in settings._cache


async def test_dispatch_modlog_noop_without_cog():
    # No ModLog cog loaded: the _channels pop is skipped, but the settings
    # eviction is unconditional, and dispatch still reports handled.
    bot = FakeBot(SyncPool())
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"modlog_events": ["join"]}

    handled = await dashboard_sync.dispatch(bot, _payload("modlog", 100))

    assert handled == "modlog"
    assert key not in settings._cache


# ---------------------------------------------------------------------------
# dispatch: welcome invalidation (evict the settings LRU blob for the guild).
# ---------------------------------------------------------------------------


async def test_dispatch_welcome_evicts_settings_blob():
    bot = FakeBot(SyncPool())
    # Seed the process-global settings cache with a stale guild blob.
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"welcome": {"channel_id": 201, "enabled": True}}
    assert key in settings._cache

    handled = await dashboard_sync.dispatch(bot, _payload("welcome", 100))

    assert handled == "welcome"
    # Evicted: the next settings.get_guild would re-read the authoritative row.
    assert key not in settings._cache


async def test_dispatch_twitch_evicts_settings_blob():
    bot = FakeBot(SyncPool())
    # The Twitch go-live config lives in the SAME settings LRU blob (key
    # 'twitch'); a dashboard write must evict it so the next go-live re-reads it.
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"twitch": {"enabled": True, "channel_id": 201}}
    assert key in settings._cache

    handled = await dashboard_sync.dispatch(bot, _payload("twitch", 100))

    assert handled == "twitch"
    assert key not in settings._cache


# ---------------------------------------------------------------------------
# dispatch: tickets_config invalidation (lot T3).
#
# The six tickets_* keys ride the SAME guild_settings blob as welcome/automod/
# music_*, and the ticket panel BUTTON re-reads them through tools.settings on
# every click - so the eviction is the whole bridge, and one notification has to
# cover all six keys because they share one row.
# ---------------------------------------------------------------------------


async def test_dispatch_tickets_config_evicts_settings_blob():
    bot = FakeBot(SyncPool())
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {
        "tickets_panel_channel": 201,
        "tickets_max_open_per_user": 3,
        "welcome": {"enabled": True},
    }
    assert key in settings._cache

    handled = await dashboard_sync.dispatch(bot, _payload("tickets_config", 100))

    assert handled == "tickets_config"
    # The WHOLE blob goes, which is what makes one notification enough for the
    # six keys - and harmless for the neighbours, since the LRU is read-through.
    assert key not in settings._cache


def test_tickets_config_is_guild_scoped_not_user_scoped():
    """A tickets_config payload carrying userId is rejected, never guessed."""
    import json

    assert "tickets_config" not in dashboard_sync.USER_KINDS
    assert dashboard_sync._parse_payload(
        json.dumps({"kind": "tickets_config", "guildId": "100"})
    ) == ("tickets_config", 100)
    assert (
        dashboard_sync._parse_payload(
            json.dumps({"kind": "tickets_config", "userId": "100"})
        )
        is None
    )


# ---------------------------------------------------------------------------
# dispatch: starboard invalidation (refresh the Starboard cog's _config entry).
# ---------------------------------------------------------------------------


async def test_dispatch_starboard_sets_config_from_db_row():
    pool = SyncPool()
    pool.starboard[100] = (555, 7)  # authoritative (channel_id, threshold)
    sb = FakeStarboard()
    bot = FakeBot(pool, starboard=sb)

    handled = await dashboard_sync.dispatch(bot, _payload("starboard", 100))

    assert handled == "starboard"
    # Mirrors the cog's own _apply_set: the tuple lands in _config.
    assert sb._config[100] == (555, 7)


async def test_dispatch_starboard_sets_none_when_db_empty():
    # DB has no starboard row (a dashboard "disable" deleted it): the negative
    # cache must store None, exactly as the cog's starboard_disable does.
    pool = SyncPool()
    sb = FakeStarboard()
    sb._config[100] = (999, 3)  # stale value the dashboard just deleted
    bot = FakeBot(pool, starboard=sb)

    handled = await dashboard_sync.dispatch(bot, _payload("starboard", 100))

    assert handled == "starboard"
    assert sb._config[100] is None


async def test_dispatch_starboard_noop_without_cog():
    # No Starboard cog loaded: safe no-op, still reports handled.
    bot = FakeBot(SyncPool())
    handled = await dashboard_sync.dispatch(bot, _payload("starboard", 100))
    assert handled == "starboard"


# ---------------------------------------------------------------------------
# dispatch: automod invalidation (BOTH stores - the cog's _settings table cache
# AND the tools.settings LRU blob for the JSONB keys).
# ---------------------------------------------------------------------------


async def test_dispatch_automod_refreshes_both_stores():
    # DB has authoritative automod-table booleans for guild 100...
    pool = SyncPool()
    pool.automod[100] = {"antilink": True, "antispam": False}
    am = FakeAutoMod()
    am._settings[100] = {"antilink": False, "antispam": False}  # stale
    bot = FakeBot(pool, automod=am)
    # ...and a stale JSONB blob sits in the settings LRU (antiinvite/action/etc).
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"antiinvite": True, "automod_action": "kick"}

    handled = await dashboard_sync.dispatch(bot, _payload("automod", 100))

    assert handled == "automod"
    # Store 1: the cog's table cache is refreshed with the re-read row.
    assert am._settings[100] == {"antilink": True, "antispam": False}
    # Store 2: the JSONB blob is evicted so the next get_guild re-reads it.
    assert key not in settings._cache


async def test_dispatch_automod_sets_none_when_table_empty():
    # No automod row (dashboard saved both toggles off, which upserts a row -
    # but a guild that never had one reads None): the negative cache stores None,
    # exactly as get_settings does on a cold miss.
    pool = SyncPool()
    am = FakeAutoMod()
    am._settings[100] = {"antilink": True, "antispam": True}  # stale
    bot = FakeBot(pool, automod=am)

    handled = await dashboard_sync.dispatch(bot, _payload("automod", 100))

    assert handled == "automod"
    assert am._settings[100] is None


async def test_dispatch_automod_evicts_settings_blob_without_cog():
    # No AutoMod cog loaded: the JSONB eviction is UNCONDITIONAL (the blob is
    # cached independently of the cog object), and dispatch still reports handled.
    bot = FakeBot(SyncPool())
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"automod_exempt_roles": [1, 2, 3]}

    handled = await dashboard_sync.dispatch(bot, _payload("automod", 100))

    assert handled == "automod"
    assert key not in settings._cache


# ---------------------------------------------------------------------------
# dispatch: leveling invalidation (refresh ALL THREE Leveling cog caches via
# the cog's own public refresh hooks).
# ---------------------------------------------------------------------------


async def test_dispatch_leveling_refreshes_all_three_caches():
    pool = SyncPool()
    pool.level_config[100] = {"enabled": True}
    pool.level_no_xp[100] = [{"kind": "role", "target_id": 7}]
    pool.xp_multipliers[100] = [{"kind": "global", "target_id": 0, "factor": 2.0}]
    lv = FakeLeveling(pool)
    # Seed stale caches the dashboard just changed, to prove they are overwritten.
    lv._configs[100] = {"enabled": False}
    lv._no_xp[100] = frozenset()
    lv._multipliers[100] = ()
    bot = FakeBot(pool, leveling=lv)

    handled = await dashboard_sync.dispatch(bot, _payload("leveling", 100))

    assert handled == "leveling"
    # Each of the three caches is refreshed from the authoritative DB rows.
    assert lv._configs[100] == {"enabled": True}
    assert lv._no_xp[100] == frozenset({("role", 7)})
    assert lv._multipliers[100] == (("global", 0, 2.0),)


async def test_dispatch_leveling_pops_config_when_disabled():
    # No level_config row (dashboard turned leveling off / deleted the row): the
    # config mirror drops the guild, exactly as refresh_guild_config does.
    pool = SyncPool()
    lv = FakeLeveling(pool)
    lv._configs[100] = {"enabled": True}  # stale
    bot = FakeBot(pool, leveling=lv)

    handled = await dashboard_sync.dispatch(bot, _payload("leveling", 100))

    assert handled == "leveling"
    assert 100 not in lv._configs


async def test_dispatch_leveling_noop_without_cog():
    # No Leveling cog loaded: safe no-op, still reports handled.
    bot = FakeBot(SyncPool())
    handled = await dashboard_sync.dispatch(bot, _payload("leveling", 100))
    assert handled == "leveling"


# ---------------------------------------------------------------------------
# dispatch: warn_escalation invalidation (evict the settings LRU blob).
# ---------------------------------------------------------------------------


async def test_dispatch_warn_escalation_evicts_settings_blob():
    bot = FakeBot(SyncPool())
    # Seed the process-global settings cache with a stale policy for guild 100.
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {
        "warn_escalation": [{"threshold": 3, "action": "kick", "duration": None}]
    }
    assert key in settings._cache

    handled = await dashboard_sync.dispatch(bot, _payload("warn_escalation", 100))

    assert handled == "warn_escalation"
    # Evicted: the next settings.get_guild would re-read the authoritative row.
    assert key not in settings._cache


# ---------------------------------------------------------------------------
# dispatch: verify_role invalidation (evict the settings LRU blob).
# ---------------------------------------------------------------------------


async def test_dispatch_verify_role_evicts_settings_blob():
    bot = FakeBot(SyncPool())
    # Seed the process-global settings cache with a stale verify_role for guild 100.
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"verify_role": 555}
    assert key in settings._cache

    handled = await dashboard_sync.dispatch(bot, _payload("verify_role", 100))

    assert handled == "verify_role"
    # Evicted: the next settings.get_guild would re-read the authoritative row,
    # so the verify_button view grants the freshly-configured role on its very
    # next click instead of a stale one.
    assert key not in settings._cache


# ---------------------------------------------------------------------------
# dispatch: locale invalidation (evict the settings LRU blob).
# ---------------------------------------------------------------------------


async def test_dispatch_locale_evicts_settings_blob():
    bot = FakeBot(SyncPool())
    # Seed the process-global settings cache with a stale locale for guild 100.
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"locale": "fr"}
    assert key in settings._cache

    handled = await dashboard_sync.dispatch(bot, _payload("locale", 100))

    assert handled == "locale"
    # Evicted: the next settings.get_guild would re-read the authoritative row.
    assert key not in settings._cache


# ---------------------------------------------------------------------------
# dispatch: rank_card invalidation (drop the Leveling cog's cached card style so
# the next /rank re-reads the row the dashboard just wrote - RC1).
# ---------------------------------------------------------------------------


class FakeRankCardLeveling:
    """Stand-in exposing only the hook the invalidator uses."""

    def __init__(self):
        self.invalidated = []

    def invalidate_rank_card(self, guild_id):
        self.invalidated.append(guild_id)


async def test_dispatch_rank_card_evicts_the_cached_style():
    cog = FakeRankCardLeveling()
    bot = FakeBot(SyncPool(), leveling=cog)

    handled = await dashboard_sync.dispatch(bot, _payload("rank_card", 100))

    assert handled == "rank_card"
    assert cog.invalidated == [100]
    # A style eviction is pure in-memory work: no DB round trip per notification.
    assert not bot.db_pool.calls


async def test_dispatch_rank_card_noop_without_cog():
    bot = FakeBot(SyncPool())
    handled = await dashboard_sync.dispatch(bot, _payload("rank_card", 100))
    assert handled == "rank_card"


async def test_dispatch_rank_card_noop_without_the_hook():
    """An older/partial Leveling cog must not take the listener down."""
    bot = FakeBot(SyncPool(), leveling=object())
    handled = await dashboard_sync.dispatch(bot, _payload("rank_card", 100))
    assert handled == "rank_card"


# ---------------------------------------------------------------------------
# dispatch: custom_commands invalidation (drop _cache/_uses/_cd for the guild,
# mirroring CustomCommands.save_command/delete_command's own writes).
# ---------------------------------------------------------------------------


async def test_dispatch_custom_commands_drops_cache_and_uses():
    cc = FakeCustomCommands()
    cc._cache[100] = {"rules": {"type": "text", "content": "old"}}  # stale
    cc._uses[100] = {"rules": 3}  # stale
    bot = FakeBot(SyncPool(), custom_commands=cc)

    handled = await dashboard_sync.dispatch(bot, _payload("custom_commands", 100))

    assert handled == "custom_commands"
    assert 100 not in cc._cache
    assert 100 not in cc._uses


async def test_dispatch_custom_commands_drops_only_this_guilds_cooldowns():
    cc = FakeCustomCommands()
    # (guild_id, name, user_id) -> expiry, mirroring the cog's _cd shape.
    cc._cd[(100, "rules", 1)] = 999.0
    cc._cd[(100, "welcome", 2)] = 999.0
    cc._cd[(200, "other", 3)] = 999.0  # a DIFFERENT guild's cooldown: must survive
    bot = FakeBot(SyncPool(), custom_commands=cc)

    handled = await dashboard_sync.dispatch(bot, _payload("custom_commands", 100))

    assert handled == "custom_commands"
    assert (100, "rules", 1) not in cc._cd
    assert (100, "welcome", 2) not in cc._cd
    assert (200, "other", 3) in cc._cd


async def test_dispatch_custom_commands_noop_without_cog():
    # No CustomCommands cog loaded: safe no-op, still reports handled.
    bot = FakeBot(SyncPool())
    handled = await dashboard_sync.dispatch(bot, _payload("custom_commands", 100))
    assert handled == "custom_commands"


# ---------------------------------------------------------------------------
# dispatch: autorooms invalidation (evict the settings LRU blob AND rebuild the
# TemporaryRooms cog's derived _hub_index, which the voice event consults).
# ---------------------------------------------------------------------------


def _hub(hub_id="abc12345", hub_channel_id=555, label="Ranked"):
    """A normalised hub dict, in the shape tools/autoroom.default_hub produces."""
    return {
        "id": hub_id,
        "label": label,
        "category_id": 444,
        "hub_channel_id": hub_channel_id,
        "template": "{user}'s room",
        "user_limit": 4,
        "max_rooms": 20,
        "private": False,
    }


async def test_dispatch_autorooms_evicts_settings_blob():
    # The hub list lives in the guild_settings JSONB key 'autorooms', served by
    # the tools.settings LRU, so a dashboard hub edit must evict it or the cog's
    # next _load_hubs would re-serve the stale list.
    rooms = FakeTemporaryRooms()
    bot = FakeBot(SyncPool(), rooms=rooms)
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"autorooms": [_hub()]}
    assert key in settings._cache

    handled = await dashboard_sync.dispatch(bot, _payload("autorooms", 100))

    assert handled == "autorooms"
    assert key not in settings._cache


async def test_dispatch_autorooms_rebuilds_hub_index():
    # Evicting the blob is not enough: _hub_index is a DERIVED cache the voice
    # event reads on every join and that is only ever rewritten by _index_guild.
    hub = _hub(hub_channel_id=555)
    rooms = FakeTemporaryRooms(hubs=[hub])
    rooms._hub_index[100] = {999: _hub(hub_id="stale999", hub_channel_id=999)}
    bot = FakeBot(SyncPool(), rooms=rooms)
    settings._cache[(settings._GUILD[0], 100)] = {"autorooms": [_hub()]}

    handled = await dashboard_sync.dispatch(bot, _payload("autorooms", 100))

    assert handled == "autorooms"
    # Re-read exactly once, and only AFTER the eviction - a rebuild before it
    # would just re-index the stale blob.
    assert rooms.loaded == [(100, False)]
    # The stale trigger channel is gone; the index now points at the fresh hub.
    assert rooms._hub_index[100] == {555: hub}


async def test_dispatch_autorooms_drops_index_when_no_hubs_left():
    # The dashboard removed the guild's last hub: _index_guild pops the guild so
    # on_voice_state_update costs zero work again (the cog's own contract).
    rooms = FakeTemporaryRooms(hubs=[])
    rooms._hub_index[100] = {555: _hub()}
    bot = FakeBot(SyncPool(), rooms=rooms)

    handled = await dashboard_sync.dispatch(bot, _payload("autorooms", 100))

    assert handled == "autorooms"
    assert 100 not in rooms._hub_index


async def test_dispatch_autorooms_noop_without_cog():
    # No TemporaryRooms cog loaded: the index rebuild is skipped, but the
    # settings eviction is unconditional, and dispatch still reports handled.
    bot = FakeBot(SyncPool())
    key = (settings._GUILD[0], 100)
    settings._cache[key] = {"autorooms": [_hub()]}

    handled = await dashboard_sync.dispatch(bot, _payload("autorooms", 100))

    assert handled == "autorooms"
    assert key not in settings._cache


# ---------------------------------------------------------------------------
# dispatch: malformed / unknown payloads are ignored (no cache mutation).
# ---------------------------------------------------------------------------


async def test_dispatch_ignores_unknown_kind():
    pool = SyncPool()
    bot = FakeBot(pool)
    handled = await dashboard_sync.dispatch(
        bot, '{"kind": "banword", "guildId": "100"}'
    )
    assert handled is None
    assert not pool.calls  # no DB read attempted


async def test_dispatch_ignores_malformed_json():
    pool = SyncPool()
    bot = FakeBot(pool)
    handled = await dashboard_sync.dispatch(bot, "definitely-not-json")
    assert handled is None
    assert not pool.calls


async def test_dispatch_swallows_invalidator_error():
    """A DB error inside an invalidator is logged and swallowed (returns None)."""

    class BoomPool(SyncPool):
        async def fetchval(self, query, *args):
            raise RuntimeError("db down")

    bot = FakeBot(BoomPool())
    # Must not raise; a bad notification can never take down the listener.
    handled = await dashboard_sync.dispatch(bot, _payload("prefix", 100))
    assert handled is None


# ---------------------------------------------------------------------------
# Invalidator/kind registry stays in sync.
# ---------------------------------------------------------------------------


def test_valid_kinds_match_invalidators():
    assert set(dashboard_sync._INVALIDATORS) == set(dashboard_sync.VALID_KINDS)
    assert dashboard_sync.VALID_KINDS == {
        "prefix",
        "autorole",
        "modlog",
        "muterole",
        "welcome",
        "starboard",
        "automod",
        "leveling",
        "rank_card",
        "warn_escalation",
        "verify_role",
        "locale",
        "custom_commands",
        "twitch",
        "autorooms",
        "music_config",
        "tickets_config",
        "user_settings",
    }


# ---------------------------------------------------------------------------
# user_settings: the ONE user-scoped kind.
#
# tools.settings treats its LRU as AUTHORITATIVE for this single-process bot, so
# a dashboard write straight into user_settings is invisible here until that
# user's blob is evicted (cap 8192) -- the user flips a preference on the web,
# sees it saved, and the bot keeps the old behaviour. These pin the bridge that
# closes it, and pin that the scope cannot be confused with a guild's.
# ---------------------------------------------------------------------------


def test_parse_user_kind_reads_user_id_not_guild_id():
    import json

    assert dashboard_sync._parse_payload(
        json.dumps({"kind": "user_settings", "userId": "77"})
    ) == ("user_settings", 77)


@pytest.mark.parametrize(
    "payload",
    [
        # A user kind carrying only guildId must NOT fall back to it: that would
        # invalidate a user blob keyed by somebody's GUILD id.
        '{"kind": "user_settings", "guildId": "100"}',
        '{"kind": "user_settings", "userId": "abc"}',
        '{"kind": "user_settings", "userId": null}',
        '{"kind": "user_settings"}',
        # ...and the reverse: a guild kind must not accept a userId.
        '{"kind": "prefix", "userId": "100"}',
    ],
)
def test_parse_rejects_cross_scope_payloads(payload):
    assert dashboard_sync._parse_payload(payload) is None


@pytest.mark.asyncio
async def test_dispatch_user_settings_evicts_only_that_user():
    pool = SyncPool()
    bot = FakeBot(pool)
    # Two users cached, plus a guild blob that must be left alone.
    settings._cache[("user_settings", 77)] = {"levelup_ping": False}
    settings._cache[("user_settings", 88)] = {"levelup_ping": True}
    settings._cache[("guild_settings", 77)] = {"locale": "fr"}

    import json

    handled = await dashboard_sync.dispatch(
        bot, json.dumps({"kind": "user_settings", "userId": "77"})
    )

    assert handled == "user_settings"
    assert ("user_settings", 77) not in settings._cache  # dropped
    assert ("user_settings", 88) in settings._cache  # other user untouched
    assert ("guild_settings", 77) in settings._cache  # same id, other scope
