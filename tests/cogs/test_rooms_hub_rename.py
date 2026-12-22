"""Renaming a hub's channels says what happened to each, and never waits for minutes.

Discord allows two name changes per channel every ten minutes; past that, discord.py
sleeps out the rate limit inside the request. The rename used to wait for it, and to
answer "those channels are missing" when Discord had refused.

Typography rule: ASCII '-' and '...' only.
"""

from __future__ import annotations

import asyncio
import types
from unittest import mock

import discord
import pytest

from cogs.config import rooms, rooms_config
from tools import autoroom

CATEGORY_ID = 444
TRIGGER_ID = 555


def _http(cls, status):
    return cls(types.SimpleNamespace(status=status, reason="no"), "no")


async def _hang():
    await asyncio.sleep(3600)


class _Renaming:
    def __init__(self, channel_id, name, answer=None):
        self.id = channel_id
        self.name = name
        self.asked = []
        self._answer = answer

    async def edit(self, *, name):
        self.asked.append(name)
        if self._answer is _hang:
            await _hang()
        elif self._answer is not None:
            raise self._answer


class _Voice(_Renaming, discord.VoiceChannel):
    pass


class _Category(_Renaming, discord.CategoryChannel):
    pass


def _setup(category_answer=None, trigger_answer=None, missing=()):
    category = _Category(CATEGORY_ID, "RANKED", category_answer)
    trigger = _Voice(TRIGGER_ID, "Join", trigger_answer)
    channels = {c.id: c for c in (category, trigger) if c.id not in missing}
    guild = types.SimpleNamespace(id=100, get_channel=channels.get)
    cog = rooms.TemporaryRooms.__new__(rooms.TemporaryRooms)
    hub = autoroom.default_hub(
        id="abc12345", category_id=CATEGORY_ID, hub_channel_id=TRIGGER_ID
    )
    cog._load_hubs = mock.AsyncMock(return_value=[hub])
    return cog, guild, category, trigger


async def _rename(cog, guild, category_name="NEW", hub_name="Join me"):
    return await cog._rename_hub_channels(
        guild, "abc12345", category_name=category_name, hub_name=hub_name
    )


async def test_both_channels_are_renamed():
    cog, guild, category, trigger = _setup()

    outcome = await _rename(cog, guild)

    assert (outcome.category, outcome.trigger) == ("renamed", "renamed")
    assert (category.asked, trigger.asked) == (["NEW"], ["Join me"])
    assert outcome.message == "Renamed the category & join-to-create channel."


async def test_a_name_that_does_not_change_costs_no_request():
    """A request would use up one of the two renames Discord allows."""
    cog, guild, category, trigger = _setup()

    outcome = await _rename(cog, guild, category_name="RANKED")

    assert (outcome.category, outcome.trigger) == ("unchanged", "renamed")
    assert category.asked == []


async def test_a_blank_name_is_not_asked_for():
    cog, guild, category, trigger = _setup()

    outcome = await _rename(cog, guild, category_name=None, hub_name="")

    assert (outcome.category, outcome.trigger) == (None, None)
    assert category.asked == trigger.asked == []
    assert outcome.message


@pytest.mark.parametrize(
    "answer, status",
    [
        (_http(discord.Forbidden, 403), "failed"),
        (_http(discord.NotFound, 404), "missing"),
        (ConnectionError("reset"), "unconfirmed"),
    ],
)
async def test_each_channel_reports_its_own_outcome(answer, status):
    cog, guild, category, trigger = _setup(trigger_answer=answer)

    outcome = await _rename(cog, guild)

    assert (outcome.category, outcome.trigger) == ("renamed", status)
    assert "Renamed the category." in outcome.message
    assert "Renamed the category & " not in outcome.message


async def test_a_missing_channel_is_reported():
    cog, guild, category, trigger = _setup(missing={CATEGORY_ID})

    outcome = await _rename(cog, guild)

    assert (outcome.category, outcome.trigger) == ("missing", "renamed")


async def test_a_rate_limited_rename_is_given_up_on_as_unconfirmed(monkeypatch):
    monkeypatch.setattr(rooms, "RENAME_TIMEOUT_SECONDS", 0.01)
    cog, guild, category, trigger = _setup(category_answer=_hang)

    outcome = await asyncio.wait_for(_rename(cog, guild), 5)

    assert (outcome.category, outcome.trigger) == ("unconfirmed", "renamed")
    assert "may be unchanged: category." in outcome.message


async def test_an_unknown_hub_is_not_found():
    cog, guild, category, trigger = _setup()

    outcome = await cog._rename_hub_channels(
        guild, "deadbeef", category_name="NEW", hub_name=None
    )

    assert outcome.found is False
    assert category.asked == []


async def test_the_panel_sends_the_sentence_not_the_record():
    cog, guild, category, trigger = _setup()
    send = mock.AsyncMock()
    interaction = types.SimpleNamespace(
        guild=guild,
        response=types.SimpleNamespace(defer=mock.AsyncMock()),
        followup=types.SimpleNamespace(send=send),
    )
    modal = types.SimpleNamespace(
        cog=cog,
        panel=types.SimpleNamespace(_rerender=mock.AsyncMock()),
        hub_id="abc12345",
        category_input=types.SimpleNamespace(value="NEW"),
        hub_input=types.SimpleNamespace(value="Join"),
    )

    await rooms_config._RenameChannelsModal.on_submit(modal, interaction)

    (sent,) = send.await_args.args
    assert isinstance(sent, str) and "Renamed the category." in sent
