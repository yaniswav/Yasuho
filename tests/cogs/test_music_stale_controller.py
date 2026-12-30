"""A controller left over from an ended session must not drive the next one.

The now-playing controller is a ``timeout=None`` view bound to one Player, and
Lavalink addresses players by guild. Nothing stopped it on a disconnect, so
once the guild started a NEW session the old panel's buttons (still up in the
channel) paused, re-volumed or even destroyed that session. Three layers close
it, each pinned here:

* every disconnect path retires the controller (stop the view, delete its
  message, ``player.controller = None``) before ``_clear`` drops the registry;
* the controller refuses any click once its player is no longer the guild's
  live voice client;
* the empty-channel auto-leave stands down when its player was replaced during
  the grace sleep, instead of disconnecting the guild's new session.
"""

import types

from tests.cogs.test_music_controller_lock import _cog as _clear_cog
from tests.test_view_locale_behaviour import (
    _button,
    _controller,
    _Interaction,
    _Listener,
    click,
)

from cogs.music import music, views

GUILD_ID = 100


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _Message:
    def __init__(self):
        self.deleted = False

    async def delete(self):
        self.deleted = True


class _View:
    """A controller stand-in: records stop() and owns a deletable message."""

    def __init__(self):
        self.stopped = False
        self.message = _Message()

    def stop(self):
        self.stopped = True


class _Player:
    leaving = None

    def __init__(self, channel=None):
        self.channel = channel
        self.controller = None
        self.dj = None
        self.disconnects = 0

    async def disconnect(self, **_kwargs):
        self.disconnects += 1


def _cog():
    """The real _drop_controller / _clear over the controller-lock fakes."""
    cog = _clear_cog()
    cog.bot.user = types.SimpleNamespace(id=4242)
    cog._is_247_active = lambda _guild_id: False
    return cog


# ---------------------------------------------------------------------------
# The controller gate
# ---------------------------------------------------------------------------


async def test_an_old_panel_is_refused_once_another_session_owns_the_guild():
    view, channel = _controller()
    interaction = _Interaction(_Listener(channel), locale="en")
    interaction.guild = types.SimpleNamespace(voice_client=object())

    await click(view, _button(view, "Queue"), interaction)

    assert interaction.response.calls == [
        ("send_message", "The player is no longer active.", {"ephemeral": True})
    ]


async def test_an_old_panel_is_refused_after_the_bot_left_voice():
    view, channel = _controller()
    interaction = _Interaction(_Listener(channel), locale="en")
    interaction.guild = types.SimpleNamespace(voice_client=None)

    await click(view, _button(view, "Queue"), interaction)

    assert interaction.response.calls == [
        ("send_message", "The player is no longer active.", {"ephemeral": True})
    ]


async def test_the_live_sessions_panel_still_lets_the_room_through():
    view, channel = _controller()
    interaction = _Interaction(_Listener(channel), locale="en")
    interaction.guild = types.SimpleNamespace(voice_client=view.player)

    await click(view, _button(view, "Queue"), interaction)

    assert isinstance(interaction.response.calls[0][2]["view"], views.QueueView)


# ---------------------------------------------------------------------------
# Disconnect paths retire the controller
# ---------------------------------------------------------------------------


async def test_music_disconnect_stops_and_deletes_the_controllers():
    cog = _cog()
    room = types.SimpleNamespace(guild=types.SimpleNamespace(id=GUILD_ID))
    player = _Player(channel=room)
    own, registered = _View(), _View()
    player.controller = own
    cog._controllers[GUILD_ID] = registered

    async def require_player(_ctx, control=False):
        return player

    async def send(*_args, **_kwargs):
        pass

    cog._require_player = require_player
    cog.always_on = types.SimpleNamespace(suspend=lambda _guild_id: False)
    ctx = types.SimpleNamespace(
        guild=types.SimpleNamespace(id=GUILD_ID), send=send, author=None
    )

    await music.Music.disconnect.callback(cog, ctx)

    assert player.disconnects == 1
    for view in (own, registered):
        assert view.stopped and view.message.deleted
    assert player.controller is None
    assert GUILD_ID not in cog._controllers


def _departure(monkeypatch, cog, player, *, replace_with=None):
    """A human leaving ``player``'s room, with a no-op grace sleep.

    ``replace_with`` becomes the guild's voice client DURING the sleep - a new
    session started while the auto-leave was waiting.
    """
    monkeypatch.setattr(music.sonolink, "Player", _Player)
    channel = types.SimpleNamespace(
        id=10, members=[], guild=types.SimpleNamespace(id=GUILD_ID)
    )
    player.channel = channel
    guild = types.SimpleNamespace(id=GUILD_ID, voice_client=player)

    async def sleep(_seconds):
        if replace_with is not None:
            guild.voice_client = replace_with

    monkeypatch.setattr(music.asyncio, "sleep", sleep)
    member = types.SimpleNamespace(id=1, bot=False, guild=guild)
    before = types.SimpleNamespace(channel=channel)
    after = types.SimpleNamespace(channel=None)
    return music.Music.on_voice_state_update(cog, member, before, after)


async def test_auto_leave_retires_the_controller(monkeypatch):
    cog = _cog()
    player = _Player()
    player.controller = _View()
    controller = player.controller

    await _departure(monkeypatch, cog, player)

    assert player.disconnects == 1
    assert controller.stopped and controller.message.deleted
    assert player.controller is None


async def test_auto_leave_spares_a_session_started_during_its_sleep(monkeypatch):
    cog = _cog()
    old, new = _Player(), _Player()
    new.controller = _View()
    cog._controllers[GUILD_ID] = new.controller

    await _departure(monkeypatch, cog, old, replace_with=new)

    assert old.disconnects == 0
    assert not new.controller.stopped
    assert cog._controllers[GUILD_ID] is new.controller
    assert cog.bot.db_pool.calls == []


async def test_a_failing_panel_delete_never_aborts_the_teardown():
    # A network error is not a discord.HTTPException: it must not escape the
    # best-effort delete and skip the _clear / rejoin that follow.
    class _BrokenMessage:
        async def delete(self):
            raise OSError("connection reset")

    cog = _cog()
    player = _Player()
    view = _View()
    view.message = _BrokenMessage()
    player.controller = view

    await cog._drop_controller(player, GUILD_ID)

    assert view.stopped
    assert player.controller is None
