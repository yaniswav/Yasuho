"""The owner DMs about broken music (cogs/system/ops_alerts.py).

Events are built from raw Lavalink payloads through sonolink's own classes. The
loop is driven through its raw ``.coro``, so no background task ever starts.
"""

import asyncio
import logging
import re
import types
from collections import Counter

import pytest

from cogs.system import ops_alerts
from tools import music_health, music_usage
from tools.music_health import NODE, TRACKS, VOICE

GUILD_ID = 987654321
SECRETS = ("SecretGuild", str(GUILD_ID), "SecretTrack", "SecretError", "secret-room")


class _Clock:
    now = 50_000.0

    def __call__(self):
        return self.now


class _Owner:
    def __init__(self):
        self.sent = []
        self.attempts = 0
        self.broken = False

    async def send(self, text):
        self.attempts += 1
        if self.broken:
            raise RuntimeError("cannot DM")
        self.sent.append(text)


def _node(connected=True):
    return types.SimpleNamespace(
        id="main", is_connected=connected, is_connecting=not connected
    )


@pytest.fixture
def env(monkeypatch):
    """A cog, its owner and a clock both the cog and the health logic read."""
    clock = _Clock()
    health = music_health.MusicHealth(
        clock=clock, wall=lambda: 1_700_000_000 + clock.now
    )
    monkeypatch.setattr(music_health, "health", health)
    monkeypatch.setattr(ops_alerts.tasks.Loop, "start", lambda self: None)
    owner = _Owner()
    bot = types.SimpleNamespace(
        owner_id=1,
        get_user=lambda user_id: owner,
        sl_client=types.SimpleNamespace(nodes=[_node()]),
    )
    cog = ops_alerts.OpsAlerts(bot)
    cog._clock = clock

    async def tick(times=1):
        for _ in range(times):
            clock.now += ops_alerts.CHECK_INTERVAL
            await ops_alerts.OpsAlerts.check_music.coro(cog)

    return types.SimpleNamespace(
        cog=cog, bot=bot, owner=owner, health=health, clock=clock, tick=tick
    )


def _fail(env, kind):
    for _ in range(music_health.THRESHOLDS[kind]):
        env.health.failed(kind)


# --- open and recovery ------------------------------------------------------


@pytest.mark.parametrize(
    "kind, failures, hint",
    [(VOICE, 2, "outbound UDP"), (TRACKS, 3, "YouTube source")],
)
async def test_one_dm_when_it_opens_and_one_when_it_is_over(
    env, caplog, kind, failures, hint
):
    since = int(env.health._wall())
    with caplog.at_level(logging.WARNING, logger=ops_alerts.log.name):
        _fail(env, kind)
        await env.tick()
        env.health.failed(kind)
        await env.tick(5)
        (opened,) = env.owner.sent
        env.health.recovered(kind)
        await env.tick(5)

    assert f"{failures} failures in a row since <t:{since}:f>" in opened
    assert hint in opened
    assert len(env.owner.sent) == 2
    assert "Music is back" in env.owner.sent[1]
    lines = [r.getMessage() for r in caplog.records]
    assert [line.split(" failures")[0] for line in lines] == [
        f"OPS-ALERT kind={kind} state=open",
        f"OPS-ALERT kind={kind} state=closed",
    ]


async def test_below_the_threshold_nothing_is_sent(env):
    env.health.failed(VOICE)
    env.health.failed(TRACKS)
    env.health.failed(TRACKS)
    await env.tick(3)
    assert env.owner.attempts == 0


async def test_an_incident_over_between_two_ticks_is_told_in_order(env):
    _fail(env, VOICE)
    env.health.recovered(VOICE)
    await env.tick()
    assert ["broken" in text for text in env.owner.sent] == [True, False]


# --- cooldown ---------------------------------------------------------------


