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
import datetime
import types

import discord
import pytest
from discord.ext import commands

from cogs.moderation import moderation
from cogs.system import error_text


class _Role:
    managed = False

    def is_default(self):
        return False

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
        self.timeouts = []
        self.timed = False
        self.timed_out_until = None
        self.error = None
        self.guild_permissions = discord.Permissions.none()

    def is_timed_out(self):
        return self.timed

    async def timeout(self, until, reason=None):
        if self.error:
            raise self.error
        assert len(reason) <= 512  # Discord's limit
        self.timeouts.append(until)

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

    async def fetchval(self, _query, *_args):
        return None  # no mute role configured


class _Ctx:
    def __init__(self, author, target, roles, owner_id=999, bot_top_pos=60):
        self.author = author
        members = {m.id: m for m in (author, target)}
        self.guild = types.SimpleNamespace(
            id=1,
            owner_id=owner_id,
            me=types.SimpleNamespace(
                top_role=_Role(0, bot_top_pos),
                guild_permissions=discord.Permissions.all(),
            ),
            roles=roles,
            get_member=members.get,
        )
        self.sent = []
        self.interaction = None
        self.message = types.SimpleNamespace(created_at=discord.utils.utcnow())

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

    async def _create_case(pool, guild_id, user_id, mod_id, action, reason=None, expires=None):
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


async def _timed(
    monkeypatch, *, reason=None, duration=None, admin=False, may=True, error=None,
    slash=False, before=None,
):  # fmt: skip
    """Run /mute on a server with no mute role: nothing may create one."""
    cog, cases = _cog(monkeypatch)

    async def _ensure(_guild):  # pragma: no cover - must not run
        raise AssertionError("a timed mute needs no role")

    monkeypatch.setattr(cog, "_ensure_mute_role", _ensure)
    user = _Member(2, top_pos=5)
    user.guild_permissions = discord.Permissions(administrator=admin)
    user.error = error
    user.timed, user.timed_out_until = before is not None, before
    ctx = _Ctx(_author(), user, roles=[])
    ctx.guild.me.guild_permissions = discord.Permissions(moderate_members=may)
    ctx.interaction = object() if slash else None
    # The form that completes a command runs it again minutes later.
    ctx.message.created_at -= datetime.timedelta(minutes=3)
    if duration:
        duration = moderation.MuteTime(duration)
    await cog.mute.callback(cog, ctx, user, duration, reason=reason)
    return ctx, user, cases


@pytest.mark.parametrize(
    "duration, reason, minutes, kept",
    [
        ("10m", "spam", 10, "spam"),
        ("1h", "2 days of spam", 60, "2 days of spam"),
        ("1d", "12h spam", 36 * 60, "spam"),
        ("1h", "30 spam", 90, "spam"),
        ("2m", None, 2, "No reason specified"),
        (None, "2 jours de pause", 2 * 1440, "de pause"),
        (None, "27 days", 27 * 1440, "No reason specified"),
    ],
)
async def test_a_mute_with_a_duration_is_a_discord_timeout(
    monkeypatch, duration, reason, minutes, kept
):
    ctx, user, cases = await _timed(monkeypatch, duration=duration, reason=reason)
    (until,) = user.timeouts
    left = until - discord.utils.utcnow()
    assert abs(left - datetime.timedelta(minutes=minutes)).total_seconds() < 5
    assert user.added == [] and cases == [("mute", 2)]
    ((_args, kwargs),) = ctx.sent
    fields = {field.name: field.value for field in kwargs["embed"].fields}
    assert fields["Expires"] == discord.utils.format_dt(until, "R")
    assert kept in fields["Reason"]


@pytest.mark.parametrize("typed", ["30s", "0m", "29d", "1y"])
async def test_a_duration_discord_refuses_mutes_nobody(monkeypatch, typed):
    ctx, user, cases = await _timed(monkeypatch, duration=typed)
    assert user.timeouts == [] and user.added == [] and cases == []
    ((args, _kwargs),) = ctx.sent
    assert "from 1 minute to 28 days" in args[0]


async def test_the_longest_mute_stays_within_what_discord_accepts(monkeypatch):
    ctx, user, _cases = await _timed(monkeypatch, duration="28d")
    assert user.timeouts == [ctx.message.created_at + datetime.timedelta(days=28)]


async def test_the_slash_command_leaves_the_reason_as_typed(monkeypatch):
    ctx, _user, _cases = await _timed(
        monkeypatch, duration="1d", reason="12h of spam", slash=True
    )
    fields = {field.name: field.value for field in ctx.sent[0][1]["embed"].fields}
    assert "12h of spam" in fields["Reason"]


@pytest.mark.parametrize(
    "slash, reason",
    [
        (True, "3 days of spam"),
        (False, "2 years of harassment"),
        (False, "1.5h spam"),
        (False, "for 2 days"),
    ],
)
async def test_a_mute_without_an_end_says_so_when_a_number_leads(
    monkeypatch, slash, reason
):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=5)
    ctx = _Ctx(_author(), user, roles=[role])
    ctx.interaction = object() if slash else None
    await cog.mute.callback(cog, ctx, user, reason=reason)
    assert user.added == [role] and user.timeouts == []
    fields = {field.name: field.value for field in ctx.sent[0][1]["embed"].fields}
    assert "This mute has no end" in fields and reason in fields["Reason"]


