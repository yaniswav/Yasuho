"""``?mute`` / ``?unmute`` lifecycle edge cases.

* A Muted role deleted by an admin left its id in the cache and the muterole
  row, so every later mute called ``add_roles(None)`` and failed for good:
  mute now treats a stale id like a missing role and recreates it.
* ``add_roles`` succeeds on a member who already has the role, so the
  "Already Muted" reply (parked in the except block) never fired and every
  re-mute filed a duplicate case: mute now checks membership first.
* ``unmute`` ran no hierarchy check, so a muted moderator who kept Manage
  Messages could ``/unmute`` themselves, or lift a mute a superior applied.
  It now runs ``modchecks.hierarchy_error`` like mute/kick/ban.

Pure fakes only - no Discord, DB or network.
"""

import contextlib
import types

import discord
import pytest
from discord.ext import commands

from cogs.moderation import moderation
from tools import i18n


class _Role:
    def __init__(self, role_id, position=1):
        self.id = role_id
        self.position = position
        self.name = "Muted"
        self.permissions = discord.Permissions.none()

    def __ge__(self, other):
        return self.position >= other.position


class _Member:
    """Stands in for the ``discord.Member`` the converter would hand the command."""

    def __init__(self, uid, top_pos, roles=None):
        self.id = uid
        self.mention = f"<@{uid}>"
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

    @contextlib.asynccontextmanager
    async def typing(self):
        self.typed = True
        yield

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

    async def _guild_locale(_bot, _guild):
        return "en"

    monkeypatch.setattr(moderation.i18n, "resolve_guild_locale", _guild_locale)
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
    # One line and one card, and something showed during the long part.
    assert ctx.typed
    assert [args for args, _kwargs in ctx.sent if args] == [
        ("I created the role `Muted` for this server.",)
    ]


async def test_a_mute_role_above_mine_says_what_to_move(monkeypatch):
    role = _Role(99, position=70)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=5)
    ctx = _Ctx(_author(), user, roles=[role])

    await cog.mute.callback(cog, ctx, user, reason="spam")

    assert user.added == [] and cases == []
    ((args, _kwargs),) = ctx.sent
    assert "it is above mine" in args[0]


@pytest.mark.parametrize(
    "reason, warned",
    [
        ("10m spam", True),
        ("2 jours de pause", True),
        ("1h", True),
        ("10m, spam", True),
        ("1 day.", True),
        ("1h30 spam", True),
        ("10分スパム", True),
        ("3日間ミュート", True),
        ("2 μέρες", True),
        ("7 days ban", True),
        ("1 mois", True),
        ("spam 10m", False),
        ("2 he said", False),
        ("3 mi amigo", False),
        ("2 se pelean", False),
        ("3 d'affilée", False),
        ("2x spam", False),
        ("1st offence", False),
        ("24/7 spam", False),
        ("3 warnings already", False),
        (None, False),
    ],
)
async def test_a_reason_that_starts_with_a_duration_is_pointed_out(
    monkeypatch, reason, warned
):
    role = _Role(99)
    cog, _cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=5)
    ctx = _Ctx(_author(), user, roles=[role])
    with i18n.locale("fr"):
        await cog.mute.callback(cog, ctx, user, reason=reason)
    ((_args, kwargs),) = ctx.sent
    names = [field.name for field in kwargs["embed"].fields]
    assert ("This mute has no end" in names) is warned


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


async def test_unmute_refuses_self(monkeypatch):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    mod = _Member(1, top_pos=50, roles=[role])
    ctx = _Ctx(mod, mod, roles=[role])

    await cog.unmute.callback(cog, ctx, mod)

    assert mod.removed == []
    assert cases == []
    assert "yourself" in ctx.sent[-1][0][0]


async def test_unmute_refuses_a_target_ranked_at_or_above_the_invoker(monkeypatch):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    senior = _Member(2, top_pos=50, roles=[role])
    ctx = _Ctx(_author(top_pos=50), senior, roles=[role])

    await cog.unmute.callback(cog, ctx, senior)

    assert senior.removed == []
    assert cases == []


async def test_unmute_still_lifts_a_lower_ranked_members_mute(monkeypatch):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=5, roles=[role])
    ctx = _Ctx(_author(), user, roles=[role])

    await cog.unmute.callback(cog, ctx, user)

    assert user.removed == [role]
    assert cases == [("unmute", 2)]


async def test_owner_may_unmute_a_member_ranked_above_them(monkeypatch):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=55, roles=[role])
    ctx = _Ctx(_author(uid=1, top_pos=10), user, roles=[role], owner_id=1)

    await cog.unmute.callback(cog, ctx, user)

    assert user.removed == [role]


def test_unmute_slash_and_prefix_share_the_checked_callback():
    # /unmute and ?unmute are one hybrid command: the slash side invokes the
    # same callback, so the check above guards both.
    assert isinstance(moderation.Moderation.unmute, commands.HybridCommand)
    assert moderation.Moderation.unmute.app_command is not None


async def test_unmute_works_on_a_member_ranked_above_the_bot(monkeypatch):
    # Removing the Muted role only needs the bot above that role, so a muted
    # member promoted past the bot (but still below the invoker) is unmuted.
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=70, roles=[role])
    ctx = _Ctx(_author(top_pos=80), user, roles=[role], bot_top_pos=60)

    await cog.unmute.callback(cog, ctx, user)

    assert user.removed == [role]
    assert cases == [("unmute", 2)]