async def test_repeats_within_the_cooldown_are_only_counted(env, caplog):
    _fail(env, VOICE)
    env.health.recovered(VOICE)
    await env.tick()
    env.owner.sent.clear()
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger=ops_alerts.log.name):
        for _ in range(2):
            _fail(env, VOICE)
            await env.tick()
            env.health.recovered(VOICE)
            await env.tick()
    assert env.owner.sent == []
    assert len([r for r in caplog.records if "OPS-ALERT kind=voice" in r.message]) == 4

    # Another kind has its own cooldown.
    _fail(env, TRACKS)
    await env.tick()
    assert len(env.owner.sent) == 1
    assert "not reported" not in env.owner.sent.pop()

    env.clock.now += ops_alerts.COOLDOWN
    _fail(env, VOICE)
    await env.tick()
    assert "not reported: 2" in env.owner.sent[0]


async def test_a_repeat_that_outlasts_the_cooldown_is_reported(env):
    """Broken again an hour after an alert, and for three weeks this time."""
    _fail(env, VOICE)
    env.health.recovered(VOICE)
    await env.tick()
    env.owner.sent.clear()
    _fail(env, VOICE)
    await env.tick(10)
    assert env.owner.sent == []
    env.clock.now += ops_alerts.COOLDOWN
    await env.tick(10)
    assert len(env.owner.sent) == 1


# --- failed delivery --------------------------------------------------------


async def test_a_failed_delivery_is_retried_within_the_bound(env):
    env.owner.broken = True
    _fail(env, VOICE)
    tries = len(ops_alerts.RETRY_TICKS) + 1
    await env.tick(sum(ops_alerts.RETRY_TICKS) + 1)
    assert env.owner.attempts == tries
    await env.tick(ops_alerts.GIVE_UP_TICKS - 1)
    assert env.owner.attempts == tries, "it gave up"

    # Still broken hours later: worth another round.
    env.owner.broken = False
    await env.tick()
    assert len(env.owner.sent) == 1


async def test_a_delivery_that_recovers_sends_one_dm(env):
    env.owner.broken = True
    _fail(env, VOICE)
    await env.tick(2)
    env.owner.broken = False
    await env.tick(10)
    assert len(env.owner.sent) == 1


async def test_an_alert_nobody_received_gets_no_recovery_but_is_counted(env):
    env.owner.broken = True
    _fail(env, VOICE)
    await env.tick(sum(ops_alerts.RETRY_TICKS) + 1)
    env.owner.broken = False
    env.health.recovered(VOICE)
    await env.tick(3)
    assert env.owner.sent == []

    _fail(env, VOICE)
    await env.tick()
    assert "not reported: 1" in env.owner.sent[0]


async def test_an_undelivered_recovery_is_dropped_after_its_retries(env):
    _fail(env, VOICE)
    await env.tick()
    env.owner.broken = True
    env.health.recovered(VOICE)
    await env.tick(100)
    assert env.owner.attempts == 1 + len(ops_alerts.RETRY_TICKS) + 1
    assert env.cog._alerts[VOICE] == []


# --- the node ---------------------------------------------------------------


async def test_the_node_must_be_down_five_ticks_in_a_row(env):
    nodes = env.bot.sl_client.nodes
    nodes[:] = [_node(False)]
    await env.tick(4)
    nodes[:] = [_node(True)]
    await env.tick()
    nodes[:] = [_node(False)]
    await env.tick(4)
    assert env.owner.sent == []
    await env.tick()
    assert "Lavalink container" in env.owner.sent[0]
    nodes[:] = [_node(True)]
    await env.tick(3)
    assert len(env.owner.sent) == 2


async def test_one_connected_node_is_enough(env):
    env.bot.sl_client.nodes = [_node(False), _node(True)]
    await env.tick(10)
    assert env.owner.sent == []


@pytest.mark.parametrize("client", [None, types.SimpleNamespace(nodes=[])])
async def test_without_a_client_or_a_node_there_is_nothing_to_watch(env, client):
    env.bot.sl_client = client
    await env.tick(10)
    del env.bot.sl_client
    await env.tick(10)
    assert env.owner.attempts == 0


# --- the loop ---------------------------------------------------------------


