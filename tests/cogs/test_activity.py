"""The player page: who signs in, what each page is sent, when it is cut off.

Real HTTP and WebSocket through aiohttp's test client, over the real cog and the real
``room_view``. Discord and the players are stand-ins.
"""

import asyncio
import contextlib
import json
import logging
import re
import types
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest
import sonolink
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from tests.cogs.test_music_radio247 import _track

from cogs.music import room_view
from cogs.music.player import Player
from cogs.system import activity, activity_actions
from tools import i18n

CODE = "a-good-code-from-discord"
SECRET = "the-client-secret"


class _Player(Player):
    """A real sonolink queue, without the node a real player wants."""

    def __init__(self, channel):
        self.channel = channel
        self._queue = sonolink.Queue()
        self._volume, self._paused = 60, False
        self._last_position, self._last_update = 30_000, 0
        self._autoplay_handler = None

    @property
    def autoplay(self):
        return sonolink.AutoPlayMode.DISABLED


class _Guild:
    def __init__(self, guild_id):
        self.id = guild_id
        self.members = {}
        self.voice_client = None

    def get_member(self, user_id):
        return self.members.get(user_id)


class _Channel:
    def __init__(self, channel_id, guild):
        self.id, self.guild = channel_id, guild
        self.activities = True

    def permissions_for(self, _member):
        return discord.Permissions(use_embedded_activities=self.activities)


class _Answer:
    def __init__(self, status, data):
        self.status, self._data = status, data

    async def json(self):
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _Discord:
    """Discord's two sign-in addresses."""

    def __init__(self):
        self.token = 200
        self.member = {"id": "3", "locale": "fr"}
        self.asked = []

    def post(self, url, data):
        self.asked.append((url, data))
        good = data["code"] == CODE and data["client_secret"] == SECRET
        status = self.token if good or self.token != 200 else 400
        return _Answer(status, {"access_token": "a-token"})

    def get(self, url, headers):
        self.asked.append((url, headers))
        return _Answer(200, self.member)


class _World:
    def __init__(self, monkeypatch):
        monkeypatch.setattr(activity, "TICK_SECONDS", 0.02)
        self.guild = _Guild(9)
        self.channel = _Channel(5, self.guild)
        self.player = self.guild.voice_client = _Player(self.channel)
        self.player._queue.current_track = _track("now", title="Now")
        self.guild.members[3] = self.sit(3, self.channel)
        self.discord = _Discord()
        self.webstats = types.SimpleNamespace(gateway_connected=True)
        self.dj = True
        self.likes = AsyncMock(return_value=False)
        self.music = types.SimpleNamespace(
            _can_control=self._can_control, is_favourite=self.likes
        )
        self.bot = types.SimpleNamespace(
            blacklist=set(),
            voice_clients=[self.player],
            get_guild={9: self.guild}.get,
            guilds=[self.guild],
            get_cog={"Webstats": self.webstats, "Music": self.music}.get,
            http_session=self.discord,
            db_pool=None,
            application=None,
        )
        self.cog = activity.Activity(self.bot)
        self.cog.client_id, self.cog._secret = "123", SECRET
        self.client = None

        async def no_choice(_bot, *, user_id, interaction):
            return i18n.normalize(interaction.locale) or i18n.DEFAULT_LOCALE

        monkeypatch.setattr(i18n, "resolve_locale", no_choice)

    async def _can_control(self, _player, _member):
        return self.dj

    @staticmethod
    def sit(user_id, channel):
        return types.SimpleNamespace(
            id=user_id, voice=types.SimpleNamespace(channel=channel)
        )

    async def sign_in(self, code=CODE):
        return await self.client.post("/api/session", json={"code": code})

    async def page(self, ticket=None):
        if ticket is None:
            ticket = (await (await self.sign_in()).json())["ticket"]
        socket = await self.client.ws_connect("/api/ws")
        await socket.send_json({"ticket": ticket})
        return socket


@pytest.fixture
async def world(monkeypatch):
    world = _World(monkeypatch)
    server = TestServer(world.cog.app())
    await server.start_server(logger=activity._server_logger)  # as cog_load does
    async with TestClient(server) as world.client:
        yield world


async def _closed(socket):
    """The code a connection is closed with, whatever it was sent before."""
    async with asyncio.timeout(3):
        while (await socket.receive()).type is WSMsgType.TEXT:
            pass
    return socket.close_code


async def _quiet(socket, seconds=0.2):
    # Not receive's own timeout: it starts again at each ping of the server.
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            return await socket.receive_json()


