import asyncio
import contextlib
import datetime
import types

import discord
import pytest

from cogs.moderation import moderation
from tools import members


class _Guild:
    def __init__(self):
        self.id = 10
        self.bans = []
        self.unbans = []

    async def ban(self, member, *, reason=None):
        self.bans.append((member.id, reason))

    async def unban(self, member, *, reason=None):
        self.unbans.append((member.id, reason))


class _Reminder:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    async def create_timer(self, when, event, **extra):
        self.calls.append((when, event, extra))
        if self.error:
            raise self.error
        return {"id": 1}


class _Bot:
    def __init__(self, pool, reminder):
        self.db_pool = pool
        self.reminder = reminder

    def get_cog(self, name):
        if name == "Reminder":
            return self.reminder
        return None


class _Context:
    def __init__(self, guild):
        self.guild = guild
        self.author = types.SimpleNamespace(id=99, mention="<@99>")
        self.message = types.SimpleNamespace(created_at=discord.utils.utcnow())
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _member():
    return types.SimpleNamespace(
        id=20,
        mention="<@20>",
        display_avatar=types.SimpleNamespace(url="https://example.test/avatar"),
    )


def _duration():
    return types.SimpleNamespace(
        dt=datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=1)
    )


async def _hierarchy_ok(*_args, **_kwargs):
    """Stand in for the hierarchy guard, which tempban now AWAITS.

    ``discord.User`` targets are resolved against the guild before their rank is
    compared (a sparse member cache cannot tell "absent" from "not seen yet"), so
    the guard is a coroutine. These tests are about tempban's scheduler
    reliability, not hierarchy - that lives in test_moderation_hierarchy.py and
    test_moderation_uncached_target.py.
    """
    return None


async def test_tempban_preflights_scheduler_before_ban(fake_pool, monkeypatch):
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    guild = _Guild()
    ctx = _Context(guild)
    cog = moderation.Moderation(_Bot(fake_pool, None))

    await moderation.Moderation.tempban.callback(
        cog, ctx, _member(), _duration(), reason="reason"
    )

    assert guild.bans == []
    assert "Scheduling is unavailable" in ctx.sent[0][0][0]


async def test_tempban_rolls_back_when_timer_insert_fails(fake_pool, monkeypatch):
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    guild = _Guild()
    reminder = _Reminder(RuntimeError("database unavailable"))
    ctx = _Context(guild)
    cog = moderation.Moderation(_Bot(fake_pool, reminder))

    await moderation.Moderation.tempban.callback(
        cog, ctx, _member(), _duration(), reason="reason"
    )

    assert guild.bans == [(20, "reason")]
    assert guild.unbans and guild.unbans[0][0] == 20
    assert "rolled it back" in ctx.sent[-1][0][0]


async def test_tempban_persists_timer_before_reporting_success(
    fake_pool, monkeypatch
):
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    fake_pool.fetchrow_return = {"case_number": 4}
    guild = _Guild()
    reminder = _Reminder()
    ctx = _Context(guild)
    cog = moderation.Moderation(_Bot(fake_pool, reminder))
    duration = _duration()

    await moderation.Moderation.tempban.callback(
        cog, ctx, _member(), duration, reason="reason"
    )

    assert guild.bans == [(20, "reason")]
    assert guild.unbans == []
    assert reminder.calls == [
        (
            duration.dt,
            "tempban",
            {"guild_id": 10, "user_id": 20},
        )
    ]
    assert "Banned" in ctx.sent[-1][0][0]


# ---------------------------------------------------------------------------
# Stale tempban expiries: ban, unban and a new tempban cancel the old timer
# ---------------------------------------------------------------------------
def _timer_deletes(pool):
    return [
        args
        for method, query, args in pool.calls
        if method == "execute" and "DELETE FROM timers" in query
    ]


def _failing_timer_pool(fake_pool):
    """Make only the timers DELETE raise, so case creation still works."""
    original = fake_pool.execute

    async def execute(query, *args):
        if "timers" in query:
            fake_pool.calls.append(("execute", query, args))
            raise RuntimeError("database unavailable")
        return await original(query, *args)

    fake_pool.execute = execute
    return fake_pool


def _ban_cog(fake_pool):
    cog = moderation.Moderation(_Bot(fake_pool, None))

    async def _confirm(_ctx, _embed, **_kw):
        return True

    async def _noop(*_a, **_kw):
        return None

    cog._confirm = _confirm
    cog._post_modlog = _noop
    return cog


def _ban_ctx(guild):
    ctx = _Context(guild)
    ctx.author = types.SimpleNamespace(
        id=99,
        mention="<@99>",
        display_avatar=types.SimpleNamespace(url="https://example.test/a.png"),
    )

    class _Msg:
        async def edit(self, **_kw):
            return None

    ctx.confirm_message = _Msg()
    return ctx


