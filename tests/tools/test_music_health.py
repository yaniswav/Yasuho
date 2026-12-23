"""The failure streaks behind the owner's music alerts (tools/music_health.py).

Pure logic: the clock is a number the tests move by hand.
"""

import types

import pytest

from tools import music_health
from tools.music_health import NODE, SILENT_AFTER, TRACKS, VOICE

GUILD = 1


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def health(clock):
    return music_health.MusicHealth(clock=clock, wall=lambda: clock.now + 1e9)


def _report(health, clock, positions, *, guild=GUILD, playing=True, every=5):
    """Feed raw positions the way Lavalink does, one every few seconds."""
    for position in positions:
        clock.now += every
        health.position_reported(guild, position, playing=playing)


# --- streaks and thresholds -------------------------------------------------


@pytest.mark.parametrize("kind, threshold", [(VOICE, 2), (TRACKS, 3), (NODE, 5)])
def test_an_incident_opens_exactly_at_its_threshold(health, clock, kind, threshold):
    first = clock() + 1e9
    for _ in range(threshold - 1):
        health.failed(kind)
        clock.now += 86400  # days apart: only the row counts, not the rate
    assert health.take_incidents() == []

    health.failed(kind)
    (incident,) = health.take_incidents()
    assert (incident.kind, incident.failures, incident.since) == (
        kind,
        threshold,
        first,
    )
    assert incident.over is None

    # One incident however long it lasts, but its count keeps growing.
    health.failed(kind)
    assert health.take_incidents() == []
    assert incident.failures == threshold + 1


def test_an_incident_over_before_anyone_looked_is_still_reported(health):
    health.failed(VOICE)
    health.failed(VOICE)
    health.recovered(VOICE)

    (incident,) = health.take_incidents()
    assert incident.over is not None


def test_node_checks_count_in_a_row_and_drop_the_sessions(health):
    health.track_started(GUILD)
    for _ in range(4):
        health.node_checked(False)
    assert health._sessions == {}
    health.node_checked(True)
    for _ in range(4):
        health.node_checked(False)
    assert health.take_incidents() == []
    health.node_checked(False)
    assert len(health.take_incidents()) == 1


# --- proof of playback ------------------------------------------------------


def _with_failures(health):
    health.failed(VOICE)
    health.failed(TRACKS)
    health.failed(TRACKS)


def test_two_advances_in_a_row_reset_both_streaks(health, clock):
    _with_failures(health)
    health.failed(NODE)
    health.track_started(GUILD)
    _report(health, clock, [0, 5000, 10000])
    assert health.failures(VOICE) == health.failures(TRACKS) == 0
    assert health.failures(NODE) == 1, "playback says nothing about the node checks"


def test_the_report_that_proves_the_track_says_so_once(health, clock):
    health.track_started(GUILD)
    proofs = []
    for position in (0, 5000, 10000, 15000, 20000):
        clock.now += 5
        proofs.append(health.position_reported(GUILD, position, playing=True))
    assert proofs == [False, False, True, False, False]


@pytest.mark.parametrize(
    "positions",
    [
        [0, 5000],
        [0, 42000, 42000, 42000],  # a seek moved it once
        [0, 42000, 42000, 60000, 60000],  # two jumps, not in a row
        [90000, 95000],  # restored: the first report is only a baseline
        [50000, 60000, 10000, 20000],  # a seek back breaks the row
    ],
)
def test_one_jump_is_not_proof(health, clock, positions):
    _with_failures(health)
    health.track_started(GUILD)
    _report(health, clock, positions)
    assert (health.failures(VOICE), health.failures(TRACKS)) == (1, 2)


def test_advances_do_not_add_up_across_two_tracks(health, clock):
    _with_failures(health)
    health.track_started(GUILD)
    _report(health, clock, [0, 5000])
    health.track_started(GUILD)
    _report(health, clock, [6000, 7000])
    assert health.failures(VOICE) == 1


