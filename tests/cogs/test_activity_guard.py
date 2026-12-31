"""Who the player page counts, and what one connection may send."""

import asyncio
import base64
import json
import logging
import struct
import types

import nacl.signing
import pytest
from aiohttp import WSMsgType

from tests.cogs.test_activity import CODE, _closed, world  # noqa: F401

from cogs.system import activity, activity_guard

KEY = nacl.signing.SigningKey(bytes(range(32)))
PUBLIC = KEY.verify_key.encode().hex()
NOW = 2_000_000_000


def _signed(member=3, key=KEY, stamp=NOW, **changes):
    told = {
        "application_id": "123", "user_id": str(member),
        "created_at": NOW, "expires_at": NOW + 43_200, **changes,
    }
    payload = json.dumps(told).encode()
    return {
        "X-Discord-Proxy-Payload": base64.b64encode(payload).decode(),
        "X-Signature-Ed25519": base64.b64encode(key.sign(payload).signature).decode(),
        "X-Signature-Timestamp": str(stamp),
    }


@pytest.fixture
def named(world):  # noqa: F811
    world.bot.application = types.SimpleNamespace(
        verify_key=PUBLIC, team=None, owner=types.SimpleNamespace(id=99)
    )
    world.cog._signatures = activity_guard.Signatures(clock=lambda: NOW)

    async def sign_in(member, code=CODE):
        return await world.client.post(
            "/api/session", json={"code": code}, headers=_signed(member)
        )

    world.sign_in_as = sign_in
    return world


# -- the signature ------------------------------------------------------------------
def test_a_signed_request_names_its_member_until_it_ends():
    now = [NOW]
    signatures = activity_guard.Signatures(clock=lambda: now[0])
    read = lambda headers: signatures.member(headers, "123", PUBLIC)  # noqa: E731
    assert read(_signed(42)) == read(_signed(42)) == 42
    now[0] += 43_200
    assert read(_signed(42)) is None


@pytest.mark.parametrize("headers", [
    {},
    _signed(key=nacl.signing.SigningKey(bytes(32))),  # not signed by Discord
    _signed(stamp=NOW + 1),
    _signed(application_id="999"),  # another application
    _signed(user_id="nobody"),
    {**_signed(3), "X-Discord-Proxy-Payload": _signed(4)["X-Discord-Proxy-Payload"]},
    {**_signed(), "X-Signature-Ed25519": "é"},
    {**_signed(), "X-Discord-Proxy-Payload": base64.b64encode(b"[" * 9000).decode()},
])
def test_anything_else_names_nobody(headers):
    signatures = activity_guard.Signatures(clock=lambda: NOW)
    assert signatures.member(headers, "123", PUBLIC) is None
    assert signatures.member(_signed(), "123", None) is None


# -- who is counted -----------------------------------------------------------------
async def test_one_member_does_not_use_up_the_others_sign_ins(named):
    named.cog._failures._limit = 1
    assert [(await named.sign_in_as(7, "made-up-code-000")).status for _ in range(3)] == [
        403, 403, 429,
    ]
    assert (await named.sign_in_as(3)).status == 200
    named.cog._members._limit = 1
    assert [(await named.sign_in_as(8)).status for _ in range(2)] == [200, 429]
    assert (await named.sign_in_as(9)).status == 200


async def test_requests_without_a_name_cannot_close_the_door_to_the_others(named):
    named.cog._logins._limit = 2
    assert [(await named.sign_in()).status for _ in range(3)] == [200, 200, 503]
    assert (await named.sign_in_as(3)).status == 200


async def test_silent_connections_of_one_member_leave_room(named, monkeypatch):
    monkeypatch.setattr(activity, "MEMBER_WAITING", 1)
    silent = await named.client.ws_connect("/api/ws", headers=_signed(7))
    assert (await named.client.get("/api/ws", headers=_signed(7))).status == 503
    other = await named.client.ws_connect("/api/ws", headers=_signed(8))
    for socket in (silent, other):
        await socket.close()