async def test_tempban_cancels_old_timer_before_scheduling_new_one(
    fake_pool, monkeypatch
):
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    fake_pool.fetchrow_return = {"case_number": 4}
    deletes_seen_by_insert = []

    class _OrderedReminder(_Reminder):
        async def create_timer(self, when, event, **extra):
            deletes_seen_by_insert.extend(_timer_deletes(fake_pool))
            return await super().create_timer(when, event, **extra)

    reminder = _OrderedReminder()
    cog = moderation.Moderation(_Bot(fake_pool, reminder))

    await moderation.Moderation.tempban.callback(
        cog, _Context(_Guild()), _member(), _duration(), reason="reason"
    )

    # Ids are compared as text against extra->>'...', like temprole does.
    assert deletes_seen_by_insert == [("10", "20")]
    assert len(reminder.calls) == 1


async def test_tempban_still_schedules_when_timer_cancel_fails(
    fake_pool, monkeypatch
):
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    pool = _failing_timer_pool(fake_pool)
    pool.fetchrow_return = {"case_number": 4}
    guild = _Guild()
    reminder = _Reminder()
    ctx = _Context(guild)

    await moderation.Moderation.tempban.callback(
        moderation.Moderation(_Bot(pool, reminder)),
        ctx, _member(), _duration(), reason="reason",
    )

    assert guild.bans == [(20, "reason")]
    assert guild.unbans == []
    assert len(reminder.calls) == 1
    assert "Banned" in ctx.sent[-1][0][0]


async def test_ban_cancels_pending_tempban_timer(fake_pool, monkeypatch):
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    fake_pool.fetchrow_return = {"case_number": 5}
    guild = _Guild()

    await moderation.Moderation._ban.callback(
        _ban_cog(fake_pool), _ban_ctx(guild), _member(), reason="raider"
    )

    assert guild.bans and guild.bans[0][0] == 20
    assert _timer_deletes(fake_pool) == [("10", "20")]


async def test_ban_goes_through_when_timer_cancel_fails(fake_pool, monkeypatch):
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    pool = _failing_timer_pool(fake_pool)
    pool.fetchrow_return = {"case_number": 5}
    guild = _Guild()

    await moderation.Moderation._ban.callback(
        _ban_cog(pool), _ban_ctx(guild), _member(), reason="raider"
    )

    assert guild.bans and guild.bans[0][0] == 20
    assert any(
        method == "fetchrow" and "INSERT" in query.upper()
        for method, query, _args in pool.calls
    ), "the case is still recorded"


async def test_unban_cancels_pending_tempban_timer(fake_pool):
    fake_pool.fetchrow_return = {"case_number": 6}
    guild = _Guild()
    ctx = _ban_ctx(guild)

    await moderation.Moderation._unban.callback(
        _ban_cog(fake_pool), ctx, _member(), reason="appeal"
    )

    assert guild.unbans and guild.unbans[0][0] == 20
    assert _timer_deletes(fake_pool) == [("10", "20")]


class _TypingContext(_Context):
    def typing(self):
        return contextlib.nullcontext()


class _MembersGuild(_Guild):
    def __init__(self, members, *, chunk_error=None):
        super().__init__()
        self.members = members
        self.member_count = len(members)
        self.chunked = False
        self.chunk_error = chunk_error
        self.chunk_calls = 0

    async def chunk(self):
        self.chunk_calls += 1
        if self.chunk_error:
            raise self.chunk_error
        self.chunked = True


def _dated_member(member_id, joined_days_ago):
    now = datetime.datetime.now(datetime.timezone.utc)
    joined = (
        None
        if joined_days_ago is None
        else now - datetime.timedelta(days=joined_days_ago)
    )
    return types.SimpleNamespace(
        id=member_id,
        mention=f"<@{member_id}>",
        joined_at=joined,
        created_at=now - datetime.timedelta(days=400),
        display_avatar=types.SimpleNamespace(url="https://cdn.example/a.png"),
    )


async def test_newusers_chunks_guild_and_tolerates_missing_join_date(
    fake_pool, monkeypatch
):
    shown = []

    class View:
        MAX_MEMBERS = 8

        def __init__(self, members):
            shown.append(members)

    monkeypatch.setattr(moderation, "NewUsersView", View)
    guild = _MembersGuild(
        [_dated_member(1, 30), _dated_member(2, None), _dated_member(3, 1)]
    )
    ctx = _TypingContext(guild)
    cog = moderation.Moderation(_Bot(fake_pool, None))

    await moderation.Moderation.newusers.callback(cog, ctx, count=5)

    assert guild.chunk_calls == 1
    # The member without a join date has nothing to rank (and the view would
    # fail to render it): left out, the rest still listed.
    assert [m.id for m in shown[0]] == [3, 1]
    assert len(ctx.sent) == 1 and "view" in ctx.sent[0][1]


