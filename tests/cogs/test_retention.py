import types

import pytest

from cogs.system import retention as retention_cog


@pytest.fixture(autouse=True)
def _stub_user_prunes(monkeypatch):
    """Neutralise the four age prunes for the tick tests.

    They are single statements against a real pool, while every test here drives
    a fake one; the test that actually pins them re-patches with recorders.
    """

    async def _none(_pool):
        return 0

    monkeypatch.setattr(
        retention_cog.retention, "prune_finished_actions", _none
    )
    monkeypatch.setattr(
        retention_cog.retention, "prune_expired_export_slots", _none
    )
    monkeypatch.setattr(
        retention_cog.retention, "prune_stale_presence_aggregates", _none
    )
    monkeypatch.setattr(
        retention_cog.retention, "prune_stale_dashboard_audit", _none
    )
    monkeypatch.setattr(
        retention_cog.retention, "prune_stale_premium_upsells", _none
    )
    monkeypatch.setattr(
        retention_cog.retention, "prune_ended_premium_records", _none
    )
    monkeypatch.setattr(retention_cog.retention, "prune_dashboard_logouts", _none)
    monkeypatch.setattr(retention_cog.retention, "prune_birthday_celebrations", _none)


def _cog(bot):
    cog = object.__new__(retention_cog.DataRetention)
    cog.bot = bot
    return cog


def _gated_cog(*, ready, guilds, paused=False, last_healthy=None):
    """A cog wired for the maintenance health-gate tests (no __init__/loop)."""
    bot = types.SimpleNamespace(
        db_pool=object(),
        is_ready=lambda: ready,
        guilds=list(guilds),
    )
    cog = _cog(bot)
    cog._paused = paused
    cog._last_healthy_guild_count = last_healthy
    # Point the backup guard at a directory with no dumps so the healthy-path
    # tick takes the "no dump found" branch and never shells out to pg_restore.
    cog._backups_dir = "/nonexistent-yasuho-backups-test-dir"
    cog._backup_verified = False
    return cog


async def _run_maintenance_tick(cog):
    """Drive one maintenance tick, recording whether run_once fired."""
    ran = []

    async def run_once():
        ran.append(True)
        return {}

    cog.run_once = run_once
    await retention_cog.DataRetention.maintenance.coro(cog)
    return ran


async def test_maintenance_skips_when_not_ready():
    cog = _gated_cog(ready=False, guilds=[object()])
    assert await _run_maintenance_tick(cog) == []
    assert cog._last_healthy_guild_count is None


async def test_maintenance_skips_when_no_guilds():
    cog = _gated_cog(ready=True, guilds=[])
    assert await _run_maintenance_tick(cog) == []
    assert cog._last_healthy_guild_count is None


async def test_maintenance_skips_on_guild_count_collapse():
    # A reconnect that transiently reports 10 of 100 guilds must not act.
    cog = _gated_cog(ready=True, guilds=[object()] * 10, last_healthy=100)
    assert await _run_maintenance_tick(cog) == []
    assert cog._last_healthy_guild_count == 100  # baseline unchanged


async def test_maintenance_runs_when_healthy_and_records_count():
    cog = _gated_cog(ready=True, guilds=[object()] * 4)
    assert await _run_maintenance_tick(cog) == [True]
    assert cog._last_healthy_guild_count == 4


async def test_maintenance_skips_when_paused():
    cog = _gated_cog(ready=True, guilds=[object()] * 4, paused=True)
    assert await _run_maintenance_tick(cog) == []


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("ready, paused", [(True, False), (True, True), (False, False)])
async def test_rows_with_a_promised_end_are_deleted_at_every_tick(monkeypatch, fails, ready, paused):
    """PRIVACY.md says two days at most: neither gate may put it off, and a failure
    here does not stop the rest of the pass."""
    pools = []

    async def prune(pool):
        pools.append(pool)
        if fails:
            raise RuntimeError("db down")

    for name in ("prune_dashboard_logouts", "prune_birthday_celebrations"):
        monkeypatch.setattr(retention_cog.retention, name, prune)
    cog = _gated_cog(ready=ready, guilds=[object()], paused=paused)
    ran = await _run_maintenance_tick(cog)
    assert pools == [cog.bot.db_pool] * 2
    assert ran == ([True] if ready and not paused else [])


async def test_active_guild_cancels_due_purge(monkeypatch):
    jobs = iter([{"guild_id": 42}, None])
    cancelled = []
    purged = []

    async def claim(_pool):
        return next(jobs)

    async def cancel(_pool, guild_id):
        cancelled.append(guild_id)

    async def purge(_pool, guild_id):
        purged.append(guild_id)

    async def prune(_pool):
        return 0, 0

    async def reconcile(_pool, _active):
        return 0

    monkeypatch.setattr(
        retention_cog.retention, "reconcile_guild_jobs", reconcile
    )
    monkeypatch.setattr(retention_cog.retention, "claim_due_guild", claim)
    monkeypatch.setattr(retention_cog.retention, "cancel_guild_purge", cancel)
    monkeypatch.setattr(retention_cog.retention, "purge_claimed_guild", purge)
    monkeypatch.setattr(
        retention_cog.retention, "prune_avatar_history_batch", prune
    )
    bot = types.SimpleNamespace(
        db_pool=object(),
        get_guild=lambda guild_id: object() if guild_id == 42 else None,
    )

    result = await _cog(bot).run_once()

    assert cancelled == [42]
    assert purged == []
    assert result["guilds"] == 0