# -- the server ---------------------------------------------------------------
async def test_nothing_listens_without_its_settings(monkeypatch):
    monkeypatch.setattr(activity.web, "AppRunner", None)  # would fail if it were used
    cog = activity.Activity(types.SimpleNamespace())
    assert cog.client_id is None
    await cog.cog_load()
    await cog.cog_unload()


async def test_a_port_already_taken_does_not_stop_the_bot(world, monkeypatch, caplog):
    async def taken(_site):
        raise OSError("address in use")

    monkeypatch.setattr(activity.web.TCPSite, "start", taken)
    await world.cog.cog_load()
    assert "could not start" in caplog.text and world.cog._runner is None
    caplog.clear()
    monkeypatch.setattr(activity, "FILES", activity.FILES / "missing")
    await world.cog.cog_load()
    assert "could not start" in caplog.text and world.cog._runner is None


async def test_the_page_and_its_files(world):
    for path in activity.PAGES:
        answer = await world.client.get(path)
        assert answer.status == 200 and await answer.read()
        assert "script-src 'self'" in answer.headers["Content-Security-Policy"]
        again = await world.client.get(
            path, headers={"If-None-Match": answer.headers["ETag"]}
        )
        assert again.status == 304
    assert (await world.client.get("/../core.py")).status == 404
    assert (await world.client.get("/api/config/")).status == 404


async def test_every_file_the_page_loads_exists_at_its_own_address(world):
    for page, names in (("/", ("app.js", "style.css")), ("/app.js", ("sdk.js",))):
        text = await (await world.client.get(page)).text()
        for name in names:
            (address,) = re.findall(re.escape(name) + r"[^'\"]*", text)
            assert re.fullmatch(re.escape(name) + r"\?v=[0-9a-f]{32}", address)
            answer = await world.client.get(f"/{address}")
            assert answer.status == 200 and address.endswith(answer.headers["ETag"].strip('"'))


@pytest.mark.parametrize("changed", ["app.js", "style.css", "sdk.js"])
def test_a_changed_file_gets_a_new_address(tmp_path, monkeypatch, changed):
    for name, _kind in activity.PAGES.values():
        (tmp_path / name).write_bytes((activity.FILES / name).read_bytes())
    monkeypatch.setattr(activity, "FILES", tmp_path)
    before = activity.page_files()["index.html"]
    assert activity.page_files()["index.html"] == before
    with (tmp_path / changed).open("a") as file:
        file.write("/* */")
    # The SDK's address is in the script, so the script's own address changes too.
    assert activity.page_files()["index.html"] != before


async def test_the_texts_come_in_the_page_language(world):
    for asked, lang in (("fr", "fr"), ("zh-TW", "zh-TW"), ("xx", "en"), ("", "en")):
        data = await (await world.client.get("/api/config", params={"lang": asked})).json()
        assert data["words"]["lang"] == lang
        assert SECRET not in json.dumps(data)
    page = (activity.FILES / "app.js").read_text() + (
        activity.FILES / "index.html"
    ).read_text()
    # Every text is used, and none is asked for that does not exist.
    for name in activity.words("en"):
        assert f"words.{name}" in page or f'="{name}"' in page, name


# -- sign-in --------------------------------------------------------------------
async def test_a_sign_in_gives_a_ticket_and_keeps_nothing_of_discord(world, caplog):
    caplog.set_level(logging.DEBUG)
    data = await (await world.sign_in()).json()
    assert data["words"]["lang"] == "fr"
    [(user_id, _locale, _end)] = world.cog._tickets.values()
    assert user_id == 3
    assert "a-token" not in json.dumps(data) + repr(vars(world.cog)) + caplog.text
    for secret in (CODE, SECRET, data["ticket"]):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    "body",
    [b"", b"[]", b'"x"', b"{}", b'{"code": 5}', b'{"code": "a b"}', b'{"code": "short"}',
     b'{"code": "' + b"a" * 201 + b'"}', b"[" * 4000, b"\xff\xfe"],
)
async def test_a_malformed_sign_in_never_reaches_discord(world, body):
    answer = await world.client.post(
        "/api/session", data=body, headers={"Content-Type": "application/json"}
    )
    assert answer.status == 400 and world.discord.asked == []


async def test_a_made_up_code_is_refused_without_a_line(world, caplog):
    assert (await world.sign_in("made-up-code-000")).status == 403
    assert world.cog._tickets == {} and not caplog.records


async def test_discord_saying_stop_pauses_every_sign_in(world):
    world.discord.token = 429
    assert (await world.sign_in()).status == 403
    world.discord.token = 200
    asked = len(world.discord.asked)
    assert (await world.sign_in()).status == 503
    assert len(world.discord.asked) == asked


