"""A daily or weekly reminder keeps its hour when the clocks change."""

import datetime
from zoneinfo import ZoneInfo

import pytest

from cogs.community import reminders_store as store

UTC = datetime.timezone.utc
PARIS = ZoneInfo("Europe/Paris")
DAY = 86400


def paris(text):
    return datetime.datetime.fromisoformat(text).replace(tzinfo=PARIS)


def following(first, seconds, now=None):
    extra = store.wall_clock(first, seconds)
    scheduled = first.astimezone(UTC)
    when, missed = store.next_at_the_same_hour(
        scheduled, seconds, (now or first).astimezone(UTC), extra
    )
    return f"{when.astimezone(PARIS):%Y-%m-%d %H:%M}", missed


@pytest.mark.parametrize("first, seconds, expected", [
    ("2027-03-27T18:00", DAY, "2027-03-28 18:00"),
    ("2026-10-24T18:00", DAY, "2026-10-25 18:00"),
    ("2027-03-22T18:00", 7 * DAY, "2027-03-29 18:00"),
    ("2026-12-25T18:00", DAY, "2026-12-26 18:00"),
])
def test_the_hour_is_kept(first, seconds, expected):
    assert following(paris(first), seconds) == (expected, 0)


def test_an_hour_that_does_not_exist_comes_back_the_day_after():
    extra = store.wall_clock(paris("2027-03-27T02:30"), DAY)
    first = paris("2027-03-27T02:30").astimezone(UTC)
    second, _ = store.next_at_the_same_hour(first, DAY, first, extra)
    third, _ = store.next_at_the_same_hour(second, DAY, second, extra)
    assert f"{second.astimezone(PARIS):%d %H:%M}" == "28 03:30"
    assert f"{third.astimezone(PARIS):%d %H:%M}" == "29 02:30"


def test_missed_occurrences_are_counted_across_the_change():
    first = paris("2027-03-26T18:00")
    assert following(first, DAY, paris("2027-03-29T18:30")) == ("2027-03-30 18:00", 3)
    assert following(first, DAY, paris("2027-03-29T17:30")) == ("2027-03-29 18:00", 2)


def test_the_next_time_is_always_ahead_and_never_skips_a_day():
    start = paris("2026-10-20T00:30")
    for hours in range(0, 24 * 12):
        now = start.astimezone(UTC) + datetime.timedelta(hours=hours)
        when, _ = store.next_at_the_same_hour(
            start.astimezone(UTC), DAY, now, store.wall_clock(start, DAY)
        )
        assert datetime.timedelta(0) < when - now <= datetime.timedelta(hours=25)


@pytest.mark.parametrize("dt, seconds", [
    (paris("2026-12-25T18:00"), 3600),  # a real delay
    (paris("2026-12-25T18:00"), None),
    (datetime.datetime(2026, 12, 25, 18, tzinfo=UTC), DAY),
    (datetime.datetime(2026, 12, 25, 18, tzinfo=ZoneInfo("UTC")), DAY),
])
def test_nothing_to_keep(dt, seconds):
    assert store.wall_clock(dt, seconds) == {}


@pytest.mark.parametrize("extra", [
    None, {}, {"zone": "Europe/Paris"}, {"zone": "Not/AZone", "at": "18:00"},
    {"zone": "../x", "at": "18:00"}, {"zone": 5, "at": "18:00"},
    {"zone": "Europe/Paris", "at": "25:99"}, {"zone": "Europe/Paris", "at": None},
])
def test_unreadable_keys_fall_back_to_seconds(extra):
    now = datetime.datetime(2026, 12, 25, 18, tzinfo=UTC)
    assert store.next_at_the_same_hour(now, DAY, now, extra) is None
