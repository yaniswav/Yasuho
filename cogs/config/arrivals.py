"""What surrounds the greeting (welcome.py): the burst detector and the welcome DM.

Three flat ``guild_settings`` keys, all off or empty while absent, written by the web
dashboard and by ``/welcome dm`` / ``/welcome burst``:

* ``welcome_dm``: true = a new member gets one direct message;
* ``welcome_dm_message``: its text, at most :data:`DM_MAX_LENGTH` characters, with the
  greeting's text placeholders. Absent or blank = :func:`default_dm`;
* ``welcome_burst_pause``: true = no greeting while members join in a burst. The DM
  never goes out during one, whatever this says.

Pure: the listeners and commands live in welcome.py.
"""

import time
from collections import deque

import discord

from tools.formats import one_line
from tools.i18n import _
from tools.lru_cache import BoundedLRU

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


class Burst:
    """Tells, per server, whether an event is arriving in a burst right now.

    In memory only: a burst is over within BURST_SECONDS anyway. It keeps the times
    of the last BURST_SIZE events and nothing about who caused them.
    """

    def __init__(self):
        self._times = BoundedLRU(4096)

    def record(self, guild_id, *, now=None):
        """Count one event; True when it is part of a burst."""

        now = time.monotonic() if now is None else now
        self._times.setdefault(guild_id, deque(maxlen=BURST_SIZE)).append(now)
        return self.active(guild_id, now=now)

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