async def test_sign_ins_have_a_ceiling_for_everybody(world, monkeypatch):
    world.cog._logins._limit = 2
    assert [(await world.sign_in()).status for _ in range(3)] == [200, 200, 503]


async def test_only_refused_sign_ins_count_closely(world, monkeypatch):
    world.cog._failures._limit = 1
    for _ in range(3):
        assert (await world.sign_in()).status == 200
    assert [(await world.sign_in("made-up-code-000")).status for _ in range(3)] == [
        403, 403, 429,
    ]
    assert (await world.sign_in()).status == 429
    monkeypatch.setattr(activity, "LOGIN_PAUSE_SECONDS", 0)
    world.cog._refused.clear()
    assert (await world.sign_in()).status == 200


async def test_discord_being_down_is_nobody_s_fault(world):
    world.cog._failures._limit = 1
    world.discord.token = 500
    assert [(await world.sign_in()).status for _ in range(3)] == [403] * 3
    world.discord.token = 200
    assert (await world.sign_in()).status == 200


async def test_junk_sent_all_at_once_is_stopped_as_well(world):
    world.cog._failures._limit = 2
    answers = await asyncio.gather(*(world.sign_in("made-up-code-000") for _ in range(30)))
    assert {answer.status for answer in answers} == {403, 429}
    assert len(world.discord.asked) <= 2 + activity.LOGINS_AT_ONCE


async def test_a_sign_in_already_waiting_stops_too(world):
    """The pause is read once a slot is free: Discord may have said stop meanwhile."""
    for _ in range(activity.LOGINS_AT_ONCE):
        await world.cog._login_slots[False].acquire()
    waiting = asyncio.create_task(world.sign_in())
    await asyncio.sleep(0.05)
    world.cog._login_after = float("inf")
    world.cog._login_slots[False].release()
    assert (await waiting).status == 503 and world.discord.asked == []


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "application/json; charset=nothing"},
        {"Content-Type": "application/json", "Content-Encoding": "gzip"},
    ],
)
async def test_a_strange_request_leaves_no_traceback(world, headers, caplog):
    async with aiohttp.ClientSession(auto_decompress=False) as stranger:
        with contextlib.suppress(aiohttp.ServerDisconnectedError):
            url = world.client.make_url("/api/session")
            async with stranger.post(url, data=b'{"code": "x"}', headers=headers) as answer:
                assert answer.status == 400
    answer = await world.client.get("/api/ws", headers={"Sec-WebSocket-Protocol": "a line"})
    assert answer.status == 400
    assert not [line for line in caplog.records if line.levelno > logging.INFO]


async def test_one_source_cannot_ask_forever(world):
    world.cog._sources._limit = 1
    assert (await world.sign_in()).status == 200
    assert (await world.sign_in()).status == 429
    assert (await world.client.get("/api/ws")).status == 429
    # Many people share the address of Discord's proxy: the page itself always opens.
    for path in ("/", "/api/config"):
        assert (await world.client.get(path)).status == 200


async def test_odd_addresses_do_not_use_up_the_files_of_real_pages(world):
    """Everybody behind Discord's proxy has its address."""
    world.cog._odd_files._limit = 1
    (script,) = re.findall(r"app\.js\?v=\w+", await (await world.client.get("/")).text())
    same = "/" + script.replace("?v=", "?%76=")
    odd = ("/app.js?x=1", same, "/" + script.replace("app", "%61pp"))
    asked = [(await world.client.get(URL(each, encoded=True))).status for each in odd]
    assert asked == [200, 429, 429]
    assert (await world.client.get(f"/{script}")).status == 200
    assert (await world.client.get("/app.js")).status == 200


async def test_one_member_cannot_use_up_the_sign_ins_of_everybody(world, monkeypatch):
    asking = [3]
    monkeypatch.setattr(world.cog._signatures, "member", lambda *_a: asking[0])
    statuses = [
        (await world.sign_in()).status for _ in range(activity.MEMBER_LOGINS_PER_MINUTE + 2)
    ]
    assert statuses == [200] * activity.MEMBER_LOGINS_PER_MINUTE + [429] * 2
    asking[0] = 4
    assert (await world.sign_in()).status == 200


async def test_one_ticket_cannot_open_pages_forever(world, caplog):
    caplog.set_level(logging.INFO)
    world.cog._member_pages._limit = 2
    ticket = (await (await world.sign_in()).json())["ticket"]
    for _again in range(2):
        socket = await world.page(ticket)
        await socket.close(code=4500)
    assert await _closed(await world.page(ticket)) == activity.CLOSE_LATER
    # Counted, without a line for each.
    async with asyncio.timeout(2):
        while world.cog._open:
            await asyncio.sleep(0.01)
    assert world.cog._counts["closed with another code"] == 2
    assert not [line for line in caplog.records if line.name == activity.log.name]


