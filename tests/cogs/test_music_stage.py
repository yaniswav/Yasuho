"""In a Stage channel the bot gets out of the audience, or says why it cannot.

Discord puts every newcomer of a Stage in the audience (``suppress``), where
nobody hears it. These tests feed raw voice states to a real ``Player``, the one
place every way into a channel goes through, and look at the requests it sends.
"""

import asyncio
import types

import discord
import pytest

from cogs.music import always_on, music
from cogs.music import player as player_module

# A real Player needs the real sonolink, not conftest's stub.
pytest.importorskip("sonolink.gateway.player")

STAGE, OTHER_STAGE, VOICE = 10, 11, 12


class _Stage(discord.StageChannel):
    def __init__(self, channel_id, guild):
        self.id = channel_id
        self.guild = guild


class _Voice(discord.VoiceChannel):
    def __init__(self, channel_id, guild):
        self.id = channel_id
        self.guild = guild


class _Home:
    def __init__(self, error=None):
        self.error = error
        self.sends = []

    async def send(self, content, **kwargs):
        self.sends.append((content, kwargs))
        if self.error is not None:
            raise self.error


def _http_error(cls, status):
    return cls(types.SimpleNamespace(status=status, reason="no"), "no")


FORBIDDEN = _http_error(discord.Forbidden, 403)
BROKEN = _http_error(discord.HTTPException, 500)


class _Me:
    """The bot's own member: records the requests, and can refuse them."""

    id = 99

    def __init__(self, edit_error=None, request_error=None):
        self.voice = None
        self.calls = []
        self.edit_error = edit_error
        self.request_error = request_error
        self.during_edit = None

    async def edit(self, **kwargs):
        self.calls.append(("edit", self.voice.channel.id, kwargs))
        if self.during_edit is not None:
            await self.during_edit()
        if self.edit_error is not None:
            raise self.edit_error

    async def request_to_speak(self):
        self.calls.append(("request", self.voice.channel.id))
        if self.request_error is not None:
            raise self.request_error


SPEAK = ("edit", STAGE, {"suppress": False})
ASK = ("request", STAGE)


class _World:
    """A guild with two Stages and a voice channel, and the player being tested."""

    def __init__(self, **errors):
        self.me = _Me(**errors)
        self.guild = types.SimpleNamespace(
            id=1, me=self.me, preferred_locale="en-US", get_channel=self._get_channel
        )
        self.channels = {
            STAGE: _Stage(STAGE, self.guild),
            OTHER_STAGE: _Stage(OTHER_STAGE, self.guild),
            VOICE: _Voice(VOICE, self.guild),
        }
        self.client = types.SimpleNamespace(
            db_pool=None, get_guild=lambda _guild_id: self.guild
        )
        self.new_player()

    def _get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def new_player(self, channel_id=STAGE):
        self.player = player_module.Player(self.client, self.channels[channel_id])
        return self.player

    async def started_by_member(self):
        self.player.home = _Home()
        await self.player.stage.member_started()
        return self.player.home

    def event(self, channel_id, *, suppress=True, session="s1"):
        """Discord's voice state: in the cache at once, the handler still to run."""
        self.me.voice = (
            None
            if channel_id is None
            else types.SimpleNamespace(
                channel=self.channels[channel_id], suppress=suppress
            )
        )
        return self.player.on_voice_state_update(
            {
                "channel_id": None if channel_id is None else str(channel_id),
                "session_id": session,
                "suppress": suppress,
            }
        )


# --- Becoming a speaker -----------------------------------------------------


async def test_with_the_permission_the_bot_speaks_at_once_and_says_nothing():
    world = _World()
    home = await world.started_by_member()

    await world.event(STAGE)
    await world.event(STAGE, suppress=False)  # Discord's answer

    assert world.me.calls == [SPEAK]
    assert home.sends == []


async def test_without_the_permission_the_bot_asks_and_says_so():
    world = _World(edit_error=FORBIDDEN)
    home = await world.started_by_member()

    await world.event(STAGE)

    assert world.me.calls == [SPEAK, ASK]
    ((content, kwargs),) = home.sends
    assert f"<#{STAGE}>" in content
    assert "a moderator must accept" in content
    assert "Mute Members" in content
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


async def test_when_even_asking_is_refused_it_names_the_permissions():
    world = _World(edit_error=FORBIDDEN, request_error=FORBIDDEN)
    home = await world.started_by_member()

    await world.event(STAGE)

    assert world.me.calls == [SPEAK, ASK]
    ((content, _kwargs),) = home.sends
    assert "Mute Members" in content and "Request to Speak" in content
    assert "I asked to speak" not in content


async def test_an_ordinary_voice_channel_costs_no_request():
    # suppress is True there too, in the AFK channel or without Speak.
    world = _World(edit_error=FORBIDDEN)
    world.new_player(VOICE)
    home = await world.started_by_member()

    await world.event(VOICE)

    assert world.me.calls == []
    assert home.sends == []


async def test_a_bot_that_is_not_suppressed_asks_for_nothing():
    world = _World()

    await world.event(STAGE, suppress=False)

    assert world.me.calls == []


# --- One arrival, one request -----------------------------------------------


async def test_a_moderator_who_moves_the_bot_to_the_audience_is_not_undone():
    world = _World()

    await world.event(STAGE)
    await world.event(STAGE, suppress=False)
    await world.event(STAGE, suppress=True)

    assert world.me.calls == [SPEAK]