async def test_due_departed_guild_is_purged_and_cache_invalidated(monkeypatch):
    jobs = iter([{"guild_id": 42}, None])
    invalidated = []

    async def claim(_pool):
        return next(jobs)

    async def purge(_pool, guild_id):
        return {"levels": 3, "cases": 2}

    async def prune(_pool):
        return 0, 0

    async def reconcile(_pool, _active):
        return 0

    monkeypatch.setattr(
        retention_cog.retention, "reconcile_guild_jobs", reconcile
    )
    monkeypatch.setattr(retention_cog.retention, "claim_due_guild", claim)
    monkeypatch.setattr(retention_cog.retention, "purge_claimed_guild", purge)
    monkeypatch.setattr(
        retention_cog.retention,
        "invalidate_guild_caches",
        lambda _bot, guild_id: invalidated.append(guild_id),
    )
    monkeypatch.setattr(
        retention_cog.retention, "prune_avatar_history_batch", prune
    )
    bot = types.SimpleNamespace(
        db_pool=object(),
        get_guild=lambda _guild_id: None,
    )

    result = await _cog(bot).run_once()

    assert invalidated == [42]
    assert result["guilds"] == 1


async def test_failed_guild_purge_releases_claim_for_retry(monkeypatch):
    jobs = iter([{"guild_id": 42}, None])
    released = []

    async def claim(_pool):
        return next(jobs)

    async def purge(_pool, _guild_id):
        raise RuntimeError("database unavailable")

    async def release(_pool, guild_id, error):
        released.append((guild_id, str(error)))

    async def prune(_pool):
        return 0, 0

    async def reconcile(_pool, _active):
        return 0

    monkeypatch.setattr(
        retention_cog.retention, "reconcile_guild_jobs", reconcile
    )
    monkeypatch.setattr(retention_cog.retention, "claim_due_guild", claim)
    monkeypatch.setattr(retention_cog.retention, "purge_claimed_guild", purge)
    monkeypatch.setattr(retention_cog.retention, "release_guild_claim", release)
    monkeypatch.setattr(
        retention_cog.retention, "prune_avatar_history_batch", prune
    )
    bot = types.SimpleNamespace(
        db_pool=object(),
        get_guild=lambda _guild_id: None,
    )

    result = await _cog(bot).run_once()

    assert released == [(42, "database unavailable")]
    assert result["guilds"] == 0


async def test_avatar_cleanup_stops_after_short_batch(monkeypatch):
    jobs = iter([None])
    batches = iter([(250, 1000), (3, 20)])

    async def claim(_pool):
        return next(jobs)

    async def prune(_pool):
        return next(batches)

    async def reconcile(_pool, _active):
        return 0

    monkeypatch.setattr(
        retention_cog.retention, "reconcile_guild_jobs", reconcile
    )
    monkeypatch.setattr(retention_cog.retention, "claim_due_guild", claim)
    monkeypatch.setattr(
        retention_cog.retention, "prune_avatar_history_batch", prune
    )
    bot = types.SimpleNamespace(
        db_pool=object(),
        get_guild=lambda _guild_id: None,
    )

    result = await _cog(bot).run_once()

    assert result == {
        "scheduled_guilds": 0,
        "guilds": 0,
        "avatar_rows": 253,
        "avatar_bytes": 1020,
        "finished_actions": 0,
        "export_slots": 0,
        "presence_rows": 0,
        "audit_rows": 0,
        "upsell_rows": 0,
        "premium_rows": 0,
    }