async def test_a_blacklisted_member_does_not_sign_in(world):
    world.bot.blacklist.add(3)
    assert (await world.sign_in()).status == 403


# -- the live connection ----------------------------------------------------------
async def test_the_page_gets_the_room_then_only_what_changes(world):
    world.player._queue.put([_track(f"s{n}") for n in range(activity.room_view.MAX_SONGS + 4)])
    socket = await world.page()
    first = await socket.receive_json(timeout=2)
    assert first["t"] == "state" and first["now"]["title"] == "Now"
    assert (first["position"], first["volume"], first["paused"]) == (30.0, 60, False)
    assert len(first["queue"]) == room_view.MAX_SONGS and first["more"] == 4
    world.player._paused = True
    assert (await socket.receive_json(timeout=2))["paused"] is True
    assert await _quiet(socket) is None
    world.player._last_position = 90_000  # somebody moved in the song
    assert (await socket.receive_json(timeout=2))["position"] == 90.0
    world.player._queue.current_track = None
    idle = await socket.receive_json(timeout=2)
    assert idle["t"] == "idle" and idle["can"]["add"] is True


async def test_leaving_the_room_cuts_the_view(world):
    socket = await world.page()
    assert (await socket.receive_json(timeout=2))["t"] == "state"
    world.guild.members[3].voice.channel = _Channel(6, world.guild)
    assert await socket.receive_json(timeout=2) == {"t": "nowhere"}
    world.guild.members[3].voice.channel = world.channel
    assert (await socket.receive_json(timeout=2))["t"] == "state"


async def test_somebody_in_a_voice_channel_without_the_bot_is_told_to_play(world):
    world.guild.voice_client = None
    socket = await world.page()
    assert await socket.receive_json(timeout=2) == {"t": "idle"}
    world.guild.voice_client = world.player
    world.guild.members[3].voice.channel = _Channel(6, world.guild)  # it plays elsewhere
    assert await socket.receive_json(timeout=2) == {"t": "nowhere"}
    world.guild.members[3].voice = None
    world.guild.voice_client = None
    assert await _quiet(socket) is None


async def test_a_server_can_turn_the_page_off(world, monkeypatch):
    open_there = {9: True}

    async def enabled(_pool, guild_id):
        return open_there[guild_id]

    monkeypatch.setattr(activity_actions.guild_config, "player_page_enabled", enabled)
    socket = await world.page()
    assert (await socket.receive_json(timeout=2))["t"] == "state"
    open_there[9] = False
    assert await socket.receive_json(timeout=2) == {"t": "closed"}
    open_there[9] = True
    assert (await socket.receive_json(timeout=2))["t"] == "state"


async def test_a_server_without_music_says_it_is_off_too(world, monkeypatch):
    world.guild.voice_client = None
    world.bot.voice_clients.clear()
    stored = {}

    async def read(_pool, _guild_id, key):
        return stored.get(key)

    monkeypatch.setattr(activity_actions.guild_config.settings, "get_guild", read)
    world.bot.db_pool = object()
    socket = await world.page()
    assert await socket.receive_json(timeout=2) == {"t": "idle"}  # on unless told otherwise
    stored["music_player_page"] = False
    assert await socket.receive_json(timeout=2) == {"t": "closed"}


async def test_the_page_opens_for_its_own_application_only(world):
    world.bot.application_id = 123
    assert world.cog.opens is False  # nothing listens
    world.cog._runner = object()
    assert world.cog.opens is True
    world.bot.application_id = 124
    assert world.cog.opens is False
    world.cog._runner = None


async def test_nothing_is_shown_while_discord_is_unreachable(world):
    """Whoever left or was banned meanwhile would still be in the caches."""
    socket = await world.page()
    assert (await socket.receive_json(timeout=2))["t"] == "state"
    world.webstats.gateway_connected = False
    assert await socket.receive_json(timeout=2) == {"t": "offline"}
    world.player._paused = True
    assert await _quiet(socket) is None


