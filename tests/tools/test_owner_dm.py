"""The shared owner DM delivery (``tools/owner_dm.py``).

Offline: the bot, its users and ``application_info`` are plain stand-ins.
"""

from __future__ import annotations

import asyncio
import logging
import types

import discord
import pytest

from tools import owner_dm

log = logging.getLogger("tests.owner_dm")

ROLE = discord.TeamMemberRole


class _User:
    def __init__(self, *, raises=None):
        self.sent = []
        self._raises = raises

    async def send(self, text):
        if self._raises is not None:
            raise self._raises
        self.sent.append(text)


def _http_error(cls, status):
    return cls(types.SimpleNamespace(status=status, reason="nope"), "nope")


def _app(*, owner_id=1, team=None):
    """An application owned by ``owner_id``, or by ``team`` ({id: role})."""
    members = [types.SimpleNamespace(id=i, role=r) for i, r in (team or {}).items()]
    return types.SimpleNamespace(
        owner=types.SimpleNamespace(id=owner_id),
        team=types.SimpleNamespace(members=members) if team else None,
    )


def _bot(users=None, *, app=None, uncached=(), **attrs):
    """``users`` maps an id to its _User; an id in ``uncached`` is only
    reachable through fetch_user. ``info_calls``/``fetched`` record the REST
    calls made."""
    users = users or {}
    bot = types.SimpleNamespace(
        owner_id=None, owner_ids=set(), info_calls=0, fetched=[]
    )

    async def application_info():
        bot.info_calls += 1
        if isinstance(app, Exception):
            raise app
        return app

    async def fetch_user(user_id):
        bot.fetched.append(user_id)
        return users[user_id]

    bot.application_info = application_info
    bot.fetch_user = fetch_user
    bot.get_user = lambda uid: None if uid in uncached else users.get(uid)
    vars(bot).update(attrs)
    return bot


async def _deliver(bot):
    return await owner_dm.deliver_owner_dm(
        bot, "hello", kind="new", prefix="TEST-DM", log=log
    )


def _lines(caplog):
    return sorted(r.getMessage() for r in caplog.records if r.name == log.name)


@pytest.fixture(autouse=True)
def _capture_info(caplog):
    caplog.set_level(logging.INFO, logger=log.name)


async def test_a_user_owner_is_resolved_cached_and_reached(caplog):
    owner = _User()
    bot = _bot({7: owner}, app=_app(owner_id=7))

    assert await _deliver(bot) is True
    assert await _deliver(bot) is True

    assert owner.sent == ["hello", "hello"]
    assert bot.owner_id == 7
    assert bot.info_calls == 1
    assert bot.fetched == []
    assert _lines(caplog) == ["TEST-DM kind=new"] * 2


async def test_a_team_owner_is_its_admins_and_developers_only():
    users = {i: _User() for i in (1, 2, 3)}
    team = {1: ROLE.admin, 2: ROLE.developer, 3: ROLE.read_only}
    bot = _bot(users, app=_app(team=team))

    assert await _deliver(bot) is True
    assert await _deliver(bot) is True

    assert [len(users[i].sent) for i in (1, 2, 3)] == [2, 2, 0]
    assert bot.owner_ids == {1, 2}
    assert bot.owner_id is None
    assert bot.info_calls == 1


@pytest.mark.parametrize(
    "attrs, expected",
    [({"owner_id": 5}, {5}), ({"owner_ids": {5, 6}}, {5, 6})],
)
async def test_cached_ids_never_fetch_the_application(attrs, expected):
    bot = _bot(app=_app(owner_id=99), **attrs)

    assert await owner_dm.resolve_owner_ids(bot) == expected
    assert bot.info_calls == 0


async def test_an_uncached_owner_is_fetched():
    owner = _User()
    bot = _bot({5: owner}, owner_id=5, uncached={5})

    assert await _deliver(bot) is True
    assert bot.fetched == [5]
    assert owner.sent == ["hello"]


@pytest.mark.parametrize("closed, reachable", [(1, 2), (2, 1)])
async def test_forbidden_on_one_owner_still_reaches_the_other(
    caplog, closed, reachable
):
    # Both ways round: whichever id the set yields first, one case fails first
    # and the other fails last.
    users = {
        closed: _User(raises=_http_error(discord.Forbidden, 403)),
        reachable: _User(),
    }
    bot = _bot(users, owner_ids={1, 2})

    assert await _deliver(bot) is True
    assert users[reachable].sent == ["hello"]
    assert _lines(caplog) == [
        "TEST-DM kind=new",
        f"TEST-DM-FAILED reason=forbidden owner={closed}",
    ]


@pytest.mark.parametrize(
    "error, reason",
    [
        (_http_error(discord.Forbidden, 403), "forbidden"),
        (_http_error(discord.HTTPException, 500), "http-500"),
        (RuntimeError("network is down"), "unexpected"),
    ],
)
async def test_nobody_reached_returns_false_without_raising(caplog, error, reason):
    bot = _bot({5: _User(raises=error)}, owner_id=5)

    assert await _deliver(bot) is False
    assert _lines(caplog) == [f"TEST-DM-FAILED reason={reason} owner=5"]


async def test_no_owner_resolved_returns_false(caplog):
    bot = _bot(app=_app(team={3: ROLE.read_only}))

    assert await _deliver(bot) is False
    assert _lines(caplog) == ["TEST-DM-FAILED reason=no-owner-resolved"]


async def test_a_failed_resolution_returns_false(caplog):
    bot = _bot(app=RuntimeError("discord is down"))

    assert await _deliver(bot) is False
    assert _lines(caplog) == ["TEST-DM-FAILED reason=owner-resolve-error"]


async def test_a_cancellation_is_not_swallowed():
    bot = _bot({5: _User(raises=asyncio.CancelledError())}, owner_id=5)

    with pytest.raises(asyncio.CancelledError):
        await _deliver(bot)