def test_a_long_track_does_not_keep_wiping_the_failures_of_others(health, clock):
    health.track_started(GUILD)
    _report(health, clock, [0, 5000, 10000])
    health.failed(VOICE)
    _report(health, clock, [15000, 20000, 25000])
    assert health.failures(VOICE) == 1

    health.track_started(GUILD)  # the next track is a new proof
    _report(health, clock, [0, 5000, 10000])
    assert health.failures(VOICE) == 0


# --- silence ----------------------------------------------------------------


@pytest.mark.parametrize("position", [0, 90000])
def test_a_position_that_never_moves_is_silent(health, clock, position):
    """90000 is a restored track: stuck where it was asked to start."""
    health.track_started(GUILD)
    _report(health, clock, [position] * 5)  # 25 s
    assert health.failures(VOICE) == 0
    _report(health, clock, [position])  # 30 s
    assert health.failures(VOICE) == 1


def test_silence_counts_once_per_track(health, clock):
    health.track_started(GUILD)
    _report(health, clock, [0] * 50)
    assert health.failures(VOICE) == 1

    health.track_started(GUILD)  # a loop, a skip or a new /play
    _report(health, clock, [0] * 50)
    assert health.failures(VOICE) == 2


def test_two_silent_guilds_make_an_incident(health, clock):
    for guild in (1, 2):
        health.track_started(guild)
        _report(health, clock, [0] * 6, guild=guild)
    assert len(health.take_incidents()) == 1


def test_a_track_that_freezes_midway_is_silent_and_can_prove_itself_again(
    health, clock
):
    health.track_started(GUILD)
    _report(health, clock, [0, 5000, 10000] + [10000] * 6)
    assert health.failures(VOICE) == 1
    _report(health, clock, [15000, 20000])
    assert health.failures(VOICE) == 0


def test_a_paused_player_is_never_silent_and_pausing_restarts_the_wait(health, clock):
    health.track_started(GUILD)
    _report(health, clock, [0] * 5)  # 25 s of silence
    _report(health, clock, [0] * 50, playing=False)
    assert health.failures(VOICE) == 0

    clock.now += 5
    health.position_reported(GUILD, 0, playing=True)
    clock.now += SILENT_AFTER - 1
    health.position_reported(GUILD, 0, playing=True)
    assert health.failures(VOICE) == 0
    clock.now += 1
    health.position_reported(GUILD, 0, playing=True)
    assert health.failures(VOICE) == 1


# --- one entry per live player ----------------------------------------------


def test_entries_go_away_and_leave_the_streaks_alone(health, clock):
    for guild in range(50):
        health.track_started(guild)
        _report(health, clock, [0, 1, 1], guild=guild, every=0)
    assert len(health._sessions) == 50
    health.failed(VOICE)
    health.track_failed(0)
    for guild in range(1, 50):
        health.forget(guild)
    health.forget(12345)
    assert health._sessions == {}
    assert (health.failures(VOICE), health.failures(TRACKS)) == (1, 1)


# --- record_connect_failure -------------------------------------------------

BOT_ID = 7


def _channel(*, limit=0, members=(), **perms):
    perms = {"view_channel": True, "connect": True, "move_members": False} | perms
    return types.SimpleNamespace(
        guild=types.SimpleNamespace(me=types.SimpleNamespace(id=BOT_ID)),
        permissions_for=lambda me: types.SimpleNamespace(**perms),
        user_limit=limit,
        voice_states=dict.fromkeys(members),
    )


@pytest.mark.parametrize(
    "channel, counted",
    [
        (_channel(members=(1, 2, 3)), 1),
        (_channel(limit=3, members=(1, 2)), 1),
        (_channel(limit=2, members=(1, 2), move_members=True), 1),
        # The bot got its seat, then the handshake timed out: not a full channel.
        (_channel(limit=2, members=(1, BOT_ID)), 1),
        # Nothing readable says the server refused it, so it counts.
        (types.SimpleNamespace(), 1),
        (_channel(limit=2, members=(1, 2)), 0),
        (_channel(connect=False), 0),
        (_channel(view_channel=False), 0),
    ],
)
def test_only_a_refusal_by_the_server_is_left_out(monkeypatch, health, channel, counted):
    monkeypatch.setattr(music_health, "health", health)
    music_health.record_connect_failure(channel)
    assert health.failures(VOICE) == counted