@pytest.mark.parametrize(
    "text",
    [
        "", "no json", "[]", "3", "null", "[" * 1000, "{}",
        '{"do":"leave","n":1}', '{"do":["pause"],"n":1}', '{"do":"pause"}',
        '{"do":"pause","n":true}', '{"do":"pause","n":1.0}', '{"do":"pause","n":"1"}',
        '{"do":"pause","n":1,"to":1}', '{"do":"seek","n":1}', '{"do":"seek","n":1,"to":-1}',
        '{"do":"seek","n":1,"to":604801}', '{"do":"volume","n":1,"to":151}',
        '{"do":"volume","n":1,"to":true}', '{"do":"volume","n":1,"to":50.0}',
        '{"do":"play","n":1,"to":4294967296}', '{"do":"play","n":1,"to":"1"}',
        '{"do":"add","n":1}', '{"do":"add","n":1,"to":"x"}', '{"do":"add","n":1,"to":-1}',
        '{"do":"add","n":1,"to":10}', '{"do":"add","n":1,"to":true}',
        '{"do":"search","n":1}', '{"do":"search","n":1,"to":5}',
        '{"do":"search","n":1,"to":["x"]}', '{"do":"search","n":1,"to":null}',
        '{"do":"search","n":1,"to":"  "}', '{"do":"search","to":"x"}',
        '{"do":"search","n":1,"to":"\\ud83d"}', '{"do":"search","n":1,"to":"%s"}' % ("x" * 301),
    ],
)
def test_only_the_words_of_our_page_are_read(text):
    assert activity_actions.read(text) is None


def test_a_search_keeps_its_words_but_not_half_an_emoji():
    text = '{"do":"search","n":0,"to":" caf\u00e9 \\ud83d"}'
    assert activity_actions.read(text) == ("search", 0, "caf\u00e9")


async def test_a_page_that_says_anything_else_is_cut_off(world):
    socket = await world.page()
    await socket.send_json({"do": "leave", "n": 1})
    assert await _closed(socket) == 1008
    socket = await world.page()
    await socket.send_bytes(b'{"do":"pause","n":1}')
    assert await _closed(socket) == 1008


async def _said(socket):
    """The answer to an action, and what the page was sent before it."""
    states = []
    async with asyncio.timeout(3):
        while (message := await socket.receive_json())["t"] != "said":
            states.append(message)
    return message["text"], states


async def test_an_action_is_answered_after_the_fresh_state(world, monkeypatch):
    asked = []

    async def act(_bot, *order):
        asked.append(order)
        world.player._volume = 80
        return i18n._("Pause")

    monkeypatch.setattr(activity_actions, "act", act)
    world.discord.member = {"id": "3", "locale": "fr"}
    socket = await world.page()
    first = await socket.receive_json(timeout=2)
    await socket.send_json({"do": "volume", "n": first["n"], "to": 80})
    text, states = await _said(socket)
    assert asked == [(3, "volume", first["n"], 80)]
    assert states[-1]["volume"] == 80
    with i18n.locale("fr"):
        assert text == i18n._("Pause")


@pytest.fixture
def searches(world, monkeypatch):
    """What a search answers, and the songs that were added."""
    world.discord.member = {"id": "3", "locale": "en-US"}
    monkeypatch.setattr(activity, "ACTIONS", 50)
    world.cog._actions = activity.SlidingWindowQuota(50, 5.0)
    answers, added = {}, []

    async def search(_bot, _user_id, query):
        answer = answers[query]
        return await answer() if callable(answer) else answer

    async def act(_bot, _user_id, do, song, to):
        added.append((do, song, to))
        return "added"

    monkeypatch.setattr(activity_actions, "search", search)
    monkeypatch.setattr(activity_actions, "act", act)
    return types.SimpleNamespace(answers=answers, added=added)


async def _ask(socket, do, to):
    await socket.send_json({"do": do, "n": 0, "to": to})
    return await _said(socket)


async def test_the_song_added_is_the_one_the_page_was_shown(world, searches):
    songs = [_track(name, title=name) for name in "xyz"]
    searches.answers["words"] = songs
    socket = await world.page()
    await socket.receive_json(timeout=2)
    text, before = await _ask(socket, "search", "words")
    assert text == "3 tracks" and [m["t"] for m in before] == ["found", "state"]
    assert [song["title"] for song in before[0]["songs"]] == ["x", "y", "z"]
    assert "encoded" not in json.dumps(before)
    assert (await _ask(socket, "add", 2))[0] == "added"
    assert searches.added == [("add", None, songs[2])]


async def test_each_page_has_its_own_results(world, searches):
    searches.answers.update(one=[_track("x")], two=[_track("y")])
    pages = [await world.page(), await world.page()]
    for socket, query in zip(pages, ("one", "two"), strict=True):
        await _ask(socket, "search", query)
    await _ask(pages[0], "add", 0)
    assert searches.added[0][2] is searches.answers["one"][0]


async def test_a_song_that_was_never_shown_closes_the_page(world, searches):
    searches.answers.update(words=[_track("x")], nothing=[])
    socket = await world.page()
    await socket.send_json({"do": "add", "n": 0, "to": 0})
    assert await _closed(socket) == 1008
    socket = await world.page()
    await _ask(socket, "search", "words")
    await socket.send_json({"do": "add", "n": 0, "to": 1})
    assert await _closed(socket) == 1008
    socket = await world.page()  # a new connection starts without results
    await _ask(socket, "search", "nothing")
    await socket.send_json({"do": "add", "n": 0, "to": 0})
    assert await _closed(socket) == 1008
    assert searches.added == []


