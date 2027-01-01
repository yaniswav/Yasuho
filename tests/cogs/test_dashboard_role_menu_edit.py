"""The ``role_menu_edit`` executor (cogs/system/dashboard_actions.py), with the real
menu view. Only Discord and Postgres are faked.

Typography rule: ASCII '-' and '...' only.
"""

import asyncio
import json
import types

import discord
import pytest

from cogs.config import rolemenus
from cogs.system import dashboard_actions
from tools import i18n, role_menus

GID = 100
MID = 877293049194057728  # past 2**53: must survive as a string
CID = MID + 1
BLUE, RED, HIGH, TOP, GONE = 11, 12, 13, 14, 15
STORED = {
    "title": "Colors",
    "description": "",
    "colour": None,
    "exclusive": False,
    "options": [{"role_id": str(BLUE), "label": "Bleu"}],
}


def _http(cls=discord.HTTPException, status=500):
    return cls(types.SimpleNamespace(status=status, reason="x"), "boom")


class _Role:
    managed = False

    def __init__(self, role_id, position):
        self.id = role_id
        self.position = position

    def is_default(self):
        return False

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position


class _Message:
    def __init__(self, colour=0x123456, errors=()):
        self.embeds = [discord.Embed(title="Colors", colour=colour)] if colour else []
        self.errors = list(errors)  # one per edit, None when it goes through
        self.edits = []
        self.on_edit = None
        self.wait = []  # one event per edit: Discord answers when it is set

    async def edit(self, **kwargs):
        if self.wait:
            await self.wait.pop(0).wait()
        error = self.errors.pop(0) if self.errors else None
        if error:
            raise error
        self.edits.append(kwargs)
        if self.on_edit:
            self.on_edit()


class _Pool:
    def __init__(self, guild_id=GID, config=STORED):
        self.row = {"guild_id": guild_id, "channel_id": CID, "config": json.dumps(config)}
        self.write_error = None
        self.writes = 0

    def _match(self, message_id, guild_id):
        return self.row and message_id == MID and guild_id == self.row["guild_id"]

    async def fetchrow(self, query, message_id, guild_id):
        assert "FROM role_menus" in query
        return dict(self.row) if self._match(message_id, guild_id) else None

    async def fetch(self, query, message_id, guild_id):
        assert query.startswith("DELETE FROM role_menus")
        if not self._match(message_id, guild_id):
            return []
        row, self.row = self.row, None
        return [row]

    async def fetchval(self, query, message_id, guild_id, config):
        assert query.startswith("UPDATE role_menus SET config")
        if self.write_error:
            raise self.write_error
        if not self._match(message_id, guild_id):
            return None
        self.writes += 1
        self.row["config"] = config
        return message_id


class _Env:
    """A server with one posted menu, seen by a member whose top role is at 5."""

    def __init__(self, message=None, pool=None):
        self.message = message or _Message()
        self.fetch_error = None
        self.db_pool = pool or _Pool()
        self.views = []
        self.cog = None
        roles = [_Role(BLUE, 1), _Role(RED, 2), _Role(HIGH, 7), _Role(TOP, 50)]
        self.roles = {role.id: role for role in roles}
        self.rights = discord.Permissions(view_channel=True, send_messages=True)
        self.channels = {
            CID: types.SimpleNamespace(
                id=CID, fetch_message=self._fetch, permissions_for=lambda _member: self.rights
            )
        }
        self.guild = types.SimpleNamespace(
            id=GID,
            owner_id=1,
            me=types.SimpleNamespace(top_role=_Role(99, 10), guild_permissions=discord.Permissions.all()),
            get_role=self.roles.get,
            get_channel_or_thread=self.channels.get,
        )
        self.actor = types.SimpleNamespace(id=2, guild=self.guild, top_role=_Role(98, 5))

    async def _fetch(self, message_id):
        assert message_id == MID
        if self.fetch_error:
            raise self.fetch_error
        return self.message

    def get_guild(self, guild_id):
        return self.guild if guild_id == GID else None

    def get_cog(self, name):
        return self.cog if name == "RoleMenus" else None

    def add_view(self, view, *, message_id):
        self.views.append((message_id, view))

    async def edit(self, options=((BLUE, "Blue"),), message_id=str(MID), **config):
        options = [{"role_id": str(rid), "label": label} for rid, label in options]
        return await dashboard_actions._exec_role_menu_edit(
            self,
            GID,
            {"message_id": message_id, "config": {"options": options, **config}},
            self.actor,
        )

    def assert_untouched(self):
        assert self.message.edits == [] and self.views == []
        assert json.loads(self.db_pool.row["config"]) == STORED


def _select(view):
    [select] = view.children
    return select


@pytest.fixture(autouse=True)
def _locale(monkeypatch):
    async def _fr(bot, guild):
        return "fr"

    monkeypatch.setattr(i18n, "resolve_guild_locale", _fr)