async def test_the_tick_survives_an_error(env, monkeypatch):
    def _boom(client):
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(ops_alerts.botstats_health, "node_states", _boom)
        await env.tick()
    _fail(env, VOICE)
    await env.tick()
    assert len(env.owner.sent) == 1


async def test_the_loop_waits_for_ready_and_stops_with_the_cog(monkeypatch):
    waiting = asyncio.Event()

    async def wait_until_ready():
        waiting.set()
        await asyncio.Event().wait()

    cog = ops_alerts.OpsAlerts(types.SimpleNamespace(wait_until_ready=wait_until_ready))
    task = cog.check_music.get_task()
    await asyncio.wait_for(waiting.wait(), 1)
    assert cog._ticks == 0
    cog.cog_unload()
    await asyncio.wait([task], timeout=1)
    assert task.done()


# --- the sonolink events ----------------------------------------------------


@pytest.fixture
def lavalink(env):
    """Feeds raw Lavalink messages to the cog the way sonolink does."""
    msgspec = pytest.importorskip("msgspec")
    models = pytest.importorskip("sonolink.gateway.event_models")
    receive = pytest.importorskip("sonolink.gateway.schemas.receive")
    events = pytest.importorskip("sonolink.gateway.schemas.events")
    enums = pytest.importorskip("sonolink.gateway.enums")

    player = types.SimpleNamespace(
        guild=types.SimpleNamespace(id=GUILD_ID, name="SecretGuild"),
        channel=types.SimpleNamespace(name="secret-room"),
        current=object(),
        paused=False,
    )
    players = {GUILD_ID: player}
    node = types.SimpleNamespace(client=None, get_player=players.get)
    track = {
        "encoded": "abc",
        "info": {
            "identifier": "id",
            "isSeekable": True,
            "author": "someone",
            "length": 200000,
            "isStream": False,
            "position": 0,
            "title": "SecretTrack",
            "uri": None,
            "artworkUrl": None,
            "isrc": None,
            "sourceName": "youtube",
        },
        "pluginInfo": {},
        "userData": {},
    }

    async def start():
        payload = msgspec.convert({"track": track}, events.TrackStartEvent)
        await env.cog.on_sonolink_track_start(
            player, models.TrackStartEvent(payload, node)
        )

    async def end(reason="finished"):
        payload = msgspec.convert(
            {"track": track, "reason": reason}, events.TrackEndEvent
        )
        await env.cog.on_sonolink_track_end(player, models.TrackEndEvent(payload, node))

    async def exception():
        payload = msgspec.convert(
            {
                "track": track,
                "exception": {
                    "message": "SecretError",
                    "severity": "common",
                    "cause": "SecretError",
                    "causeStackTrace": "SecretError",
                },
            },
            events.TrackExceptionEvent,
        )
        await env.cog.on_sonolink_track_exception(
            player, models.TrackExceptionEvent(payload, node)
        )

    async def disconnect():
        payload = events.PlayerDisconnectEvent(
            trigger=enums.DisconnectTriggerType.ERROR, extra_data=TimeoutError()
        )
        await env.cog.on_sonolink_player_disconnect(player, payload)

    async def update(*positions, connected=True):
        for position in positions:
            env.clock.now += 5
            payload = msgspec.convert(
                {
                    "guildId": str(GUILD_ID),
                    "state": {
                        "time": 1,
                        "position": position,
                        "connected": connected,
                        "ping": 12,
                    },
                },
                receive.PlayerUpdateEvent,
            )
            await env.cog.on_sonolink_player_update(
                models.PlayerUpdateEvent(payload, node)
            )

    return types.SimpleNamespace(
        player=player,
        players=players,
        start=start,
        end=end,
        exception=exception,
        disconnect=disconnect,
        update=update,
    )


async def test_the_silent_sessions_of_the_incident_reach_the_owner(env, lavalink):
    """2026-11-25: connected, a track accepted, and a position stuck at 0."""
    for _ in range(2):
        await lavalink.start()
        await lavalink.update(*[0] * 7)
        await lavalink.end("stopped")
        await lavalink.disconnect()
    await env.tick()
    assert len(env.owner.sent) == 1

    await lavalink.start()
    await lavalink.update(0, 5000, 10000)
    await env.tick()
    assert "Music is back" in env.owner.sent[1]


