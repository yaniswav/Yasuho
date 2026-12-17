"""The /reason edit modal must open for any stored reason.

Commands accept reasons up to modchecks.MAX_REASON_LENGTH, and older cases may
hold longer ones: a TextInput default longer than its max_length makes Discord
reject the whole modal, so the stored reason could never be edited.
"""

from cogs.moderation import moderation
from tools import modchecks


async def test_reason_modal_accepts_and_clips_long_stored_reasons():
    row = {"case_number": 7, "reason": "x" * (modchecks.MAX_REASON_LENGTH + 50)}
    modal = moderation.ReasonEditModal(cog=None, guild=None, row=row)

    assert modal.reason_input.max_length == modchecks.MAX_REASON_LENGTH
    assert len(modal.reason_input.default) <= modal.reason_input.max_length


async def test_reason_modal_keeps_a_reason_at_the_cap_whole():
    row = {"case_number": 7, "reason": "y" * modchecks.MAX_REASON_LENGTH}
    modal = moderation.ReasonEditModal(cog=None, guild=None, row=row)

    assert modal.reason_input.default == row["reason"]