async def test_the_pass_prunes_the_rows_the_guild_purge_leaves(monkeypatch):
    """Finished queue rows and elapsed export slots outlive the guild purge above:
    it is blind to rows keyed by user alone, and never runs for a guild that
    stays. This daily pass is what bounds them - it must actually run them."""
    pruned = []

    async def claim(_pool):
        return None

    async def prune(_pool):
        return 0, 0

    async def reconcile(_pool, _active):
        return 0

    async def prune_actions(_pool):
        pruned.append("actions")
        return 4

    async def prune_slots(_pool):
        pruned.append("slots")
        return 9

    async def prune_presence(_pool):
        pruned.append("presence")
        return 6

    async def prune_audit(_pool):
        pruned.append("audit")
        return 11

    monkeypatch.setattr(
        retention_cog.retention, "reconcile_guild_jobs", reconcile
    )
    monkeypatch.setattr(retention_cog.retention, "claim_due_guild", claim)
    monkeypatch.setattr(
        retention_cog.retention, "prune_avatar_history_batch", prune
    )
    monkeypatch.setattr(
        retention_cog.retention, "prune_finished_actions", prune_actions
    )
    monkeypatch.setattr(
        retention_cog.retention, "prune_expired_export_slots", prune_slots
    )
    monkeypatch.setattr(
        retention_cog.retention,
        "prune_stale_presence_aggregates",
        prune_presence,
    )
    monkeypatch.setattr(
        retention_cog.retention,
        "prune_stale_dashboard_audit",
        prune_audit,
    )
    bot = types.SimpleNamespace(
        db_pool=object(),
        get_guild=lambda _guild_id: None,
    )

    result = await _cog(bot).run_once()

    assert pruned == ["actions", "slots", "presence", "audit"]
    assert result["finished_actions"] == 4
    assert result["export_slots"] == 9
    # The presence aggregates ride this same pass: keyed by user alone like the
    # export slots, and the feature's own 30-day rule only ever fired for a member
    # who was still being seen - so this is what bounds the ones who stopped.
    assert result["presence_rows"] == 6
    # The dashboard journal is guild-scoped,
    # so the purge covers a departure - but only a departure. A guild that never
    # leaves keeps every row for ever without this, since the bot never writes
    # that table and nothing else ages it out.
    assert result["audit_rows"] == 11


# ---------------------------------------------------------------------------
# _check_backups: freshness (warn only on total absence) + once-per-boot probe
# ---------------------------------------------------------------------------


def _backup_cog():
    """A cog wired only for the backup guard (no __init__/loop)."""
    cog = _cog(object())
    cog._backups_dir = "/irrelevant"
    cog._backup_verified = False
    return cog


class _Report:
    def __init__(self, name="yasuho-20260705-120000.dump", size=123):
        self.name = name
        self.path = "/irrelevant/" + name
        self.size = size


async def test_check_backups_warns_when_no_dump_and_skips_verify(monkeypatch):
    verified = []

    monkeypatch.setattr(
        retention_cog.backup, "latest_backup_report", lambda _d: None
    )

    async def verify(_path):
        verified.append(_path)

    monkeypatch.setattr(retention_cog.backup, "verify_backup", verify)

    cog = _backup_cog()
    await cog._check_backups()

    # Absence never triggers the integrity probe, and the boot flag stays unset
    # so a later tick (once a dump appears) still gets its one verification.
    assert verified == []
    assert cog._backup_verified is False


async def test_check_backups_verifies_once_per_boot(monkeypatch):
    calls = []
    monkeypatch.setattr(
        retention_cog.backup,
        "latest_backup_report",
        lambda _d: _Report(),
    )

    async def verify(path):
        calls.append(path)
        return types.SimpleNamespace(ok=True, error=None)

    monkeypatch.setattr(retention_cog.backup, "verify_backup", verify)

    cog = _backup_cog()
    await cog._check_backups()
    await cog._check_backups()  # second tick, same unchanged dump
    await cog._check_backups()

    assert len(calls) == 1  # verified exactly once for the life of the process
    assert cog._backup_verified is True


async def test_check_backups_logs_error_on_corrupt_dump(monkeypatch, caplog):
    monkeypatch.setattr(
        retention_cog.backup,
        "latest_backup_report",
        lambda _d: _Report(),
    )

    async def verify(_path):
        return types.SimpleNamespace(ok=False, error="bad magic")

    monkeypatch.setattr(retention_cog.backup, "verify_backup", verify)

    cog = _backup_cog()
    with caplog.at_level("ERROR"):
        await cog._check_backups()

    assert any("BACKUP-CORRUPT" in r.message for r in caplog.records)
    # Still consumes the one-shot: we do not re-probe a known-bad file each tick.
    assert cog._backup_verified is True


async def test_purges_list_pages_a_long_queue_instead_of_one_message(
    monkeypatch,
):
    """One row is ~92 characters, so a single message broke Discord's 2000
    limit from about 21 queued jobs and the owner could not see the queue."""
    import datetime

    jobs = [
        {
            "guild_id": 1000 + i,
            "purge_after": datetime.datetime(2027, 1, 1),
            "claimed_at": None,
            "attempts": 0,
        }
        for i in range(50)
    ]

    async def _list(_pool):
        return jobs

    monkeypatch.setattr(retention_cog.retention, "list_guild_jobs", _list)
    cog = _cog(types.SimpleNamespace(db_pool=None, get_guild=lambda _gid: None))
    cog._paused = False
    sent = []

    async def _send(*args, **kwargs):
        sent.append((args, kwargs))

    ctx = types.SimpleNamespace(author=types.SimpleNamespace(id=1), send=_send)

    await retention_cog.DataRetention.purges_list.callback(cog, ctx)

    assert len(sent) == 1
    args, kwargs = sent[0]
    assert not args, "no plain-text content that could pass 2000 characters"
    pages = kwargs["view"].embeds
    assert len(pages) > 1
    text = "".join(page.description for page in pages)
    assert all(str(1000 + i) in text for i in range(50))
    assert all(len(page.description) <= 4096 for page in pages)
    assert "50 scheduled purge job(s)" in pages[0].title