async def test_a_failed_search_keeps_the_songs_of_the_one_before(
    world, searches, monkeypatch, caplog
):
    async def fails():
        raise sonolink.SonoLinkException("my private words")

    async def slow():
        await asyncio.sleep(0.2)
        return [_track("late")]

    kept = _track("x")
    searches.answers.update(words=[kept], fails=fails, slow=slow, refused="Slow down")
    socket = await world.page()
    await _ask(socket, "search", "words")
    assert (await _ask(socket, "search", "refused"))[0] == "Slow down"
    assert (await _ask(socket, "search", "fails"))[0] == "That didn't work"
    monkeypatch.setattr(activity, "ACTION_SECONDS", 0.05)
    text, before = await _ask(socket, "search", "slow")
    assert text == "That didn't work" and "found" not in [m["t"] for m in before]
    await asyncio.sleep(0.2)
    await _ask(socket, "add", 0)
    assert searches.added == [("add", None, kept)]
    assert "private words" not in caplog.text


async def test_one_member_cannot_flood_the_room(world, monkeypatch):
    world.discord.member = {"id": "3", "locale": "en-US"}
    monkeypatch.setattr(activity, "TOO_FAST_SECONDS", 0.01)
    done = []

    async def act(_bot, user_id, *_order):
        done.append(user_id)
        return ""

    monkeypatch.setattr(activity_actions, "act", act)
    pages = [await world.page(), await world.page()]  # both of member 3
    texts = []
    for turn in range(activity.ACTIONS + 1):
        await pages[turn % 2].send_json({"do": "pause", "n": 1})
        texts.append((await _said(pages[turn % 2]))[0])
    assert texts[:-1] == [""] * activity.ACTIONS and "too fast" in texts[-1]
    assert len(done) == activity.ACTIONS
    assert world.cog._actions.hit(4)  # nobody else pays for it


async def test_a_page_does_not_wait_forever_and_its_action_goes_on(world, monkeypatch, caplog):
    world.discord.member = {"id": "3", "locale": "en-US"}
    monkeypatch.setattr(activity, "ACTION_SECONDS", 0.05)
    answer, done = asyncio.Event(), asyncio.Event()

    async def act(*_order):
        await answer.wait()
        done.set()
        return ""

    monkeypatch.setattr(activity_actions, "act", act)
    socket = await world.page()
    await socket.send_json({"do": "pause", "n": 1})
    assert (await _said(socket))[0] == "That didn't work"
    await socket.send_json({"do": "pause", "n": 1})
    await socket.close()  # leaves in the middle of the second one
    answer.set()
    async with asyncio.timeout(2):
        await done.wait()
        while world.cog._acting:
            await asyncio.sleep(0.01)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_a_failure_says_nothing_of_the_server(world, monkeypatch, caplog):
    world.discord.member = {"id": "3", "locale": "en-US"}
    async def act(*_order):
        raise sonolink.SonoLinkException("http://lavalink:2333 guild 9")

    monkeypatch.setattr(activity_actions, "act", act)
    socket = await world.page()
    await socket.send_json({"do": "pause", "n": 1})
    assert (await _said(socket))[0] == "That didn't work"
    assert "SonoLinkException" in caplog.text and "2333" not in caplog.text


async def test_the_page_stays_as_it_is_while_autoplay_looks_for_a_song(world):
    lock = asyncio.Lock()
    world.player._autoplay_handler = types.SimpleNamespace(_lock=lock)
    socket = await world.page()
    assert (await socket.receive_json(timeout=2))["t"] == "state"
    async with lock:
        world.player._last_position = 0
        world.player._volume = 10
        assert await _quiet(socket) is None
        world.guild.members[3].voice = None
        assert await socket.receive_json(timeout=2) == {"t": "nowhere"}
        world.guild.members[3].voice = types.SimpleNamespace(channel=world.channel)
    assert (await socket.receive_json(timeout=2))["volume"] == 10


async def test_what_a_member_may_do_comes_with_the_state(world):
    world.discord.member = {"id": "3", "locale": "en-US"}
    socket = await world.page()
    state = await socket.receive_json(timeout=2)
    assert state["why"] == ""
    assert state["can"] == {
        "control": True, "next": False, "previous": False, "add": True, "shuffle": False
    }
    world.dj = False
    state = await socket.receive_json(timeout=2)
    assert state["can"]["control"] is False and "DJ" in state["why"]
    world.player.blocked = {3}
    state = await socket.receive_json(timeout=2)
    assert "blocked you" in state["why"] and state["can"]["next"] is False


