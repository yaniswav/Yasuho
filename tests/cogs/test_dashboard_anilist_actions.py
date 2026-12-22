"""``anilist_pingrole_set`` (cogs/system/dashboard_anilist_actions.py).

The storage half (cap, title lookup, clear) runs against Postgres in
``test_anilist_v4a_pg.py``; here the rules that decide whether it is reached.
"""

import dataclasses
import types

import pytest

from cogs.anilist import airing_roles
from cogs.system import dashboard_actions
from cogs.system import dashboard_anilist_actions as aa
from tools import premium

GID = 100
ROLE = 877293049194057728  # past 2**53: must survive as a string


class _Role:
    def __init__(self, *, mentionable=True, default=False):
        self.id = ROLE
        self.mentionable = mentionable
        self._default = default

    def is_default(self):
        return self._default


def _member(*, manage=True, everyone=False):
    return types.SimpleNamespace(
        guild_permissions=types.SimpleNamespace(
            manage_guild=manage, mention_everyone=everyone
        )
    )


@pytest.fixture
def run(monkeypatch):
    """Run the executor over a recorded storage; ``run.writes`` is what it stored."""

    writes = []

    async def _tracked(pool, guild_id, media_id):
        return "Frieren" if (guild_id, media_id) == (GID, 154587) else None

    async def _set(pool, guild_id, media_id, role_id, title, limit):
        writes.append(("set", guild_id, media_id, role_id, title, limit))
        return limit != 0

    async def _clear(pool, guild_id, media_id):
        writes.append(("clear", guild_id, media_id))

    monkeypatch.setattr(airing_roles, "tracked_title", _tracked)
    monkeypatch.setattr(airing_roles, "set_role", _set)
    monkeypatch.setattr(airing_roles, "clear_role", _clear)

    async def _run(payload, *, actor=None, role=None, bot_everyone=False, limit=1):
        guild = types.SimpleNamespace(
            id=GID,
            me=_member(everyone=bot_everyone),
            get_role=lambda role_id: role if role and role_id == role.id else None,
        )
        limits = dataclasses.replace(premium.GUILD_FREE, max_airing_roles=limit)
        bot = types.SimpleNamespace(
            db_pool=None,
            get_guild=lambda guild_id: guild,
            premium=types.SimpleNamespace(for_guild=lambda guild_id: limits),
        )
        return await aa._exec_pingrole_set(bot, GID, payload, actor or _member())

    _run.writes = writes
    return _run


SET = {"media_id": 154587, "role_id": str(ROLE)}


def test_the_kind_is_in_the_queue_table():
    kind = "anilist_pingrole_set"
    assert dashboard_actions._EXECUTORS[kind] is aa.EXECUTORS[kind]
    assert kind in dashboard_actions._ACTOR_KINDS


@pytest.mark.parametrize("media_id", [154587, "154587"])
async def test_sets_a_mentionable_role_under_the_current_cap(run, media_id):
    result = await run({**SET, "media_id": media_id}, role=_Role(), limit=100)
    assert result == {"ok": True, "media_id": 154587, "role_id": str(ROLE)}
    assert run.writes == [("set", GID, 154587, ROLE, "Frieren", 100)]


async def test_null_clears_even_a_title_no_longer_tracked(run):
    result = await run({"media_id": 7, "role_id": None})
    assert result == {"ok": True, "media_id": 7, "role_id": None}
    assert run.writes == [("clear", GID, 7)]


@pytest.mark.parametrize(
    "actor_everyone, bot_everyone, allowed",
    [(True, True, True), (True, False, False), (False, True, False)],
)
async def test_a_protected_role_needs_mention_everyone_on_both_sides(
    run, actor_everyone, bot_everyone, allowed
):
    result = await run(
        SET,
        actor=_member(everyone=actor_everyone),
        role=_Role(mentionable=False),
        bot_everyone=bot_everyone,
    )
    assert result["ok"] is allowed and bool(run.writes) is allowed
    assert allowed or result["error"] == "role_not_mentionable"


async def test_everyone_is_never_a_ping_role(run):
    result = await run(
        SET, actor=_member(everyone=True), role=_Role(default=True), bot_everyone=True
    )
    assert result == {"ok": False, "error": "role_not_mentionable"} and not run.writes


async def test_refusals_write_nothing(run):
    for payload in (
        {},
        {"media_id": 154587},  # an absent role must never read as "clear"
        {"role_id": None},
        {"media_id": True, "role_id": None},
        {"media_id": 2**31, "role_id": None},
        {"media_id": "86a", "role_id": None},
    ):
        assert (await run(payload))["error"] == "bad_payload"
    assert (await run({**SET, "media_id": 7}, role=_Role()))["error"] == "title_not_tracked"
    assert (await run(SET))["error"] == "role_not_found"
    assert (await run({**SET, "role_id": "x"}))["error"] == "role_not_found"
    for payload in (SET, {**SET, "role_id": None}):
        result = await run(payload, actor=_member(manage=False), role=_Role())
        assert result == {"ok": False, "error": "actor_missing_manage_guild"}
    assert run.writes == []


async def test_the_cap_is_named(run):
    result = await run(SET, role=_Role(), limit=0)
    assert result == {"ok": False, "error": "limit_reached", "limit": 0}