async def test_another_site_cannot_send_its_visitors_codes(world):  # noqa: F811
    answer = await world.client.post(
        "/api/session", data=json.dumps({"code": CODE}), headers={"Content-Type": "text/plain"}
    )
    assert answer.status == 415 and world.discord.asked == []


async def test_silent_lines_without_a_name_leave_the_others_their_places(named, monkeypatch):
    monkeypatch.setattr(activity, "MAX_WAITING", 1)
    silent = await named.client.ws_connect("/api/ws")
    assert (await named.client.get("/api/ws")).status == 503
    other = await named.client.ws_connect("/api/ws", headers=_signed(8))
    for socket in (silent, other):
        await socket.close()


async def test_the_heavy_files_are_counted_and_not_the_page(world):  # noqa: F811
    world.cog._files._limit = 1
    assert [(await world.client.get("/sdk.js")).status for _ in range(2)] == [200, 429]
    assert [(await world.client.get("/")).status for _ in range(2)] == [200, 200]


# -- what one connection may do -----------------------------------------------------
async def test_a_flood_nobody_would_see_is_cut(world):  # noqa: F811
    socket = await world.page()
    assert (await socket.receive_json(timeout=2))["t"] == "state"
    line = socket._response.connection.transport
    frame = lambda first: struct.pack("!BB4s", first, 0x80, bytes(4))  # noqa: E731
    line.write(frame(0x01))  # the start of a text that never ends
    async with asyncio.timeout(3):
        while not line.is_closing():
            line.write(frame(0x00) * 200)
            await asyncio.sleep(0)
    assert (await socket.receive()).type is not WSMsgType.TEXT
    assert world.cog._counts["connections cut for a flood"] == 1


def test_a_page_in_use_is_never_cut():
    now = [0.0]
    got, line = [], types.SimpleNamespace(is_closing=lambda: False, abort=None)
    meter = activity_guard.Meter(
        types.SimpleNamespace(data_received=got.append), line, None, clock=lambda: now[0]
    )
    for _message in range(600):  # five messages a second for two minutes
        now[0] += 0.2
        meter.data_received(bytes(200))
    assert len(got) == 600


async def test_a_page_that_reads_nothing_loses_its_place(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(activity, "SEND_SECONDS", 0.05)
    cut = []
    stuck = types.SimpleNamespace(send_json=lambda _message: asyncio.Event().wait())
    line = types.SimpleNamespace(abort=lambda: cut.append(True))
    with pytest.raises(ConnectionResetError):
        await world.cog._say(stuck, line, {})
    assert cut == [True]


async def test_a_page_without_a_room_gives_its_place(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(activity, "MAX_PAGES", 1)
    world.discord.member = {"id": "4", "locale": "fr"}  # in no room
    idle = await world.page()
    assert (await idle.receive_json(timeout=2))["t"] == "nowhere"
    world.discord.member = {"id": "3", "locale": "fr"}
    page = await world.page()
    assert (await page.receive_json(timeout=2))["t"] == "state"
    assert await _closed(idle) == activity.CLOSE_FULL
    # This one plays: only another page of the same member can take its place.
    monkeypatch.setattr(activity, "PAGES_PER_MEMBER", 1)
    again = await world.page()
    assert await _closed(page) == activity.CLOSE_ELSEWHERE
    world.discord.member = {"id": "4", "locale": "fr"}
    assert await _closed(await world.page()) == activity.CLOSE_FULL
    await again.close()


async def test_the_hourly_line_says_numbers_only(named, caplog):
    caplog.set_level(logging.INFO)
    await named.cog._tell_counts()
    assert caplog.text == ""
    for owner in (99, 3):  # the owner's own tries are not counted
        named.bot.application.owner.id = owner
        ticket = (await (await named.sign_in_as(3)).json())["ticket"]
        await (await named.page(ticket)).receive_json(timeout=2)
    await named.sign_in("made-up-code-000")
    await named.cog._tell_counts()
    assert caplog.messages[-1] == (
        "Player page, last hour: connections from another origin 2, "
        "pages opened 1, sign-ins accepted 2, sign-ins named by the proxy 2, "
        "sign-ins not named 1, sign-ins refused 1"
    )
    assert not named.cog._counts
