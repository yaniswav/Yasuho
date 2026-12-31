"""A frozen bot stops by itself, so that Docker starts it again."""

import subprocess
import sys
import time

import pytest

FROZEN = """
import asyncio, re, sys, types
from cogs.system import health
health.FROZEN_SECONDS = 1

async def main():
    ready = asyncio.Event()
    ready.set()
    cog = health.Health(types.SimpleNamespace(wait_until_ready=ready.wait))
    cog.load_line.cancel()
    cog.alive.change_interval(seconds=0.1)
    await asyncio.sleep(1.5)
    print("alive", flush=True)
    if sys.argv[1] == "frozen":
        re.match("(a+)+$", "a" * 40 + "b")  # holds every Python thread, for hours
    cog.cog_unload()
    await asyncio.sleep(1.5)
    print("left alone", flush=True)

asyncio.run(main())
"""


@pytest.mark.parametrize("state, code, said", [
    ("frozen", 1, "alive\n"), ("fine", 0, "alive\nleft alone\n"),
])
def test_only_a_frozen_bot_is_stopped(state, code, said):
    began = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", FROZEN, state], capture_output=True, text=True, timeout=60
    )
    assert (done.returncode, done.stdout) == (code, said), done.stderr
    assert ("Timeout" in done.stderr) == (state == "frozen")
    assert time.monotonic() - began < 50
