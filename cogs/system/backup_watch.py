"""DM the bot owner when a backup job stops leaving files, and when it is back.

Each folder in ``backup-watch/`` is one job to watch, mounted read-only by the
host: its newest file says when the job last succeeded. Only names and dates are
read. No ``backup-watch/`` folder, nothing watched.

Every change also logs ``BACKUP-WATCH job=... state=stopped|back``, delivered or
not. The state lives in memory: a restart repeats the DM of a job still stopped.
"""

import asyncio
import logging
import os
import time

from discord.ext import commands, tasks

from tools import owner_dm

log = logging.getLogger(__name__)

WATCH_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backup-watch")
)

# Two missed nights. A copied file keeps its own date and arrives hours later, so
# after a single missed night it can already look 50 hours old.
MAX_AGE = 54 * 3600  # seconds


def _newest(folder):
    newest = None
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                if entry.is_file():
                    newest = max(newest or 0, entry.stat().st_mtime)
            except FileNotFoundError:
                continue  # the job replaced or pruned it meanwhile
    return newest


def newest_files(watch_dir):
    """``{job: time of its newest file}``, None when it has none or is unreadable."""
    try:
        with os.scandir(watch_dir) as entries:
            jobs = sorted(entry.name for entry in entries if entry.is_dir())
    except FileNotFoundError:
        return {}
    newest = {}
    for job in jobs:
        try:
            newest[job] = _newest(os.path.join(watch_dir, job))
        except OSError:
            log.exception("Failed to read backup-watch/%s", job)
            newest[job] = None
    return newest


def stopped_text(job, newest):
    last = (
        "It has no readable file."
        if newest is None
        else f"Its newest file is from <t:{int(newest)}:f> (<t:{int(newest)}:R>)."
    )
    return f"**A backup has stopped:** `{job}`. {last}\nCheck the job on its server."


def back_text(job, newest):
    return f"**The backup is back:** `{job}`, newest file from <t:{int(newest)}:f>."


class BackupWatch(commands.Cog):
    """Tells the bot owner when a backup stops."""

    def __init__(self, bot):
        self.bot = bot
        self._stopped = set()
        # What the owner was last told: a DM that failed is due again next hour.
        self._told = set()
        self._watched = None
        self.check_backups.start()

    def cog_unload(self):
        self.check_backups.cancel()

    async def _check(self, job, newest):
        stopped = newest is None or time.time() - newest > MAX_AGE
        state = "stopped" if stopped else "back"
        if stopped != (job in self._stopped):
            self._stopped ^= {job}
            log.warning("BACKUP-WATCH job=%s state=%s", job, state)
        if stopped == (job in self._told):
            return
        text = stopped_text(job, newest) if stopped else back_text(job, newest)
        if await owner_dm.deliver_owner_dm(
            self.bot, text, kind=f"backup-{state}", prefix="BACKUP-WATCH-DM", log=log
        ):
            self._told ^= {job}

    @tasks.loop(hours=1)
    async def check_backups(self):
        try:
            jobs = newest_files(WATCH_DIR)
            if self._watched != list(jobs):
                self._watched = list(jobs)
                log.info("Backup jobs watched: %s", ", ".join(jobs) or "none")
            for job, newest in jobs.items():
                await self._check(job, newest)
        except asyncio.CancelledError:
            raise
        except Exception:
            # One bad check must never end the loop; the next one tries again.
            log.exception("backup-watch check failed")

    @check_backups.before_loop
    async def _before_check_backups(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(BackupWatch(bot))