async def test_the_same_message_gets_the_new_menu_and_the_row_follows():
    env = _Env()
    result = await env.edit(
        [(RED, "Red"), (BLUE, "Blue")],
        title="Pick",
        description="One only",
        colour=0xFF0000,
        exclusive=True,
        placeholder="Go",
    )

    assert result == {
        "ok": True,
        "message_id": str(MID),
        "channel_id": str(CID),
        "options": 2,
    }
    [edit] = env.message.edits
    assert set(edit) == {"embed", "view"}
    embed = edit["embed"]
    assert (embed.title, embed.description, embed.colour.value) == (
        "Pick",
        "One only",
        0xFF0000,
    )
    assert embed.fields[0].value == f"<@&{RED}> <@&{BLUE}>"
    select = _select(edit["view"])
    assert select.custom_id == f"rolemenu:{MID}"
    assert [(o.value, o.label) for o in select.options] == [
        (str(RED), "Red"),
        (str(BLUE), "Blue"),
    ]
    assert (select.placeholder, select.max_values) == ("Go", 1)
    # Clicks are answered by the new view, now and after a restart.
    assert env.views == [(MID, edit["view"])]
    assert role_menus.load_config(env.db_pool.row["config"]) == select.config


async def test_what_the_config_leaves_out_is_cleared_and_said_in_the_server_language():
    env = _Env(pool=_Pool(config={**STORED, "placeholder": "Old", "exclusive": True}))
    assert (await env.edit())["ok"]
    embed, view = env.message.edits[0]["embed"], env.message.edits[0]["view"]
    with i18n.locale("fr"):
        assert embed.title == i18n._("Pick your roles") != "Pick your roles"
        assert _select(view).placeholder == i18n._("Pick your roles...")
    stored = json.loads(env.db_pool.row["config"])
    assert stored["exclusive"] is False and "placeholder" not in stored


async def test_long_texts_are_cut_to_what_discord_takes():
    env = _Env()
    long = "x" * 5000
    result = await env.edit(
        [(BLUE, "a"), (BLUE, "b")], title=long, description=long, placeholder=long
    )
    assert result["options"] == 1  # the same role twice counts once
    embed, view = env.message.edits[0]["embed"], env.message.edits[0]["view"]
    assert (len(embed.title), len(embed.description)) == (256, 2000)
    assert len(_select(view).placeholder) == 150


@pytest.mark.parametrize("colour", [0x123456, 0])
async def test_no_colour_keeps_the_one_of_the_message(colour):
    message = _Message()
    message.embeds[0].colour = colour
    env = _Env(message)
    assert (await env.edit(colour=None))["ok"]
    assert message.edits[0]["embed"].colour.value == colour
    assert json.loads(env.db_pool.row["config"])["colour"] is None


async def test_a_message_without_its_embed_gets_one_back():
    env = _Env(_Message(colour=None))
    assert (await env.edit())["ok"]
    assert env.message.edits[0]["embed"].colour is not None


async def test_every_refused_role_is_named_and_nothing_changes():
    env = _Env()
    result = await env.edit(
        [(GONE, "a"), (BLUE, "b"), (HIGH, "c"), (TOP, "d"), (GONE + 1, "e")]
    )
    assert result == {
        "ok": False,
        "error": "role_above_actor",
        "failures": [
            {"role_id": str(GONE), "reason": "bad_role"},
            {"role_id": str(HIGH), "reason": "role_above_actor"},
            {"role_id": str(TOP), "reason": "role_not_assignable"},
            {"role_id": str(GONE + 1), "reason": "bad_role"},
        ],
    }
    assert (await env.edit([(GONE, "a"), (TOP, "b")]))["error"] == "role_not_assignable"
    only_gone = await env.edit([(GONE, "a"), (BLUE, "b")])
    assert only_gone == {
        "ok": False,
        "error": "bad_role",
        "failures": [{"role_id": str(GONE), "reason": "bad_role"}],
    }
    env.assert_untouched()


async def test_a_role_already_in_the_menu_is_checked_again():
    env = _Env()
    env.roles[BLUE].position = 7  # moved above the person since the menu was posted
    assert (await env.edit())["error"] == "role_above_actor"
    env.assert_untouched()


@pytest.mark.parametrize(
    ("options", "code"),
    [
        (None, "no_options"),
        ({}, "no_options"),
        ([], "no_options"),
        ([{"role_id": str(n)} for n in range(1, 27)], "too_many_options"),
        ([{"role_id": str(BLUE)}, "x"], "bad_role"),
        ([{"role_id": str(BLUE)}, {"label": "x"}], "bad_role"),
        ([{"role_id": str(BLUE)}, {"role_id": "abc"}], "bad_role"),
    ],
)
async def test_an_unusable_option_list_is_refused_whole(options, code):
    env = _Env()
    result = await dashboard_actions._exec_role_menu_edit(
        env, GID, {"message_id": str(MID), "config": {"options": options}}, env.actor
    )
    assert result == {"ok": False, "error": code}
    env.assert_untouched()


@pytest.mark.parametrize("config", [None, "x", []])
async def test_a_missing_config_is_refused(config):
    env = _Env()
    result = await dashboard_actions._exec_role_menu_edit(
        env, GID, {"message_id": str(MID), "config": config}, env.actor
    )
    assert result == {"ok": False, "error": "no_options"}


