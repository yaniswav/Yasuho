"""The warn escalation DM reaches a member the rule kicks or bans.

It used to be sent after the kick/ban, when the member usually shares no guild
with the bot any more: Discord refused it (50007) and every escalation left a
traceback in the log. Kick/ban now DM first (best effort, never blocking the
action) and correct the DM if the action fails; a timeout keeps DMing after a
successful action.

Pure fakes only - no Discord, DB or network.
"""

import logging
import types

import discord
import pytest

from cogs.moderation import warns as warns_mod
from cogs.moderation.warns import Warns
from tools import warn_escalation


class _Role:
    def __init__(self, position):
        self.position = position

    def __ge__(self, other):
        return self.position >= other.position


class _Dm:
    def __init__(self, events):
        self.events = events

    async def edit(self, *, content):
        self.events.append("dm_edit")
        self.content = content


class _Member:
    bot = False

    def __init__(self, events, dm_error=None):
        self.id = 2
        self.mention = "<@2>"
        self.top_role = _Role(1)
        self.display_avatar = types.SimpleNamespace(url="https://example.test/a.png")
        self.events = events
        self.dm_error = dm_error

    async def send(self, content):
        self.events.append("dm")
        if self.dm_error is not None:
            raise self.dm_error
        return _Dm(self.events)


class _Ctx:
    def __init__(self, events, member):
        self.events = events
        self.author = types.SimpleNamespace(
            id=1,
            mention="<@1>",
            top_role=_Role(10),
            guild_permissions=types.SimpleNamespace(administrator=False),
        )
        self.guild = types.SimpleNamespace(
            id=10,
            name="Guild",
            owner_id=100,
            me=types.SimpleNamespace(top_role=_Role(50)),
            get_member={member.id: member}.get,
        )

    async def send(self, *args, **kwargs):
        self.events.append("ctx_send")

        async def edit(**_kwargs):
            self.events.append("card_edit")

        return types.SimpleNamespace(edit=edit)


def _forbidden():
    return discord.Forbidden(
        types.SimpleNamespace(status=403, reason="Forbidden"), "Cannot send messages to this user"
    )


async def _run(monkeypatch, action, *, ok=True, dm_error=None):
    events = []
    member = _Member(events, dm_error=dm_error)
    ctx = _Ctx(events, member)
    rule = {"threshold": 3, "action": action, "duration": 600}

    async def _record_warn(*_a, **_kw):
        return 7, 3

    async def _policy(*_a, **_kw):
        return [rule], False

    async def _apply(_bot, _guild, _member, _rule):
        events.append("action")
        return ok

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(warns_mod.modactions, "record_warn", _record_warn)
    monkeypatch.setattr(warns_mod.modactions, "load_escalation_policy", _policy)
    monkeypatch.setattr(warns_mod.modactions, "apply_escalation_action", _apply)
    monkeypatch.setattr(warn_escalation, "action_for_count", lambda _p, _c: rule)

    async def _locale(*_a, **_kw):
        return "en"

    monkeypatch.setattr(warns_mod.i18n, "resolve_locale", _locale)
    cog = Warns(types.SimpleNamespace(db_pool=None))
    monkeypatch.setattr(cog, "_post_modlog", _noop)
    await Warns.warn.callback(cog, ctx, member, reason="spam")
    return events


@pytest.mark.parametrize("action", [warn_escalation.KICK, warn_escalation.BAN])
async def test_kick_and_ban_dm_before_the_action(monkeypatch, action):
    events = await _run(monkeypatch, action)

    assert events == ["ctx_send", "dm", "action"]


@pytest.mark.parametrize("action", [warn_escalation.KICK, warn_escalation.BAN])
async def test_a_failed_action_corrects_the_dm(monkeypatch, action):
    events = await _run(monkeypatch, action, ok=False)

    # The failure notice follows, and "you have been kicked" becomes the warn alone.
    assert events == ["ctx_send", "dm", "action", "ctx_send", "dm_edit"]


async def test_closed_dms_never_block_the_action_or_log_an_error(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    events = await _run(monkeypatch, warn_escalation.KICK, dm_error=_forbidden())

    # The card then says that the member was not told.
    assert events == ["ctx_send", "dm", "action", "card_edit"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_timeout_still_dms_after_a_successful_action(monkeypatch):
    events = await _run(monkeypatch, warn_escalation.TIMEOUT)

    assert events == ["ctx_send", "action", "dm"]


async def test_a_failed_timeout_only_tells_about_the_warn(monkeypatch):
    events = await _run(monkeypatch, warn_escalation.TIMEOUT, ok=False)

    assert events == ["ctx_send", "action", "ctx_send", "dm"]
