"""``?invite`` asks for every permission the features use, and no more.

Typography rule: ASCII '-' and '...' only.
"""

import types

from cogs.config.tickets import preflight
from cogs.moderation import mute_perms
from cogs.utility import extras

# The website's invite redirect (invite.yasuho.xyz) has to carry this same
# number: when it changes here, change it there too.
EXPECTED_VALUE = 564447042600182


def _asked():
    return {name for name, value in extras.INVITE_PERMISSIONS if value}


def test_the_bitfield_is_pinned():
    assert extras.INVITE_PERMISSIONS.value == EXPECTED_VALUE


def test_administrator_is_never_asked_for():
    assert extras.INVITE_PERMISSIONS.administrator is False


def test_everything_the_mute_denies_is_asked_for():
    # A bot can only deny, in a channel overwrite, a permission it holds.
    denied = {name for name, value in mute_perms.category_overwrite() if value is False}
    denied |= {name for name, value in mute_perms.voice_overwrite() if value is False}

    assert denied <= _asked()


def test_everything_ticket_setup_requires_is_asked_for():
    missing = preflight.missing_permissions(extras.INVITE_PERMISSIONS)

    assert missing == []


async def test_the_invite_link_carries_the_list():
    sent = []

    async def _send(**kwargs):
        sent.append(kwargs["embed"])

    cog = extras.Extras(types.SimpleNamespace(user=types.SimpleNamespace(id=123)))

    await cog.invite.callback(cog, types.SimpleNamespace(send=_send))

    assert f"permissions={EXPECTED_VALUE}" in sent[0].description