@pytest.mark.parametrize("asked", [True, False])
async def test_only_a_members_session_is_counted_heard_and_once(env, lavalink, asked):
    stats = types.SimpleNamespace(music=Counter())
    env.bot.get_cog = lambda name: stats if name == "BotStats" else None
    if asked:
        lavalink.player.start_endings = music_usage.ENDINGS

    await lavalink.start()
    await lavalink.update(0, 0, 0)
    assert not stats.music  # accepted, but silent
    for _ in range(2):
        await lavalink.start()
        await lavalink.update(0, 5000, 10000)

    assert [outcome for _day, outcome in stats.music.elements()] == ["heard"] * asked


async def test_failing_tracks_reach_the_owner_with_nothing_private(
    env, lavalink, caplog
):
    with caplog.at_level(logging.DEBUG, logger=ops_alerts.log.name):
        for _ in range(3):
            await lavalink.start()
            await lavalink.exception()
            await lavalink.end("loadFailed")
        await env.tick()
        await lavalink.start()
        await lavalink.update(0, 5000, 10000)
        await env.tick()
    assert len(env.owner.sent) == 2
    said = "\n".join(env.owner.sent + [r.getMessage() for r in caplog.records])
    assert not [secret for secret in SECRETS if secret in said]


@pytest.mark.parametrize("kind", [VOICE, TRACKS, NODE])
def test_the_texts_hold_nothing_but_counts_and_timestamps(kind):
    incident = music_health.Streak(kind, since=1700000000, failures=9, over=1700000500)
    for text in (ops_alerts.alert_text(incident, 4), ops_alerts.recovery_text(incident)):
        assert "@" not in text and "://" not in text
        rest = re.sub(r"<t:17000000\d\d:[fR]>|<t:1700000500:f>", "", text)
        assert not re.search(r"\d{5,}", rest)
        assert len(text) < 500


async def test_a_paused_or_idle_player_is_not_silent(env, lavalink):
    await lavalink.start()
    lavalink.player.paused = True
    await lavalink.update(*[0] * 20)
    lavalink.player.paused = False
    lavalink.player.current = None
    await lavalink.update(*[0] * 20)
    assert env.health.failures(VOICE) == 0


async def test_the_entry_goes_with_the_player(env, lavalink):
    await lavalink.start()
    assert env.health._sessions
    await lavalink.end()
    assert not env.health._sessions

    await lavalink.start()
    await lavalink.disconnect()
    assert not env.health._sessions

    # An update for a player sonolink already dropped creates nothing.
    await lavalink.start()
    lavalink.players.clear()
    await lavalink.update(0)
    assert not env.health._sessions


async def test_raw_lavalink_updates_reach_the_listener_through_sonolink(env, lavalink):
    """The whole path: websocket payload, sonolink's router, event name, listener."""
    from sonolink.gateway.node._events import EventRouter

    dispatched = []
    node = types.SimpleNamespace(get_player=lavalink.players.get)
    node._client = types.SimpleNamespace(
        _dispatch=lambda name, *args: dispatched.append((f"on_sonolink_{name}", args))
    )
    lavalink.player._update_state = lambda state: None
    listeners = dict(env.cog.get_listeners())

    async def receive_updates(*positions):
        for position in positions:
            env.clock.now += 5
            state = {"time": 1, "position": position, "connected": True, "ping": 12}
            await EventRouter(node).handle_player_update(
                {"op": "playerUpdate", "guildId": str(GUILD_ID), "state": state}
            )
            name, args = dispatched.pop()
            await listeners[name](*args)

    for _ in range(2):
        await lavalink.start()
        await receive_updates(*[0] * 7)
    assert env.health.failures(VOICE) == 2
    await lavalink.start()
    await receive_updates(0, 5000, 10000)
    assert env.health.failures(VOICE) == 0