async def test_two_events_of_one_arrival_send_one_request():
    world = _World()

    await asyncio.gather(world.event(STAGE), world.event(STAGE))

    assert world.me.calls == [SPEAK]


async def test_another_stage_is_a_new_arrival():
    world = _World(edit_error=FORBIDDEN)
    home = await world.started_by_member()

    await world.event(STAGE)
    await world.event(OTHER_STAGE)

    assert [call[:2] for call in world.me.calls] == [
        ("edit", STAGE),
        ("request", STAGE),
        ("edit", OTHER_STAGE),
        ("request", OTHER_STAGE),
    ]
    assert [f"<#{OTHER_STAGE}>" in content for content, _ in home.sends] == [
        False,
        True,
    ]


async def test_a_reconnect_to_the_same_stage_asks_again_but_is_not_repeated():
    world = _World(edit_error=FORBIDDEN)
    home = await world.started_by_member()

    await world.event(STAGE)
    await world.event(None)
    await world.event(STAGE, session="s2")
    await world.event(STAGE, session="s3")  # no leave seen in between

    assert world.me.calls == [SPEAK, ASK] * 3
    assert len(home.sends) == 1


async def test_a_late_event_does_not_act_in_the_channel_the_bot_moved_to():
    world = _World()
    late = world.event(STAGE)
    moved = world.event(OTHER_STAGE)

    await asyncio.gather(late, moved)

    assert [call[:2] for call in world.me.calls] == [("edit", OTHER_STAGE)]


async def test_a_bot_that_left_during_the_first_request_does_not_ask():
    world = _World(edit_error=FORBIDDEN)
    home = await world.started_by_member()
    world.me.during_edit = lambda: world.event(None)

    await world.event(STAGE)

    assert world.me.calls == [SPEAK]
    assert home.sends == []


# --- Failures ---------------------------------------------------------------


@pytest.mark.parametrize(
    "errors, calls",
    [
        ({"edit_error": BROKEN}, [SPEAK]),
        ({"edit_error": FORBIDDEN, "request_error": BROKEN}, [SPEAK, ASK]),
        (
            {
                "edit_error": FORBIDDEN,
                "request_error": discord.ClientException("not connected"),
            },
            [SPEAK, ASK],
        ),
    ],
)
async def test_another_error_is_logged_and_does_not_break_the_join(
    caplog, errors, calls
):
    world = _World(**errors)
    home = await world.started_by_member()

    await world.event(STAGE)

    assert world.me.calls == calls
    assert home.sends == []
    assert "Failed to become a speaker" in caplog.text


async def test_a_home_that_refuses_the_message_does_not_break_the_join(caplog):
    world = _World(edit_error=FORBIDDEN)
    home = await world.started_by_member()
    home.error = FORBIDDEN

    await world.event(STAGE)

    assert len(home.sends) == 1
    assert "Failed to post the Stage notice" in caplog.text


# --- When there is a home, and somebody to tell -----------------------------


async def test_the_message_waits_for_the_home_and_is_sent_once():
    # The answer can come before the connect returns, so before the home is set.
    world = _World(edit_error=FORBIDDEN)

    await world.event(STAGE)
    home = await world.started_by_member()
    await world.player.stage.member_started()

    assert len(home.sends) == 1


async def test_a_bot_accepted_before_the_message_goes_out_says_nothing():
    world = _World(edit_error=FORBIDDEN)

    await world.event(STAGE)
    await world.event(STAGE, suppress=False)
    home = await world.started_by_member()

    assert home.sends == []


async def test_without_a_home_it_is_only_logged(caplog):
    caplog.set_level("INFO", logger="cogs.music.stage")
    world = _World(edit_error=FORBIDDEN)

    await world.event(STAGE)
    await world.player.stage.member_started()

    assert "request to speak: requested" in caplog.text


async def test_a_restored_session_speaks_but_posts_nothing():
    # A restart: a new player, whether or not Discord still showed the bot there.
    world = _World(edit_error=FORBIDDEN)
    world.me.voice = types.SimpleNamespace(channel=world.channels[STAGE], suppress=True)
    world.player.home = home = _Home()

    await world.event(STAGE)

    assert world.me.calls == [SPEAK, ASK]
    assert home.sends == []


async def test_a_member_who_plays_in_a_restored_session_is_told_once():
    world = _World(edit_error=FORBIDDEN)
    world.player.home = home = _Home()
    await world.event(STAGE)
    assert home.sends == []

    cog = types.SimpleNamespace()
    await music.Music._claim_home(cog, world.player, home)
    await music.Music._claim_home(cog, world.player, home)

    assert len(home.sends) == 1


async def test_a_restored_session_dragged_into_a_stage_says_so():
    world = _World(edit_error=FORBIDDEN)
    world.new_player(VOICE)
    world.player.home = home = _Home()

    await world.event(VOICE, suppress=False)
    await world.event(STAGE)

    assert len(home.sends) == 1


async def test_a_member_starting_a_session_is_what_allows_the_message():
    world = _World(edit_error=FORBIDDEN)
    await world.event(STAGE)
    world.player.home = home = _Home()

    async def _defaults(player, member_id=None):
        pass

    cog = types.SimpleNamespace(
        always_on=always_on.AlwaysOnStore(), _apply_server_defaults=_defaults
    )
    await music.Music._init_session(cog, world.player, types.SimpleNamespace(id=5))

    assert len(home.sends) == 1
