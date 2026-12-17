"""Claiming a room acknowledges the click before the ownership transfer.

The transfer can take several requests (an uncached previous owner is fetched
from the API, then revoked), so answering only afterwards could outlive the
3-second interaction token and show "This interaction failed".
"""

import types

from cogs.config import rooms_panels


class _Response:
    def __init__(self, log):
        self.log = log
        self._done = False

    def is_done(self):
        return self._done

    async def defer(self, **_kwargs):
        self.log.append("defer")
        self._done = True


class _Followup:
    def __init__(self, log):
        self.log = log

    async def send(self, *_args, **_kwargs):
        self.log.append("reply")


async def test_claim_defers_before_transferring():
    log = []
    claimer = types.SimpleNamespace(id=7)
    channel = types.SimpleNamespace(members=[claimer])

    class _Cog:
        def _owner_of(self, _channel_id):
            return None

        async def _transfer_room(self, _channel, _member):
            log.append("transfer")

    view = object.__new__(rooms_panels.RoomControlView)
    view.cog = _Cog()
    view.channel_id = 1
    view._channel = lambda: channel

    async def _rerender():
        log.append("rerender")

    view._rerender = _rerender
    interaction = types.SimpleNamespace(
        user=claimer, response=_Response(log), followup=_Followup(log)
    )

    await view._do_claim(interaction)

    assert log == ["defer", "transfer", "reply", "rerender"]