@pytest.mark.parametrize("asked, listed", [(2, 2), (0, 1), (25, 8)])
async def test_newusers_lists_what_was_asked_up_to_what_fits(
    fake_pool, monkeypatch, asked, listed
):
    guild = _MembersGuild([_dated_member(i, i) for i in range(1, 12)])
    ctx = _TypingContext(guild)
    cog = moderation.Moderation(_Bot(fake_pool, None))
    await moderation.Moderation.newusers.callback(cog, ctx, count=asked)
    view = ctx.sent[-1][1]["view"]
    sections = [c for c in view.walk_children() if isinstance(c, discord.ui.Section)]
    assert len(sections) == listed


async def test_newusers_view_renders_the_listed_members(fake_pool):
    guild = _MembersGuild([_dated_member(1, 30), _dated_member(2, None)])
    ctx = _TypingContext(guild)
    cog = moderation.Moderation(_Bot(fake_pool, None))

    await moderation.Moderation.newusers.callback(cog, ctx, count=5)

    assert "view" in ctx.sent[-1][1]


async def test_newusers_replies_when_the_member_chunk_hangs(fake_pool, monkeypatch):
    monkeypatch.setattr(members, "LOAD_SECONDS", 0.01)

    class _Hanging(_MembersGuild):
        async def chunk(self):
            self.chunk_calls += 1
            await asyncio.Event().wait()

    ctx = _TypingContext(_Hanging([]))
    cog = moderation.Moderation(_Bot(fake_pool, None))

    await moderation.Moderation.newusers.callback(cog, ctx, count=5)

    assert "couldn't load the newest members" in ctx.sent[-1][0][0]


async def test_newusers_replies_when_member_fetch_fails(fake_pool):
    guild = _MembersGuild([], chunk_error=RuntimeError("gateway down"))
    ctx = _TypingContext(guild)
    cog = moderation.Moderation(_Bot(fake_pool, None))

    await moderation.Moderation.newusers.callback(cog, ctx, count=5)

    assert "couldn't load the newest members" in ctx.sent[-1][0][0]


# (when the message was sent, the end counted from it): the completion form may be
# answered two minutes after the message.
@pytest.mark.parametrize("sent,ahead", [(0, -86400), (0, 0), (0, 30), (-120, 60)])
async def test_tempban_refuses_an_end_that_is_not_ahead(
    fake_pool, monkeypatch, sent, ahead
):
    """A past date used to throw the member out and lift the ban at once."""
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    ctx = _Context(_Guild())
    ctx.message.created_at += datetime.timedelta(seconds=sent)
    reminder = _Reminder()
    end = types.SimpleNamespace(
        dt=ctx.message.created_at + datetime.timedelta(seconds=ahead)
    )

    await moderation.Moderation.tempban.callback(
        moderation.Moderation(_Bot(fake_pool, reminder)), ctx, _member(), end
    )

    assert ctx.guild.bans == [] and reminder.calls == []
    assert "at least one minute" in ctx.sent[0][0][0]


async def test_tempban_is_logged_once(fake_pool, monkeypatch):
    """The ban listener is silenced: the case card already reports it."""
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    ctx = _Context(_Guild())
    silenced = []
    monkeypatch.setattr(
        moderation.modactions,
        "funnel_suppress",
        lambda _bot, *what: silenced.append((what, list(ctx.guild.bans))),
    )

    with contextlib.suppress(AttributeError):  # the card needs more than these stand-ins
        await moderation.Moderation.tempban.callback(
            moderation.Moderation(_Bot(fake_pool, _Reminder())),
            ctx,
            _member(),
            _duration(),
        )

    assert silenced == [((10, 20, "ban"), [])]  # before the ban, not after
    assert len(ctx.guild.bans) == 1


async def test_a_refused_tempban_lets_the_ban_by_hand_be_logged(
    fake_pool, monkeypatch
):
    monkeypatch.setattr(
        moderation.modchecks, "hierarchy_error_resolved", _hierarchy_ok
    )
    ctx = _Context(_Guild())
    silenced = set()

    class _ModLog:
        def suppress(self, *what):
            silenced.add(what)

        def unsuppress(self, *what):
            silenced.discard(what)

    async def _refuse(*_args, **_kwargs):
        assert silenced
        raise discord.Forbidden(types.SimpleNamespace(status=403, reason=""), "no")

    ctx.guild.ban = _refuse
    bot = _Bot(fake_pool, None)
    bot.get_cog = {"Reminder": _Reminder(), "ModLog": _ModLog()}.get
    await moderation.Moderation.tempban.callback(
        moderation.Moderation(bot), ctx, _member(), _duration()
    )
    assert silenced == set()
    assert "permission to ban" in ctx.sent[0][0][0]
