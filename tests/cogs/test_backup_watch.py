"""The owner DMs about a backup job that stopped (cogs/system/backup_watch.py)."""

import asyncio
import os
import time
import types

import pytest

from cogs.system import backup_watch

HOUR = 3600


class _Owner:
    def __init__(self):
        self.sent = []
        self.broken = False

    async def send(self, text):
        if self.broken:
            raise RuntimeError("cannot DM")
        self.sent.append(text)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(backup_watch.tasks.Loop, "start", lambda self: None)
    monkeypatch.setattr(backup_watch, "WATCH_DIR", str(tmp_path))
    owner = _Owner()
    bot = types.SimpleNamespace(owner_id=1, get_user=lambda user_id: owner)
    cog = backup_watch.BackupWatch(bot)

    def leave(job, name, hours_ago):
        (tmp_path / job).mkdir(exist_ok=True)
        path = tmp_path / job / name
        path.write_text("")
        when = time.time() - hours_ago * HOUR
        os.utime(path, (when, when))

    async def check():
        await backup_watch.BackupWatch.check_backups.coro(cog)

    return types.SimpleNamespace(
        owner=owner, leave=leave, check=check, root=tmp_path
    )


async def test_a_recent_backup_says_nothing(env):
    # The older files do not matter, and one missed night is not a stop, even for
    # a file that was copied hours after it was made.
    env.leave("nightly", "old", 24 * 30)
    env.leave("nightly", "new", 53)

    await env.check()

    assert env.owner.sent == []


async def test_one_dm_when_it_stops_and_one_when_it_is_back(env, caplog):
    env.leave("nightly", "a", 55)
    env.leave("other", "a", 1)

    await env.check()
    await env.check()

    assert len(env.owner.sent) == 1
    assert "stopped" in env.owner.sent[0] and "`nightly`" in env.owner.sent[0]

    env.leave("nightly", "b", 0)
    await env.check()
    await env.check()

    assert len(env.owner.sent) == 2
    assert "back" in env.owner.sent[1] and "`nightly`" in env.owner.sent[1]
    states = [r.getMessage() for r in caplog.records if "job=" in r.getMessage()]
    assert states == [
        "BACKUP-WATCH job=nightly state=stopped",
        "BACKUP-WATCH job=nightly state=back",
    ]


async def test_an_empty_folder_is_a_stopped_backup(env):
    (env.root / "nightly").mkdir()

    await env.check()

    assert len(env.owner.sent) == 1
    assert "no readable file" in env.owner.sent[0]


async def test_an_unreadable_folder_is_a_stopped_backup(env, monkeypatch):
    env.leave("nightly", "a", 1)
    env.leave("other", "a", 1)
    scandir = os.scandir

    def refuse(path):
        if str(path).endswith("nightly"):
            raise PermissionError("no")
        return scandir(path)

    monkeypatch.setattr(backup_watch.os, "scandir", refuse)

    await env.check()

    assert len(env.owner.sent) == 1
    assert "`nightly`" in env.owner.sent[0]


async def test_a_dm_that_fails_is_sent_again_at_the_next_check(env):
    env.leave("nightly", "a", 55)
    env.owner.broken = True
    await env.check()
    env.owner.broken = False

    await env.check()
    await env.check()

    assert len(env.owner.sent) == 1


async def test_a_stop_the_owner_never_heard_of_has_no_recovery_dm(env):
    env.leave("nightly", "a", 55)
    env.owner.broken = True
    await env.check()
    env.owner.broken = False
    env.leave("nightly", "b", 0)

    await env.check()

    assert env.owner.sent == []


async def test_without_the_folder_nothing_is_watched(env, monkeypatch):
    missing = str(env.root / "missing")
    monkeypatch.setattr(backup_watch, "WATCH_DIR", missing)

    await env.check()

    assert backup_watch.newest_files(missing) == {}
    assert env.owner.sent == []


async def test_a_file_removed_during_the_check_does_not_count(env, monkeypatch):
    env.leave("nightly", "a", 1)

    class _Gone:
        def is_file(self):
            return True

        def stat(self):
            raise FileNotFoundError("pruned")

    scandir = os.scandir

    class _Listing:
        def __init__(self, path):
            with scandir(path) as entries:
                self.entries = list(entries)
            if str(path).endswith("nightly"):
                self.entries.insert(0, _Gone())

        def __enter__(self):
            return iter(self.entries)

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(backup_watch.os, "scandir", _Listing)

    await env.check()

    assert env.owner.sent == []


async def test_the_loop_waits_for_ready_and_stops_with_the_cog(monkeypatch, caplog):
    # Even when the folder cannot be read at all, the loop must be running.
    def refuse(path):
        raise PermissionError("no")

    monkeypatch.setattr(backup_watch.os, "scandir", refuse)
    ready = asyncio.Event()
    cog = backup_watch.BackupWatch(types.SimpleNamespace(wait_until_ready=ready.wait))
    loop = cog.check_backups
    await asyncio.sleep(0.01)
    assert loop.is_running() and not caplog.records
    assert loop.hours == 1

    ready.set()
    await asyncio.sleep(0.05)
    assert loop.is_running()
    assert [r.getMessage() for r in caplog.records] == ["backup-watch check failed"]

    cog.cog_unload()
    await asyncio.sleep(0.01)
    assert not loop.is_running()
