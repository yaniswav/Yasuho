"""The time zone a member's clock times are read in ("tomorrow at 6pm").

Discord never tells a bot where a member is. The member can pick a zone
(``/language timezone``, kept with their other preferences); until then it is
guessed from the language the bot answers them in. A guess can be wrong, so the
reminder confirmation always shows the hour that was understood.
"""

import datetime
import functools
import logging
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from tools import i18n, settings

log = logging.getLogger(__name__)

# Key in the user_settings blob. Absent or null: follow the language.
TIMEZONE_KEY = "timezone"
DEFAULT_ZONE = "UTC"
ZONE_BY_LANGUAGE = {
    "fr": "Europe/Paris",
    "es": "Europe/Madrid",
    "el": "Europe/Athens",
    "ja": "Asia/Tokyo",
    "zh_CN": "Asia/Shanghai",
    "zh_TW": "Asia/Taipei",
}


@functools.lru_cache(maxsize=1)
def names():
    """Every zone offered: ``Area/City`` names and UTC, sorted."""
    return tuple(sorted(
        name for name in available_timezones()
        if name == DEFAULT_ZONE
        or ("/" in name and not name.startswith(("Etc/", "posix/", "right/", "SystemV/")))
    ))


def _fold(text):
    return text.strip().casefold().replace(" ", "_")


def _same_zone(names_found):
    """Whether these names keep the same hours (Asia/Istanbul, Europe/Istanbul)."""
    year = datetime.datetime.now(datetime.timezone.utc).year
    return len({
        tuple(datetime.datetime(year, month, 1, 12, tzinfo=ZoneInfo(name)).utcoffset()
              for month in range(1, 13))
        for name in names_found
    }) == 1


def find(text):
    """The zone name for ``Europe/Paris``, ``europe/paris`` or ``Paris``, or None."""
    wanted = _fold(text)
    exact = [name for name in names() if name.casefold() == wanted]
    city = [name for name in names() if name.casefold().rsplit("/", 1)[-1] == wanted]
    found = exact or city
    return found[-1] if found and _same_zone(found) else None


def suggest(text, limit=25):
    """Zone names holding ``text``, those whose city starts with it first."""
    wanted = _fold(text)
    hits = [name for name in names() if wanted in name.casefold()]
    hits.sort(key=lambda name: not name.casefold().rsplit("/", 1)[-1].startswith(wanted))
    return hits[:limit]


def load(name):
    """``ZoneInfo(name)``, or None for anything that is not a zone name."""
    try:
        return ZoneInfo(str(name)) if name else None
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


async def _preference(pool, user_id, key):
    """Never raises: a reminder must not fail because a preference could not be read."""
    try:
        return await settings.get_user(pool, user_id, key, None)
    except Exception:
        log.warning("Could not read %s of %s", key, user_id, exc_info=True)
        return None


async def chosen(pool, user_id):
    """The zone this member picked, or None."""
    return load(await _preference(pool, user_id, TIMEZONE_KEY))


async def resolve(pool, user_id, client_locale=None):
    """The zone to read this member's clock times in.

    ``client_locale`` is the language of their Discord app, known only from an
    interaction. The guess goes from what is most their own to what is least:
    the language they picked, their app's, then the one the bot is answering in,
    which can be the server's.
    """
    zone = await chosen(pool, user_id)
    if zone is not None:
        return zone
    client = str(client_locale or "")
    language = i18n.normalize(
        await _preference(pool, user_id, "locale")
    ) or i18n.normalize(client) or i18n.current_locale.get()
    if client == "es-419" and language == "es":
        return ZoneInfo(DEFAULT_ZONE)  # Latin America: anywhere but Madrid
    return ZoneInfo(ZONE_BY_LANGUAGE.get(language, DEFAULT_ZONE))


def offset(dt):
    """``UTC+1`` / ``UTC-3:30`` for an aware datetime. Said in public instead of
    the zone's name, which would tell a channel where the member lives."""
    minutes = int((dt.utcoffset() or datetime.timedelta()).total_seconds() // 60)
    if not minutes:
        return "UTC"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{'+' if minutes > 0 else '-'}{hours}" + (f":{rest:02}" if rest else "")
