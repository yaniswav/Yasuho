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

    async def send(self, content, **_kwargs):
        self.log.append("reply")
        self.content = content


async def _claim(log, granted):
    """Claim an ownerless room; returns what the claimer was told."""
    claimer = types.SimpleNamespace(id=7)
    channel = types.SimpleNamespace(members=[claimer])

    class _Cog:
        def _owner_of(self, _channel_id):
            return None

        async def _transfer_room(self, _channel, _member):
            log.append("transfer")
            return granted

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
    return interaction.followup.content


async def test_claim_defers_before_transferring():
    log = []
    told = await _claim(log, granted=True)

    assert log == ["defer", "transfer", "reply", "rerender"]
    assert told == "You're now the owner of this room."


async def test_a_claim_whose_grant_failed_is_not_reported_as_a_success():
    log = []
    told = await _claim(log, granted=False)

    assert log == ["defer", "transfer", "reply"]
    assert "now the owner" not in told
    assert "Manage Roles" in told
