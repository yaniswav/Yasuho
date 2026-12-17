"""``?mute`` / ``?unmute`` lifecycle edge cases.

* A Muted role deleted by an admin left its id in the cache and the muterole
  row, so every later mute called ``add_roles(None)`` and failed for good:
  mute now treats a stale id like a missing role and recreates it.
* ``add_roles`` succeeds on a member who already has the role, so the
  "Already Muted" reply (parked in the except block) never fired and every
  re-mute filed a duplicate case: mute now checks membership first.

Pure fakes only - no Discord, DB or network.
"""

import types

import discord

from cogs.moderation import moderation


class _Role:
    def __init__(self, role_id, position=1):
        self.id = role_id
        self.position = position
        self.permissions = discord.Permissions.none()

    def __ge__(self, other):
        return self.position >= other.position


class _Member:
    """Stands in for the ``discord.Member`` the converter would hand the command."""

    def __init__(self, uid, top_pos, roles=None):
        self.id = uid
        self.top_role = _Role(0, top_pos)
        self.roles = list(roles or [])
        self.added = []
        self.removed = []

    async def add_roles(self, role, reason=None):
        if role is None:
            raise AttributeError("'NoneType' object has no attribute 'id'")
        self.added.append(role)
        self.roles.append(role)

    async def remove_roles(self, role, reason=None):
        self.removed.append(role)


def _author(uid=1, top_pos=50):
    return _Member(uid, top_pos)


class _Pool:
    def __init__(self):
        self.executed = []

    async def execute(self, query, *args):
        self.executed.append((query, args))


class _Ctx:
    def __init__(self, author, target, roles, owner_id=999, bot_top_pos=60):
        self.author = author
        members = {m.id: m for m in (author, target)}
        self.guild = types.SimpleNamespace(
            id=1,
            owner_id=owner_id,
            me=types.SimpleNamespace(top_role=_Role(0, bot_top_pos)),
            roles=roles,
            get_member=members.get,
        )
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _cog(monkeypatch, mute_role_id=None):
    bot = types.SimpleNamespace(db_pool=_Pool(), muteroles={})
    if mute_role_id is not None:
        bot.muteroles[1] = mute_role_id
    cog = moderation.Moderation(bot)
    cases = []

    async def _create_case(pool, guild_id, user_id, mod_id, action, reason=None):
        cases.append((action, user_id))
        return len(cases)

    async def _post_modlog(guild, embed):
        return None

    monkeypatch.setattr(moderation.modactions, "create_case", _create_case)
    monkeypatch.setattr(cog, "_post_modlog", _post_modlog)
    return cog, cases


async def test_mute_recreates_a_deleted_mute_role(monkeypatch):
    # The cache (and row) still point at role 99, which no longer exists.
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    fresh = _Role(123)
    created = []

    async def _ensure(guild):
        created.append(guild.id)
        return fresh

    monkeypatch.setattr(cog, "_ensure_mute_role", _ensure)
    user = _Member(2, top_pos=5)
    ctx = _Ctx(_author(), user, roles=[])

    await cog.mute.callback(cog, ctx, user, reason="spam")

    assert created == [1]
    assert user.added == [fresh]
    assert cases == [("mute", 2)]


async def test_mute_reuses_a_mute_role_that_still_exists(monkeypatch):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)

    async def _ensure(guild):  # pragma: no cover - must not run
        raise AssertionError("an existing mute role must not be recreated")

    monkeypatch.setattr(cog, "_ensure_mute_role", _ensure)
    user = _Member(2, top_pos=5)
    ctx = _Ctx(_author(), user, roles=[role])

    await cog.mute.callback(cog, ctx, user, reason="spam")

    assert user.added == [role]
    assert cases == [("mute", 2)]


async def test_mute_on_an_already_muted_member_files_no_case(monkeypatch):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=5, roles=[role])
    ctx = _Ctx(_author(), user, roles=[role])

    await cog.mute.callback(cog, ctx, user, reason="again")

    assert user.added == []
    assert cases == []
    assert cog.bot.db_pool.executed == []
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "Already Muted"