async def test_a_menu_is_not_edited_where_the_person_may_not_write():
    env = _Env()
    env.rights = discord.Permissions(view_channel=True)
    assert await env.edit() == {"ok": False, "error": "actor_cannot_post"}
    assert env.message.edits == [] and env.db_pool.writes == 0


async def test_only_a_menu_of_this_server_can_be_edited():
    env = _Env(pool=_Pool(guild_id=GID + 1))
    assert await env.edit() == {"ok": False, "error": "menu_not_found"}
    env.assert_untouched()
    for bad in (None, "", "abc", "0", True):
        result = await env.edit(message_id=bad)
        assert result == {"ok": False, "error": "message_not_found"}


async def test_a_missing_server_or_channel_has_its_code():
    env = _Env()
    env.channels.clear()
    assert (await env.edit())["error"] == "channel_not_found"
    env.guild.me = None
    assert (await env.edit())["error"] == "guild_unavailable"
    env.guild = None
    assert (await env.edit())["error"] == "guild_unavailable"
    env.assert_untouched()


@pytest.mark.parametrize("step", ["fetch", "edit"])
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (_http(discord.NotFound, 404), "message_not_found"),
        (_http(discord.Forbidden, 403), "edit_failed"),
        (_http(), "edit_failed"),
    ],
)
async def test_what_discord_refuses_leaves_the_menu_alone(step, error, code):
    env = _Env()
    if step == "fetch":
        env.fetch_error = error
    else:
        env.message.errors = [error]
    assert await env.edit() == {"ok": False, "error": code}
    env.assert_untouched()


@pytest.mark.parametrize("second", [None, _http()])
async def test_an_edit_that_cannot_be_stored_is_put_back(second):
    env = _Env()
    env.message.errors = [None, second]
    old_embeds = env.message.embeds
    env.db_pool.write_error = RuntimeError("db down")
    # The queue turns the exception into internal_error.
    with pytest.raises(RuntimeError, match="db down"):
        await env.edit([(RED, "Red")])
    assert env.views == []
    if second is None:
        put_back = env.message.edits[1]
        assert put_back["embeds"] is old_embeds
        select = _select(put_back["view"])
        assert [(o.value, o.label) for o in select.options] == [(str(BLUE), "Bleu")]
        # A pick is compared with ints.
        assert select.config["options"][0]["role_id"] == BLUE


@pytest.mark.parametrize("second", [None, _http(discord.NotFound, 404)])
async def test_a_menu_deleted_meanwhile_does_not_come_back(second):
    env = _Env()
    env.message.errors = [None, second]
    env.message.on_edit = lambda: setattr(env.db_pool, "row", None)
    assert await env.edit() == {"ok": False, "error": "menu_not_found"}
    assert env.db_pool.writes == 0 and env.views == []
    if second is None:
        assert env.message.edits[1] == {"view": None}


@pytest.mark.parametrize("limit", [1, 2])
async def test_a_server_at_its_cap_can_edit_but_not_an_archived_menu(limit, monkeypatch):
    env = _Env()
    env.cog = rolemenus.RoleMenus(env)
    env.cog._guild_menus[GID] = {MID - 5, MID}
    monkeypatch.setattr(env.cog, "effective_max_menus", lambda guild_id: limit)
    if limit == 2:
        assert (await env.edit())["ok"]
    else:
        assert await env.edit() == {"ok": False, "error": "menu_archived"}
        env.assert_untouched()


async def test_two_edits_of_a_menu_never_overlap():
    """Discord answering the first one last must not leave its menu in the table."""
    env = _Env()
    slow, fast = asyncio.Event(), asyncio.Event()
    env.message.wait = [slow, fast]
    fast.set()
    first = asyncio.create_task(env.edit([(BLUE, "Blue")]))
    second = asyncio.create_task(env.edit([(RED, "Red")]))
    for _turn in range(20):
        await asyncio.sleep(0)
    assert env.message.edits == [] and not second.done()
    slow.set()
    assert (await first)["ok"] and (await second)["ok"]
    shown = _select(env.message.edits[-1]["view"])
    assert [option.value for option in shown.options] == [str(RED)]
    assert role_menus.load_config(env.db_pool.row["config"]) == shown.config
    assert env.views[-1] == (MID, env.message.edits[-1]["view"])
    del first, second
    assert MID not in dashboard_actions._menu_locks


async def test_a_deletion_waits_for_the_edit_under_way():
    env = _Env()
    slow, now = asyncio.Event(), asyncio.Event()
    now.set()
    env.message.wait = [slow, now]
    edit = asyncio.create_task(env.edit())
    for _turn in range(20):
        await asyncio.sleep(0)
    delete = asyncio.create_task(
        dashboard_actions._exec_role_menu_delete(
            env, GID, {"message_id": str(MID)}, env.actor
        )
    )
    for _turn in range(20):
        await asyncio.sleep(0)
    assert env.db_pool.row is not None
    slow.set()
    assert (await edit)["ok"] and await delete == {"ok": True}
    assert env.db_pool.row is None
    assert env.message.edits[-1] == {"view": None}