async def test_without_the_music_the_page_says_offline(world):
    world.bot.get_cog = {"Webstats": world.webstats}.get
    socket = await world.page()
    assert await socket.receive_json(timeout=2) == {"t": "offline"}


async def test_pings_are_not_answered(world):
    """aiohttp would answer thousands in a row and hold the whole bot meanwhile."""
    before = await world.client.ws_connect("/api/ws")
    await before.ping()
    assert await _closed(before) == activity.CLOSE_TICKET
    after = await world.page()
    await after.receive_json(timeout=2)
    await after.ping()
    assert await _closed(after) == 1008


async def test_a_page_answering_the_heartbeat_stays(world, monkeypatch):
    monkeypatch.setattr(activity, "HEARTBEAT_SECONDS", 0.2)
    socket = await world.page()
    await socket.receive_json(timeout=2)
    for paused in (True, False, True):
        assert await _quiet(socket, 0.4) is None  # the client answers meanwhile
        world.player._paused = paused
        assert (await socket.receive_json(timeout=2))["paused"] is paused


@pytest.mark.parametrize(
    "hello", ["{}", "[]", "5", "x", '{"ticket": "unknown"}', '{"ticket": []}', "[" * 1000]
)
async def test_a_connection_without_a_ticket_is_closed(world, hello):
    socket = await world.client.ws_connect("/api/ws")
    await socket.send_str(hello)
    assert await _closed(socket) == activity.CLOSE_TICKET
    assert not world.cog._waiting


async def test_a_silent_connection_is_closed(world, monkeypatch):
    monkeypatch.setattr(activity, "HELLO_SECONDS", 0.05)
    socket = await world.client.ws_connect("/api/ws")
    assert await _closed(socket) == activity.CLOSE_TICKET


async def test_the_ticket_ends_an_open_page_too(world, monkeypatch):
    monkeypatch.setattr(activity, "TICKET_SECONDS", 0.2)
    assert await _closed(await world.page()) == activity.CLOSE_TICKET
    assert world.cog._tickets == {}  # forgotten, with nobody else signing in


async def test_a_third_page_replaces_the_oldest(world):
    first, second, third = [await world.page() for _ in range(3)]
    assert await _closed(first) == activity.CLOSE_ELSEWHERE
    for socket in (second, third):
        assert (await socket.receive_json(timeout=2))["t"] == "state"
    assert [len(mine) for mine in world.cog._open.values()] == [2]


async def test_the_limits_on_connections(world, monkeypatch):
    monkeypatch.setattr(activity, "MAX_PAGES", 0)
    assert await _closed(await world.page()) == activity.CLOSE_FULL
    # One address holds a part of the places: the others can still come in.
    monkeypatch.setattr(activity, "ADDRESS_WAITING", 2)
    silent = [await world.client.ws_connect("/api/ws") for _ in range(2)]
    assert (await world.client.get("/api/ws")).status == 503
    for socket in silent:
        await socket.close()
    async with asyncio.timeout(2):
        while world.cog._waiting:
            await asyncio.sleep(0.01)


async def test_the_bot_stopping_says_goodbye(world, caplog):
    caplog.set_level(logging.INFO)
    socket = await world.page()
    await socket.receive_json(timeout=2)
    await world.cog._close_all(None)
    assert await _closed(socket) == 1001
    async with asyncio.timeout(2):
        while world.cog._open:
            await asyncio.sleep(0.01)
    closings = [what for what in world.cog._counts if what.startswith("closed with")]
    assert closings in (["closed with 1000"], ["closed with 1001"])


# -- who sees what ------------------------------------------------------------------
def test_only_a_member_in_the_room_of_a_live_player_has_one(monkeypatch):
    world = _World(monkeypatch)
    find = lambda user_id=3: room_view.seat(world.bot, user_id)[0]  # noqa: E731
    assert find() is world.player
    assert find(4) is None  # not in this server, or not in the cache
    world.bot.blacklist.add(3)
    assert find() is None
    world.bot.blacklist.clear()
    world.channel.activities = False
    assert find() is None
    world.channel.activities = True
    world.guild.voice_client = object()  # another session took over
    assert find() is None
    world.guild.voice_client = world.player
    world.guild.members[3].voice = None
    assert find() is None
    world.bot.get_guild = lambda _guild_id: None
    assert find() is None


