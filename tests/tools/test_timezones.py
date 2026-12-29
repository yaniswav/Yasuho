"""tools/timezones.py and the places that use a member's time zone."""

import datetime
import json
import types
from zoneinfo import ZoneInfo

import pytest

from cogs.community.language import Language
from cogs.community.reminders import reminder_confirmation
from tools import i18n, settings, timezones


@pytest.fixture(autouse=True)
def _fresh_cache():
    settings.invalidate_all()
    yield
    settings.invalidate_all()


class Pool:
    def __init__(self, blob=None, error=None):
        self.blob, self.error, self.saved = blob or {}, error, []

    async def fetchval(self, _query, _user_id):
        if self.error:
            raise self.error
        return json.dumps(self.blob)

    async def execute(self, _query, _user_id, key, value):
        self.saved.append((key, json.loads(value)))
        self.blob[key] = json.loads(value)


@pytest.mark.parametrize("text, expected", [
    ("Europe/Paris", "Europe/Paris"),
    ("europe/paris", "Europe/Paris"),
    ("Paris", "Europe/Paris"),
    ("new york", "America/New_York"),
    ("utc", "UTC"),
    ("Nicosia", "Europe/Nicosia"),  # listed twice, the same hours
    ("nowhere", None),
    ("", None),
    ("../../etc/passwd", None),
])
def test_find(text, expected):
    assert timezones.find(text) == expected


def test_suggest_puts_the_city_first_and_fits_discord():
    assert timezones.suggest("par")[0].split("/")[-1].startswith("Par")
    assert len(timezones.suggest("")) == 25


@pytest.mark.parametrize("locale, expected", [
    ("fr", "Europe/Paris"), ("es", "Europe/Madrid"), ("el", "Europe/Athens"),
    ("ja", "Asia/Tokyo"), ("zh_CN", "Asia/Shanghai"), ("zh_TW", "Asia/Taipei"), ("en", "UTC"), ("de", "UTC"),
])
async def test_without_a_choice_the_language_decides(locale, expected):
    with i18n.locale(locale):
        assert (await timezones.resolve(Pool(), 1)).key == expected


@pytest.mark.parametrize("saved, client, answering, expected", [
    ("ja", "fr", "fr", "Asia/Tokyo"),  # the language they picked
    (None, "ja", "fr", "Asia/Tokyo"),  # their app, not the server's language
    (None, None, "fr", "Europe/Paris"),  # a text command: only the server is known
    (None, "de", "fr", "Europe/Paris"),
    (None, "es-ES", "en", "Europe/Madrid"),
    (None, "es-419", "es", "UTC"),
    (None, "en-US", "fr", "UTC"),
])
async def test_the_guess_goes_from_the_member_to_the_server(saved, client, answering, expected):
    with i18n.locale(answering):
        zone = await timezones.resolve(Pool({"locale": saved}), 1, client)
    assert zone.key == expected


async def test_a_choice_wins_over_the_language():
    with i18n.locale("fr"):
        zone = await timezones.resolve(Pool({"timezone": "America/Toronto"}), 1)
    assert zone.key == "America/Toronto"


@pytest.mark.parametrize("pool", [
    Pool({"timezone": "Not/AZone"}),
    Pool({"timezone": "../x"}),
    Pool({"timezone": 5}),
    Pool({"timezone": None}),
    Pool(error=RuntimeError("db down")),
])
async def test_a_bad_value_falls_back_to_the_language(pool):
    with i18n.locale("fr"):
        assert (await timezones.resolve(pool, 1)).key == "Europe/Paris"


@pytest.mark.parametrize("zone, expected", [
    ("UTC", "UTC"), ("Europe/Paris", "UTC+1"), ("Asia/Kolkata", "UTC+5:30"),
    ("America/St_Johns", "UTC-3:30"), ("America/New_York", "UTC-5"),
])
def test_offset(zone, expected):
    dt = datetime.datetime(2026, 12, 26, 18, 0, tzinfo=ZoneInfo(zone))
    assert timezones.offset(dt) == expected


def test_the_confirmation_says_the_hour_only_for_a_clock_time():
    dt = datetime.datetime(2026, 12, 26, 18, 0, tzinfo=ZoneInfo("Europe/Paris"))
    text = reminder_confirmation(dt, "bread", None, clock=True)
    assert "18:00 (UTC+1)" in text and "/language timezone" in text
    assert "Paris" not in text  # said in public
    assert "18:00" not in reminder_confirmation(dt, "bread", None)
    assert "18:00 (UTC+1)" in reminder_confirmation(dt, "bread", 86400, clock=True)


class Ctx:
    def __init__(self, slash):
        self.author, self.sent = types.SimpleNamespace(id=1), []
        self.interaction = types.SimpleNamespace(locale="en-US") if slash else None

    async def send(self, text, **kwargs):
        self.sent.append((text, kwargs))


async def _run(pool, zone=None, slash=True):
    cog, ctx = Language(types.SimpleNamespace(db_pool=pool)), Ctx(slash)
    await cog.language_timezone.callback(cog, ctx, zone=zone)
    (text, kwargs), = ctx.sent
    assert kwargs["ephemeral"] is True
    return text


async def test_the_command_saves_shows_and_resets():
    pool = Pool()
    assert "UTC" in await _run(pool) and not pool.saved
    assert "**America/Toronto**" in await _run(pool, "toronto")
    assert "**America/Toronto**" in await _run(pool)
    assert "follows your language" in await _run(pool, "Auto")
    assert pool.saved == [("timezone", "America/Toronto"), ("timezone", None)]


async def test_an_unknown_zone_saves_nothing():
    pool = Pool()
    assert "`nowhere`" in await _run(pool, "nowhere")
    assert not pool.saved


async def test_a_public_reply_does_not_name_the_zone():
    text = await _run(Pool(), "Asia/Tokyo", slash=False)
    assert "Tokyo" not in text and "**UTC+9**" in text


async def test_the_autocomplete_offers_auto_then_cities():
    cog = Language(types.SimpleNamespace(db_pool=Pool()))
    first = await cog.timezone_autocomplete(None, "")
    assert first[0].value == "auto" and len(first) == 25
    assert [c.value for c in await cog.timezone_autocomplete(None, "toronto")] == ["America/Toronto"]
