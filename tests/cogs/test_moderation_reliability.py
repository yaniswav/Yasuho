import datetime
import types

from cogs.moderation import moderation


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