@pytest.mark.parametrize(
    "url, shown",
    [
        ("https://i.ytimg.com/vi/ZRtdQ81jPUQ/hq720.jpg?sqp=abc", "/ytimg/vi/ZRtdQ81jPUQ/hq720.jpg"),
        ("https://i.scdn.co/image/ab67616d", "/scdn/image/ab67616d"),
        ("https://i1.sndcdn.com/artworks-x-t500x500.jpg", "/sndcdn/artworks-x-t500x500.jpg"),
        ("https://i.ytimg.com/../api/config", None),
        ("https://i.ytimg.com//evil.example/x.jpg", None),
        ('https://i.ytimg.com/vi/x")/y.jpg', None),
        ("https://i.ytimg.com.evil.example/x.jpg", None),
        ("https://i.ytimg.com@evil.example/x.jpg", None),
        ("http://i.ytimg.com/vi/x/y.jpg", None),
        ("https://example.com/x.jpg", None),
        (None, None),
    ],
)
def test_a_cover_is_only_ever_a_declared_address(monkeypatch, url, shown):
    monkeypatch.setattr(
        room_view.views, "_cover_url",
        lambda _p, track: track.url if str(track.url).startswith("https://") else None,
    )
    assert room_view._cover(None, types.SimpleNamespace(url=url)) == shown


def test_each_song_has_its_own_number(monkeypatch):
    world, other = _World(monkeypatch), _World(monkeypatch)
    song, copy = _track("now", title="Now"), _track("now", title="Now")
    numbers = []
    for player, track in [(world.player, song), (world.player, copy), (other.player, copy)]:
        player._queue.current_track = track
        assert player.playback == player.playback
        numbers.append(player.playback)
    assert len(set(numbers)) == 3
    assert room_view.song_id(song) == room_view.song_id(copy)


def test_a_live_stream_has_no_length(monkeypatch):
    world = _World(monkeypatch)
    track = world.player.current
    track._data.info.is_stream = True
    assert room_view.state(world.player)["now"]["length"] is None


def test_time_passing_is_not_news():
    shown = {"t": "state", "position": 10.0, "paused": False, "volume": 60}
    assert not room_view.differs(shown, {**shown, "position": 15.0}, 5.0)
    assert room_view.differs(shown, {**shown, "position": 40.0}, 5.0)
    assert room_view.differs(shown, {**shown, "volume": 70}, 0.0)
    assert room_view.differs(shown, {"t": "idle"}, 0.0)
    assert not room_view.differs({"t": "idle"}, {"t": "idle"}, 60.0)


# -- favourites and lyrics ------------------------------------------------------
async def test_the_heart_is_read_once_per_song_and_after_a_click(world, monkeypatch):
    async def favorite(_bot, user_id, _song, wanted):
        world.likes.return_value = bool(wanted)
        return ""

    monkeypatch.setattr(activity_actions, "favorite", favorite)
    socket = await world.page()
    first = await socket.receive_json(timeout=2)
    assert first["liked"] is False
    await asyncio.sleep(0.1)
    world.likes.assert_awaited_once_with(3, world.player.current)
    await socket.send_json({"do": "favorite", "n": first["n"], "to": 1})
    text, before = await _said(socket)
    assert text == "" and before[-1]["liked"] is True
    assert world.likes.await_count == 2


async def test_the_player_shows_without_the_favourites(world, caplog):
    world.likes.side_effect = OSError("a database address")
    socket = await world.page()
    assert (await socket.receive_json(timeout=2))["liked"] is False
    await asyncio.sleep(0.1)
    assert world.likes.await_count == 1  # not again at each tick
    assert "favourites failed" in caplog.text and "address" not in caplog.text


async def test_the_lyrics_come_before_the_end_of_the_wait(world, monkeypatch):
    answers = iter([{"t": "lyrics", "n": 1, "lines": []}, "Not now"])

    async def find(_bot, _user_id, _song):
        return next(answers)

    monkeypatch.setattr(activity_actions, "find_lyrics", find)
    socket = await world.page()
    await socket.receive_json(timeout=2)
    for expected, kinds in (("", ["lyrics", "state"]), ("Not now", ["state"])):
        await socket.send_json({"do": "lyrics", "n": 1})
        text, before = await _said(socket)
        assert text == expected and [m["t"] for m in before] == kinds


async def test_a_favourite_that_fails_logs_no_address(world, monkeypatch, caplog):
    monkeypatch.setattr(
        activity_actions, "favorite", AsyncMock(side_effect=OSError("a database address"))
    )
    world.discord.member = {"id": "3", "locale": "en-US"}
    socket = await world.page()
    await socket.receive_json(timeout=2)
    await socket.send_json({"do": "favorite", "n": 1, "to": 1})
    assert (await _said(socket))[0] == "That didn't work"
    assert "favorite failed" in caplog.text and "address" not in caplog.text
