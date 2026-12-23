"""The music start counters (tools/music_usage.py): counting, SQL shape, block."""

import datetime
import re
import types
from collections import Counter
from pathlib import Path

import pytest

from tools import music_usage as mu

DAY = datetime.date(2026, 12, 23)
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(mu, "utc_today", lambda: DAY)
    cog = types.SimpleNamespace(music=Counter())
    return types.SimpleNamespace(
        music=cog.music, get_cog=lambda name: cog if name == "BotStats" else None
    )


async def _joined(player):
    return player


# --- counting ---------------------------------------------------------------


async def test_a_start_ends_once_and_the_day_is_the_day_it_happens(bot, monkeypatch):
    player = types.SimpleNamespace()
    assert await mu.started(bot, _joined(player)) is player
    monkeypatch.setattr(mu, "utc_today", lambda: DAY + datetime.timedelta(days=1))
    for outcome in (mu.HEARD, mu.HEARD, mu.NOT_FOUND):
        mu.ended(bot, player, outcome)

    assert bot.music == {
        (DAY, "asked"): 1,
        (DAY + datetime.timedelta(days=1), "heard"): 1,
    }


async def test_a_failed_start_is_never_heard_later(bot):
    player = await mu.started(bot, _joined(types.SimpleNamespace()))
    mu.ended(bot, player, mu.NOT_FOUND)
    mu.ended(bot, player, mu.HEARD)
    assert bot.music == {(DAY, "asked"): 1, (DAY, "not_found"): 1}


async def test_a_replay_can_only_add_heard(bot):
    mu.refused(bot, None, mu.SEARCH_ERROR, replay=True)

    async def broken():
        raise ValueError("boom")

    with pytest.raises(ValueError):
        await mu.started(bot, broken(), replay=True)
    player = await mu.started(bot, _joined(types.SimpleNamespace()), replay=True)
    mu.ended(bot, player, mu.NOT_FOUND)
    assert bot.music == {}
    mu.ended(bot, player, mu.HEARD)
    assert bot.music == {(DAY, "heard"): 1}


def test_a_session_nobody_asked_for_is_never_counted(bot):
    mu.ended(bot, types.SimpleNamespace(), mu.HEARD)
    mu.refused(bot, object(), mu.NOT_FOUND)
    assert bot.music == {}


@pytest.mark.parametrize(
    "broken",
    [
        types.SimpleNamespace(),
        types.SimpleNamespace(get_cog=lambda name: None),
        types.SimpleNamespace(get_cog=lambda name: object()),
        types.SimpleNamespace(get_cog=lambda name: types.SimpleNamespace(music=3)),
    ],
)
async def test_music_starts_whatever_the_state_of_the_counter(broken):
    mu.refused(broken, None, mu.NOT_IN_VOICE)
    player = await mu.started(broken, _joined(types.SimpleNamespace()))
    mu.ended(broken, player, mu.HEARD)


# --- SQL and schema ---------------------------------------------------------


def _ddl():
    schema = (ROOT / "schema.sql").read_text(encoding="utf-8")
    return schema.split("CREATE TABLE IF NOT EXISTS music_usage (")[1].split("\n);")[0]


def test_the_table_holds_the_known_outcomes_and_nothing_personal():
    ddl = re.sub(r"--[^\n]*", "", _ddl())
    assert set(re.findall(r"'(\w+)'", ddl)) == set(mu.OUTCOMES)
    assert re.findall(r"^ {4}(\w+) ", ddl, re.M) == ["day", "outcome", "count", "PRIMARY"]
    assert "PRIMARY KEY (day, outcome)" in ddl


def test_the_privacy_page_says_the_same_retention():
    policy = (ROOT / "PRIVACY.md").read_text(encoding="utf-8")
    assert f"- Anonymous music-start counters: {mu.RETENTION_DAYS} days." in policy
    assert "Music starts are counted as daily totals" in policy


@pytest.mark.parametrize("query", [mu.FLUSH, mu.PRUNE, mu.TOTALS])
def test_the_day_is_always_a_parameter(query):
    assert "CURRENT_DATE" not in query and "now()" not in query
    assert query.count(";") <= 1


# --- the block --------------------------------------------------------------


def test_the_block_shows_the_failures_that_happened_only():
    lines = mu.render_music_usage(
        (
            (7, {"asked": 3, "heard": 2, "join_failed": 1, "not_found": 0}),
            (30, {"asked": 1200, "heard": 900, "not_in_voice": 200, "not_found": 7}),
        )
    )
    assert lines[:4] == [
        "7 days: 3 asked, 2 heard (67%)",
        "-# Join failed: 1",
        "30 days: 1,200 asked, 900 heard (75%)",
        "-# Not in voice: 200 - Nothing found: 7",
    ]


def test_the_block_says_when_there_is_nothing_and_when_it_cannot_tell():
    lines = mu.render_music_usage(((7, {}), (30, {})))
    assert lines[:2] == ["7 days: nothing recorded.", "30 days: nothing recorded."]
    assert mu.render_music_usage(None) == ["Recorded usage is unavailable right now."]


def test_a_start_asked_before_the_window_never_reads_over_100_percent():
    lines = mu.render_music_usage(((7, {"heard": 1}), (30, {"asked": 1, "heard": 2})))
    assert lines[:2] == [
        "7 days: 0 asked, 1 heard (100%)",
        "30 days: 1 asked, 2 heard (100%)",
    ]