async def test_a_mute_that_replaces_another_says_which(monkeypatch):
    before = discord.utils.utcnow() + datetime.timedelta(days=7)
    ctx, _user, _cases = await _timed(monkeypatch, duration="10m", before=before)
    fields = {field.name: field.value for field in ctx.sent[0][1]["embed"].fields}
    assert fields["Replaces the mute until"] == discord.utils.format_dt(before, "f")


async def test_the_mute_role_still_needs_manage_roles(monkeypatch):
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=5)
    ctx = _Ctx(_author(), user, roles=[_Role(99)])
    ctx.guild.me.guild_permissions = discord.Permissions(moderate_members=True)
    with pytest.raises(commands.BotMissingPermissions):
        await cog.mute.callback(cog, ctx, user)
    assert user.added == [] and cases == []


async def test_an_admin_cannot_be_muted_for_a_while(monkeypatch):
    ctx, user, cases = await _timed(monkeypatch, duration="1h", admin=True)
    assert user.timeouts == [] and cases == []
    assert "admin" in ctx.sent[0][0][0]


async def test_the_missing_permission_is_named(monkeypatch):
    with pytest.raises(commands.BotMissingPermissions) as refused:
        await _timed(monkeypatch, duration="1h", may=False)
    assert "Timeout Members" in error_text.missing_permissions(refused.value, "mute")


async def test_a_refused_timeout_files_nothing(monkeypatch):
    error = discord.Forbidden(types.SimpleNamespace(status=403, reason="no"), "no")
    ctx, _user, cases = await _timed(monkeypatch, duration="1h", error=error)
    assert cases == []
    assert "missing a permission" in ctx.sent[0][0][0]


async def test_a_member_muted_without_an_end_stays_so(monkeypatch):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=5, roles=[role])
    ctx = _Ctx(_author(), user, roles=[role])
    await cog.mute.callback(cog, ctx, user, reason="10m spam")
    assert user.timeouts == [] and cases == []
    assert ctx.sent[0][1]["embed"].title == "Already Muted"
    assert "use `unmute` first" in ctx.sent[0][1]["embed"].description


@pytest.mark.parametrize("has_role", [False, True])
async def test_unmute_lifts_a_timeout_and_the_role(monkeypatch, has_role):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99 if has_role else None)
    user = _Member(2, top_pos=5, roles=[role] if has_role else [])
    user.timed = True
    ctx = _Ctx(_author(), user, roles=[role] if has_role else [])
    await cog.unmute.callback(cog, ctx, user)
    assert user.timeouts == [None]
    assert user.removed == ([role] if has_role else [])
    assert cases == [("unmute", 2)]


@pytest.mark.parametrize("refused", ["role", "timeout"])
async def test_unmute_lifts_what_it_can_and_says_what_is_left(monkeypatch, refused):
    role = _Role(99)
    cog, cases = _cog(monkeypatch, mute_role_id=99)
    user = _Member(2, top_pos=5, roles=[role])
    user.timed = True
    error = discord.Forbidden(types.SimpleNamespace(status=403, reason="no"), "no")
    if refused == "timeout":
        user.error = error
    else:

        async def _refuse(*_roles, reason=None):
            raise error

        user.remove_roles = _refuse
    ctx = _Ctx(_author(), user, roles=[role])
    await cog.unmute.callback(cog, ctx, user)
    assert cases == [("unmute", 2)]
    assert user.removed == ([role] if refused == "timeout" else [])
    assert user.timeouts == ([] if refused == "timeout" else [None])
    assert "still can't talk" in ctx.sent[-1][0][0]


@pytest.mark.parametrize("mute_role_id", [None, 99])
async def test_unmute_says_when_nobody_was_muted(monkeypatch, mute_role_id):
    cog, cases = _cog(monkeypatch, mute_role_id=mute_role_id)
    user = _Member(2, top_pos=5)
    ctx = _Ctx(_author(), user, roles=[_Role(99)])
    await cog.unmute.callback(cog, ctx, user)
    assert cases == [] and user.removed == []
    assert ctx.sent[0][0] == ("This member is not muted.",)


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


@pytest.mark.parametrize(
    "typed, minutes, reason",
    [
        ("10m spam in chat", 10, "spam in chat"),
        ("spam in chat", None, "spam in chat"),
        ("2 jours spam", None, "2 jours spam"),  # read from the reason, in the command
        ("1h30 spam", 90, "spam"),
        ("10m", 10, None),
        ("", None, None),
    ],
)
async def test_the_duration_is_optional_when_typed(typed, minutes, reason):
    """The parser itself: a reason must never be eaten as a duration."""
    command = moderation.Moderation.mute
    now = discord.utils.utcnow()
    bot = types.SimpleNamespace(reminder=None)
    view = commands.view.StringView(typed)
    ctx = types.SimpleNamespace(
        view=view, bot=bot, guild=None, author=None, interaction=None,
        message=types.SimpleNamespace(created_at=now, attachments=[]),
        current_parameter=None, current_argument=None, command=command,
        _ignored_params=[],
    )  # fmt: skip
    params = command.clean_params
    duration = await command.transform(ctx, params["duration"], iter(()))
    read = view.read_rest().strip() or None
    assert (duration and duration.seconds) == (minutes and minutes * 60)
    assert read == reason
