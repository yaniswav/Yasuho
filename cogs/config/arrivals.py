"""What surrounds the greeting (welcome.py): goodbyes, the welcome DM, bursts.

``guild_settings["goodbye"]`` is the message posted when a member leaves (goodbye.py),
off by default: ``channel_id``, ``enabled``, ``mode`` ("embed", or "text" for the
embed's description as a plain message), ``skip_removed`` (true = nothing for a kick or
a ban) and ``embed``, the same shape as the greeting's.

Three flat ``guild_settings`` keys, all off or empty while absent, written by the web
dashboard and by ``/welcome dm`` / ``/welcome burst``:

* ``welcome_dm``: true = a new member gets one direct message;
* ``welcome_dm_message``: its text, at most :data:`DM_MAX_LENGTH` characters, with the
  greeting's text placeholders. Absent or blank = :func:`default_dm`;
* ``welcome_burst_pause``: true = no greeting while members join in a burst. The DM
  never goes out during one, whatever this says.

No listener and no command here: they live in welcome.py and goodbye.py.
"""

import copy
import re
import time
from collections import deque

import discord

from tools import embed_creator, i18n, settings
from tools.formats import one_line, public_echo
from tools.i18n import _
from tools.lru_cache import BoundedLRU
from tools.snowflake import coerce_id

KEY_GOODBYE = "goodbye"
KEY_DM = "welcome_dm"
KEY_DM_MESSAGE = "welcome_dm_message"
KEY_BURST_PAUSE = "welcome_burst_pause"

# This many events within this many seconds, in one server, is a burst.
BURST_SIZE = 10
BURST_SECONDS = 30

# Leaves room under Discord's 2000 characters for the server's name and the
# placeholders once filled in.
DM_MAX_LENGTH = 1500
MAX_CONTENT = 2000

# What a message is made of: its embed, or the embed's description as plain text.
MODE_EMBED = "embed"
MODE_TEXT = "text"

# What a goodbye can interpolate. No {mention}: it would show as an unknown user.
GOODBYE_HINT = "{user} {server} {count} {membercount}"


class Burst:
    """Tells, per server, whether an event is arriving in a burst right now.

    In memory only: a burst is over within BURST_SECONDS anyway. It keeps the times
    of the last BURST_SIZE events and nothing about who caused them.
    """

    def __init__(self):
        self._times = BoundedLRU(4096)
        self._last = BoundedLRU(4096)  # when a burst was last seen

    def record(self, guild_id, *, now=None):
        """Count one event; True when it is part of a burst."""

        now = time.monotonic() if now is None else now
        self._times.setdefault(guild_id, deque(maxlen=BURST_SIZE)).append(now)
        burst = self.active(guild_id, now=now)
        if burst:
            self._last[guild_id] = now
        return burst

    def seen_since(self, guild_id, moment):
        """Whether a burst is on, or was at any time since ``moment``."""

        return self.active(guild_id) or self._last.get(guild_id, moment - 1) >= moment

    def active(self, guild_id, *, now=None):
        """Whether the last BURST_SIZE events all happened within BURST_SECONDS."""

        times = self._times.get(guild_id) or ()
        now = time.monotonic() if now is None else now
        return len(times) == BURST_SIZE and now - times[0] <= BURST_SECONDS


def clean_dm(value):
    """A stored DM text, trimmed and capped, or None (dashboard input is untrusted)."""

    if not isinstance(value, str):
        return None
    return value.strip()[:DM_MAX_LENGTH].strip() or None


def default_dm():
    return _("Welcome to {server}, {user}!")


def render_dm(message, guild, substitute):
    """The DM as sent: which server it comes from, then the server's own text.

    The first line is the bot's. It comes first so that nothing in the text, such as
    an unclosed code block, can hide it.
    """

    name = discord.utils.escape_markdown(one_line(guild.name))
    origin = "-# " + _("Message from the server {server}").format(server=name)
    text = substitute(clean_dm(message) or default_dm())
    return f"{origin}\n{text}"[:MAX_CONTENT]


def substitution(replacements):
    """A function that fills the ``{token}`` keys of ``replacements`` in a text.

    In one pass: a value is never read again, so a member or a server named like a
    token keeps its name.
    """

    tokens = re.compile("|".join(map(re.escape, replacements)))
    return lambda text: tokens.sub(lambda match: replacements[match[0]], text)


def keep_unknown(stored, config):
    """Add to ``config`` the keys of ``stored`` it does not have, recursively.

    The web dashboard writes the same blob and may know a key this version does
    not: a panel save must hand it back, not erase it.
    """

    for key, value in stored.items():
        if key not in config:
            config[key] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(config[key], dict):
            keep_unknown(value, config[key])
    return config


def default_goodbye():
    """A fresh goodbye config, its text in the active language.

    That text is as true of a kick or a ban as of a leave.
    """

    return {
        "channel_id": None,
        "enabled": False,
        "mode": MODE_EMBED,
        "skip_removed": False,
        "embed": {
            **embed_creator.default_embed(),
            "description": _("{user} is no longer in {server}."),
            "color": 0x5865F2,
            "thumbnail": "{avatar}",
        },
    }


def merge_goodbye(blob):
    """A stored goodbye config over the defaults, sharing nothing with the cache."""

    config = default_goodbye()
    if not isinstance(blob, dict):
        return config
    config["channel_id"] = coerce_id(blob.get("channel_id"))
    config["enabled"] = blob.get("enabled") is True
    config["skip_removed"] = blob.get("skip_removed") is True
    if blob.get("mode") == MODE_TEXT:
        config["mode"] = MODE_TEXT
    if isinstance(blob.get("embed"), dict):
        config["embed"] = embed_creator.merge_embed(blob["embed"])
    return keep_unknown(blob, config)


async def load_goodbye(bot, guild_id):
    """The goodbye config of a server; what it has not set is in its language."""

    blob = await settings.get_guild(bot.db_pool, guild_id, KEY_GOODBYE, None)
    with i18n.locale(await i18n.resolve_guild_locale(bot, bot.get_guild(guild_id))):
        return merge_goodbye(blob)


def _goodbye_substitution(user, guild, *, markdown=True):
    """The token resolver of a goodbye; ``markdown`` as in Welcome._substitution."""

    name = user.display_name
    count = "" if guild.member_count is None else str(guild.member_count)
    return substitution(
        {
            "{user}": public_echo(name, links=False) if markdown else name,
            "{server}": guild.name,
            "{count}": count,
            "{membercount}": count,
            "{avatar}": user.display_avatar.url,
        }
    )


def build_goodbye(config, user, guild):
    """The ``send`` keywords of the goodbye to ``user``, who may not be a Member.

    The one builder behind a real leave, the preview and the dashboard's test. It can
    ping nobody.
    """

    substitute = _goodbye_substitution(user, guild)
    kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
    fallback = substitute(_("{user} is no longer in {server}."))
    if config["mode"] == MODE_TEXT:
        text = substitute(config["embed"].get("description") or "").strip()
        kwargs["content"] = (text or fallback)[:MAX_CONTENT]
        return kwargs
    embed = embed_creator.render(
        config["embed"],
        substitute=_goodbye_substitution(user, guild, markdown=False),
        markdown_substitute=substitute,
    )
    if not embed_creator.embed_has_content(embed):
        embed.description = fallback
    kwargs["embed"] = embed
    return kwargs
