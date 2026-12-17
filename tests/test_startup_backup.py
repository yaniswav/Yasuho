"""The startup-backup wiring in ``core.Yasuho._schedule_startup_backup``.

The skip rule itself is ``backup.startup_backup_due`` (tested pure in
tests/tools/test_backup.py); this checks the call site in the fire-and-forget
task: a recent dump skips run_backup with one INFO line, no dump runs it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import core

from tools import backup


async def _run_startup_backup(monkeypatch, tmp_path):
    calls = []

    async def fake_run_backup(dsn, backups_dir, **kwargs):
        calls.append(backups_dir)
        return backup.BackupResult(ok=True, path="/x", size=1)

    monkeypatch.setattr(core, "BACKUPS_DIR", str(tmp_path))
    monkeypatch.setattr(core.backup, "run_backup", fake_run_backup)
    core.Yasuho._schedule_startup_backup(None)  # self is unused
    for task in list(core._background_tasks):
        await task
    return calls


async def test_startup_backup_skips_when_newest_dump_is_recent(
    monkeypatch, tmp_path, caplog
):
    name = backup.backup_filename(datetime.now(timezone.utc))
    (tmp_path / name).write_bytes(b"x")
    with caplog.at_level(logging.INFO, logger=core.log.name):
        calls = await _run_startup_backup(monkeypatch, tmp_path)
    assert calls == []
    skipped = [r for r in caplog.records if "Startup backup skipped" in r.message]
    assert len(skipped) == 1
    assert name in skipped[0].message


async def test_startup_backup_runs_when_no_dump_exists(monkeypatch, tmp_path):
    assert await _run_startup_backup(monkeypatch, tmp_path) == [str(tmp_path)]
