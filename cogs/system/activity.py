"""The web side of the player page people open in a voice channel (a Discord Activity).

Off unless bot.ini has an ``[Activity]`` section with ``client_id`` and
``client_secret``: without them nothing listens. ``host`` is the address to bind,
127.0.0.1 by default.

A page signs in with a code Discord gave it. This cog trades the code for the
member's id, forgets Discord's token at once and answers with a ticket kept in
memory for an hour. The page then opens one connection and shows the ticket. From
there it receives what ``cogs/music/room_view.py`` says that member may see and sends
the actions and the searches of ``cogs/system/activity_actions.py``, a few per second at
most. Anything else it sends closes the connection.

No address, id, code, ticket or searched word is ever logged: once an hour, one line says
how many pages were opened, signed in and refused.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
import hashlib
import logging
import pathlib
import re
import secrets
import time
import types

import aiohttp
import asyncpg
import sonolink
from aiohttp import WSCloseCode, web
from discord.ext import commands, tasks

from cogs.music import playerinfo, room_view
from cogs.system import activity_actions, activity_guard
from cogs.system.webstats import (
    WEBHOOK_TRUSTED_PROXIES,
    ScannerNoiseFilter,
    resolve_client_key,
)
from tools import i18n
from tools.config_loader import config_loader
from tools.i18n import _
from tools.lru_cache import BoundedLRU
from tools.quotas import SlidingWindowQuota
from tools.rate_limit import FixedWindowRateLimiter

log = logging.getLogger(__name__)

_server_logger = logging.getLogger("aiohttp.server.yasuho_activity")
_server_logger.addFilter(ScannerNoiseFilter())

PORT = 55001
API = "https://discord.com/api/v10"
FILES = pathlib.Path(__file__).resolve().parents[2] / "ressources" / "activity"
PAGES = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/sdk.js": ("sdk.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Styles only: on phones, Discord adds the size of its own bar to the page that way.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self'; "
        "connect-src 'self' wss://*.discordsays.com; base-uri 'none'; form-action 'none'"
    ),
}

TICKET_SECONDS = 3600
HELLO_SECONDS = 5
TICK_SECONDS = 1.0
HEARTBEAT_SECONDS = 20
# Sign-ins per minute for everybody: each one is a call to Discord from this address,
# and Discord blocks an address that sends it too many bad ones. Those Discord's proxy
# puts a name on have their own: nobody else can use them up.
LOGINS_PER_MINUTE = 60
LOGINS_AT_ONCE = 3
LOGIN_PAUSE_SECONDS = 60
# For one source: a member when Discord's proxy names them, an address otherwise. That
# proxy is a single address for many people, so an address may ask a lot, and only the
# sign-ins Discord refuses are counted closely.
REQUESTS_PER_MINUTE = 300
MEMBER_REQUESTS_PER_MINUTE = 30
FAILURES_PER_MINUTE = 10
# Out of LOGINS_PER_MINUTE, which everybody shares: no member the proxy names may use
# it up alone.
MEMBER_LOGINS_PER_MINUTE = 5
# Pages one member may open, named by the proxy or not: their ticket says who they are.
MEMBER_PAGES_PER_MINUTE = 30
# Connections that have not shown a ticket yet: for everybody, an address and a member.
MAX_WAITING = 500
ADDRESS_WAITING = 50
MEMBER_WAITING = 5
MAX_PAGES = 200
SEND_SECONDS = 10  # for a page to take what it is sent
CLOSE_SECONDS = 3
PAGES_PER_MEMBER = 2
# One action per second for one member, five of them at once at most.
ACTIONS = 5
ACTIONS_SECONDS = 5.0
TOO_FAST_SECONDS = 1.0
# How long a page waits for its action. The action itself is never cut.
ACTION_SECONDS = 10
# Their text can hold an address (Lavalink's, the database's), an id or a title.
PRIVATE_ERRORS = (
    sonolink.SonoLinkException, aiohttp.ClientError, asyncpg.PostgresError,
    asyncpg.InterfaceError, OSError,  # a timeout is one of these
)

# Why a connection was closed, for the page.
CLOSE_TICKET = 4001  # unknown or too old: sign in again
CLOSE_FULL = 4003
CLOSE_LATER = 1013  # the page tries again by itself, less and less often
CLOSE_ELSEWHERE = 4004  # the member opened the page again somewhere else
# 1001: the page was closed. 1006: the line was cut on the way. 1000 is also what a page
# closed from another task (too many, bot stopping) reads as. A page may send any other.
COUNTED_CODES = (1000, 1001, 1006, CLOSE_LATER, CLOSE_TICKET, CLOSE_FULL, CLOSE_ELSEWHERE)


def _tag(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()[:32]


def page_files() -> dict[str, bytes]:
    """The files of the page, each one asked for under an address that follows its content.

    Discord's proxy lets browsers keep everything but the page itself for four hours,
    whatever we say: a new page would run with the old script and the old style.
    """
    files = {name: (FILES / name).read_bytes() for name, _kind in PAGES.values()}
    # In this order: the script's own address follows the one it loads the SDK from.
    for name, user in (("sdk.js", "app.js"), ("app.js", "index.html"), ("style.css", "index.html")):
        address = f"{name}?v={_tag(files[name])}".encode()
        files[user] = files[user].replace(name.encode(), address)
    return files


@functools.lru_cache(maxsize=None)  # one entry per catalog
def words(locale: str) -> dict[str, str]:
    """Every text of the page, in one language."""
    with i18n.locale(locale):
        return {
            "lang": locale.replace("_", "-"),
            "connecting": _("Connecting..."),
            "reconnecting": _("Reconnecting..."),
            "retry": _("Try again"),
            "failed": _("That didn't work"),
            "failed_text": _("The player can't be reached right now. Try again in a moment."),
            "outside": _("Open me in Discord"),
            "outside_text": _("This page only works inside Discord."),
            "nowhere": _("Join the voice channel"),
            "nowhere_text": _(
                "The player shows up here as soon as you are in a voice channel where I play."
            ),
            "idle": _("Nothing is playing right now."),
            "idle_text": _("Use /play in the server to start the music."),
            "closed": _("The player is turned off on this server."),
            "closed_text": _("Use the music panel or the commands in the server."),
            "full": _("Too many people are watching the player right now."),
            "elsewhere": _("You opened the player somewhere else."),
            "now": _("Now Playing"),
            "next": _("Up next"),
            "empty": _("The queue is empty."),
            "more": _("... and {count} more"),
            "paused": _("⏸ Paused"),
            "live": _("LIVE"),
            "volume": _("Volume"),
            "position": _("Position in the song"),
            "pause": _("Pause"),
            "resume": _("Resume"),
            "previous_song": _("Previous song"),
            "next_song": _("Next song"),
            "play": _("Play now"),
            "add": _("Add"),
            "add_song": _("Add a song"),
            "song": _("Song or URL"),
            "search": _("Search"),
            "back": _("Back"),
            "shuffle": _("Shuffle"),
            "loop": _("Loop"),
            "loop_0": _("Off"),
            "loop_1": _("On (queue)"),
            "loop_2": _("On (track)"),
            "favorite": _("Favorite"),
            "lyrics": _("Lyrics"),
            "show_lyrics": _("Show lyrics"),
            "no_lyrics": _("I couldn't find any lyrics for this track."),
            # The panel's sentence, without its Discord mark for small text.
            "lyrics_from": _("-# Lyrics from {source}").removeprefix("-# "),
        }


class Activity(commands.Cog):
    """Serves the player page and keeps each open one up to date."""

    def __init__(self, bot):
        self.bot = bot
        self.client_id = config_loader.get("Activity", "client_id", fallback=None)
        self._secret = config_loader.get("Activity", "client_secret", fallback=None)
        self._runner = None
        # -> member id, language, end
        self._tickets: dict[str, tuple[int, str, float]] = {}
        self._open: dict[int, list[web.WebSocketResponse]] = {}  # oldest first
        self._waiting = collections.Counter()  # by source
        self._sources = FixedWindowRateLimiter(
            limit=REQUESTS_PER_MINUTE, window=60.0, capacity=1024
        )
        self._failures = FixedWindowRateLimiter(
            limit=FAILURES_PER_MINUTE, window=60.0, capacity=1024
        )
        self._refused = BoundedLRU(1024)  # source -> when it may sign in again
        self._files = FixedWindowRateLimiter(
            limit=REQUESTS_PER_MINUTE, window=60.0, capacity=1024
        )
        # The same with an address that is not the one the page gives: nothing keeps an
        # answer to those, and they must not use up what real pages need.
        self._odd_files = FixedWindowRateLimiter(
            limit=REQUESTS_PER_MINUTE, window=60.0, capacity=1024
        )
        self._member_logins = FixedWindowRateLimiter(
            limit=MEMBER_LOGINS_PER_MINUTE, window=60.0, capacity=1024
        )
        self._member_pages = FixedWindowRateLimiter(
            limit=MEMBER_PAGES_PER_MINUTE, window=60.0, capacity=1024
        )
        self._members = FixedWindowRateLimiter(
            limit=MEMBER_REQUESTS_PER_MINUTE, window=60.0, capacity=1024
        )
        self._signatures = activity_guard.Signatures()
        # By whether the proxy named the member.
        self._logins = FixedWindowRateLimiter(
            limit=LOGINS_PER_MINUTE, window=60.0, capacity=2
        )
        self._login_slots = {
            named: asyncio.Semaphore(LOGINS_AT_ONCE) for named in (True, False)
        }
        self._login_after = 0.0
        self._actions = SlidingWindowQuota(ACTIONS, ACTIONS_SECONDS)  # by member
        self._acting: set[asyncio.Task] = set()
        self._idle: set[web.WebSocketResponse] = set()  # their member is in no room
        self._counts = collections.Counter()  # since the last line about them

    @property
    def opens(self) -> bool:
        """Whether Discord opens this page for this bot, and not for a test application."""
        return self._runner is not None and self.client_id == str(self.bot.application_id)

    async def cog_load(self):
        if not self.client_id or not self._secret:
            log.info("[Activity] is not configured; the player page stays off.")
            return
        host = config_loader.get("Activity", "host", fallback="127.0.0.1")
        try:
            self._runner = web.AppRunner(
                self.app(), access_log=None, logger=_server_logger, shutdown_timeout=2
            )
            await self._runner.setup()
            await web.TCPSite(self._runner, host, PORT).start()
        except OSError:
            # The rest of the bot does not depend on it: never fail the load.
            log.exception("The player page could not start")
            await self.cog_unload()
            return
        log.info("Player page listening on %s:%d", host, PORT)
        self._tell_counts.start()

    @tasks.loop(hours=1)
    async def _tell_counts(self):
        counts, self._counts = self._counts, collections.Counter()
        if counts:
            log.info(
                "Player page, last hour: %s",
                ", ".join(f"{what} {count}" for what, count in sorted(counts.items())),
            )

    async def cog_unload(self):
        self._tell_counts.cancel()
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()

    def app(self) -> web.Application:
        app = web.Application(client_max_size=4096)
        files = page_files()
        for path, (name, kind) in PAGES.items():
            # Discord's proxy keeps all of them but the page itself: only that one is asked
            # for by many people from one address.
            app.router.add_get(path, self._file(path, files[name], kind))
        app.router.add_get("/api/config", self._config)
        app.router.add_post("/api/session", self._session)
        app.router.add_get("/api/ws", self._socket)
        app.on_shutdown.append(self._close_all)
        return app

    def _file(self, path, body, kind):
        tag = _tag(body)

        async def send(request):
            # As it was sent: "%76" is "v" too, but another address for a proxy.
            known = request.raw_path in (path, f"{path}?v={tag}")
            limit = self._files if known else self._odd_files
            if path != "/" and not limit.check(self._address(request))[0]:
                raise web.HTTPTooManyRequests()
            headers = {**PAGE_HEADERS, "ETag": f'"{tag}"'}
            if any(each.value == tag for each in request.if_none_match or ()):
                return web.Response(status=304, headers=headers)
            return web.Response(
                body=body, content_type=kind, charset="utf-8", headers=headers
            )

        return send

    def _check_source(self, request):
        """Who is asking, or a refusal when they ask too much.

        A member's id when Discord's proxy names them, an address otherwise. Not for the
        page and its words: a refusal costs as much as they do, and many people share the
        address of that proxy.
        """
        application = self.bot.application
        member = self._signatures.member(
            request.headers, self.client_id, application and application.verify_key
        )
        if member is not None:
            if not self._members.check(member)[0]:
                raise web.HTTPTooManyRequests()
            return member
        source = self._address(request)
        if not self._sources.check(source)[0]:
            raise web.HTTPTooManyRequests()
        return source

    @staticmethod
    def _address(request):
        forwarded = ",".join(request.headers.getall("X-Forwarded-For", ())) or None
        return resolve_client_key(
            request.remote or "?", forwarded, WEBHOOK_TRUSTED_PROXIES
        )

    async def _config(self, request):
        """What the page needs before it knows who is looking."""
        locale = i18n.normalize(request.query.get("lang", "")[:20])
        return web.json_response(
            {"client_id": self.client_id, "words": words(locale or i18n.DEFAULT_LOCALE)},
            headers={"Cache-Control": "no-store"},
        )

    # -- sign-in ----------------------------------------------------------
    async def _session(self, request):
        # Another site cannot make its visitors send this type without our consent.
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        source = self._check_source(request)
        named = isinstance(source, int)
        self._counts["sign-ins named by the proxy" if named else "sign-ins not named"] += 1
        try:
            code = (await request.json())["code"]
        except (LookupError, ValueError, TypeError, RecursionError, web.RequestPayloadError):
            raise web.HTTPBadRequest() from None
        if not isinstance(code, str) or not re.fullmatch(r"[\w.-]{10,200}", code, re.ASCII):
            raise web.HTTPBadRequest()
        if named and not self._member_logins.check(source)[0]:
            raise web.HTTPTooManyRequests()
        async with self._login_slots[named]:
            # Read once it is this one's turn: those before it may have changed them.
            now = time.monotonic()
            if now < self._refused.get(source, 0.0):
                raise web.HTTPTooManyRequests()
            if now < self._login_after or not self._logins.check(named)[0]:
                self._counts["sign-ins turned away"] += 1
                raise web.HTTPServiceUnavailable()
            who = await self._who(code, source)
        if who is None or who[0] in self.bot.blacklist:
            self._counts["sign-ins refused"] += 1
            raise web.HTTPForbidden()
        self._counts["sign-ins accepted"] += 1
        user_id, client_locale = who
        # The stand-in carries what an interaction would: Discord's own language.
        locale = await i18n.resolve_locale(
            self.bot,
            user_id=user_id,
            interaction=types.SimpleNamespace(locale=client_locale),
        )
        return web.json_response(
            {"ticket": self._ticket(user_id, locale), "words": words(locale)},
            headers={"Cache-Control": "no-store"},
        )

    async def _who(self, code, source):
        """The id and language of the member Discord gave ``code`` to, or None."""
        form = {
            "client_id": self.client_id,
            "client_secret": self._secret,
            "grant_type": "authorization_code",
            "code": code,
        }
        http = self.bot.http_session
        try:
            async with http.post(f"{API}/oauth2/token", data=form) as answer:
                # A made-up or used code. Discord being down is not the source's fault.
                if answer.status == 400 and not self._failures.check(source)[0]:
                    self._refused[source] = time.monotonic() + LOGIN_PAUSE_SECONDS
                if not self._accepted(answer):
                    return None
                token = (await answer.json())["access_token"]
            headers = {"Authorization": f"Bearer {token}"}
            async with http.get(f"{API}/users/@me", headers=headers) as answer:
                if not self._accepted(answer):
                    return None
                member = await answer.json()
                return int(member["id"]), member.get("locale")
        except (aiohttp.ClientError, TimeoutError, KeyError, TypeError, ValueError) as error:
            log.warning("Player page: sign-in failed (%s)", type(error).__name__)
            return None

    def _accepted(self, answer):
        if answer.status == 200:
            return True
        if answer.status == 429:
            self._login_after = time.monotonic() + LOGIN_PAUSE_SECONDS
        # Anybody can send a made-up code: no line for those.
        if answer.status != 400:
            log.warning("Player page: Discord answered %d to a sign-in", answer.status)
        return False

    def _ticket(self, user_id, locale):
        ticket = secrets.token_urlsafe(32)
        self._tickets[ticket] = (user_id, locale, time.monotonic() + TICKET_SECONDS)
        # Forgotten on time, as the privacy policy says, even if nobody else signs in.
        asyncio.get_running_loop().call_later(TICKET_SECONDS, self._tickets.pop, ticket, None)
        return ticket

    # -- live connection --------------------------------------------------
    async def _socket(self, request):
        source = self._check_source(request)
        named = isinstance(source, int)
        # Each kind has its places: silent lines without a name do not take the others'.
        waiting = sum(
            count for each, count in self._waiting.items() if isinstance(each, int) == named
        )
        if (
            waiting >= MAX_WAITING
            or self._waiting[source] >= (MEMBER_WAITING if named else ADDRESS_WAITING)
        ):
            self._counts["connections turned away"] += 1
            raise web.HTTPServiceUnavailable()
        if "Sec-WebSocket-Protocol" in request.headers:
            raise web.HTTPBadRequest()  # aiohttp would log what it says
        # No autoping: aiohttp answers a flood of pings in one go, without ever giving
        # the hand back to the bot. A page has no reason to send one.
        socket = web.WebSocketResponse(
            autoping=False, heartbeat=HEARTBEAT_SECONDS, timeout=2, max_msg_size=1024
        )
        # Counted before it is enforced: nothing says what Discord's proxy sends here.
        ours = f"https://{self.client_id}.discordsays.com"
        if request.headers.get("Origin") != ours:
            self._counts["connections from another origin"] += 1
        line = request.transport
        if line is None:  # gone already
            raise web.HTTPBadRequest()
        line.set_protocol(activity_guard.Meter(request.protocol, line, self._note_flood))
        self._waiting[source] += 1
        try:
            await socket.prepare(request)
            user_id, locale, end = await self._hello(socket)
        finally:
            self._waiting[source] -= 1
            self._waiting += collections.Counter()  # drops the sources at zero
        if end <= time.monotonic():
            await self._close(socket, CLOSE_TICKET)
        elif not self._member_pages.check(user_id)[0]:
            await self._close(socket, CLOSE_LATER)
        elif not await self._make_room(user_id):
            await self._close(socket, CLOSE_FULL)
        else:
            # What the bot says, and a vote started from here, are in the member's language.
            with i18n.locale(locale):
                await self._watch(socket, functools.partial(self._say, socket, line), user_id, end)
        return socket

    def _note_flood(self):
        self._counts["connections cut for a flood"] += 1

    async def _make_room(self, user_id) -> bool:
        """Whether one more page fits, at the price of one that shows no music."""
        if sum(map(len, self._open.values())) < MAX_PAGES:
            return True
        if len(self._open.get(user_id, ())) >= PAGES_PER_MEMBER:
            return True  # it takes the place of their oldest one
        if not self._idle:
            return False
        await self._close(self._idle.pop(), CLOSE_FULL)
        return True

    @staticmethod
    async def _close(socket, code):
        """Close a page, without waiting for one that reads nothing."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CLOSE_SECONDS):
                await socket.close(code=code, drain=False)

    @staticmethod
    async def _say(socket, line, message):
        try:
            async with asyncio.timeout(SEND_SECONDS):
                await socket.send_json(message)
        except TimeoutError:  # it reads nothing: it must not keep its place
            line.abort()
            raise ConnectionResetError from None

    async def _hello(self, socket):
        """What the ticket shown first says; an end of 0 without one."""
        try:
            hello = await socket.receive_json(timeout=HELLO_SECONDS)
            return self._tickets[hello["ticket"]]
        except (TimeoutError, TypeError, ValueError, KeyError, RecursionError):
            return 0, None, 0.0

    async def _watch(self, socket, say, user_id, end):
        """Keep one page up to date until it leaves or its ticket ends."""
        mine = self._open.setdefault(user_id, [])
        mine.append(socket)
        try:
            others = user_id not in self._owners()  # than whoever tries it
            if others:
                self._counts["pages opened"] += 1
            for oldest in mine[:-PAGES_PER_MEMBER]:
                await self._close(oldest, CLOSE_ELSEWHERE)
            with contextlib.suppress(ConnectionError):
                await self._show_until(socket, say, user_id, end)
        finally:
            self._idle.discard(socket)
            mine.remove(socket)
            if not mine:
                self._open.pop(user_id, None)
            # Counted, and not a line each: anybody can open and close pages.
            code = socket.close_code
            what = code if code in COUNTED_CODES else "another code"
            if others:
                self._counts[f"closed with {what}"] += 1

    def _owners(self):
        application = self.bot.application
        if application is None:
            return ()
        team = application.team
        return {each.id for each in (team.members if team else [application.owner])}

    async def _show_until(self, socket, say, user_id, end):
        shown, sent_at, answered_at, said = None, 0.0, 0.0, None
        liked = {}  # number of the song -> whether it is one of the member's favourites
        found = []  # the songs of this page's last search
        while (now := time.monotonic()) < end:
            fresh = await self._state_for(user_id, liked)
            if fresh is not None and (
                shown is None or room_view.differs(shown, fresh, now - sent_at)
            ):
                await say(fresh)
                shown, sent_at = fresh, now
                (self._idle.add if fresh["t"] == "nowhere" else self._idle.discard)(socket)
            if said is not None:
                await say({"t": "said", "text": said})
                said = None
            try:
                message = await socket.receive(timeout=TICK_SECONDS)
            except TimeoutError:
                continue
            # Its answer to our heartbeat.
            if message.type is web.WSMsgType.PONG and now - answered_at > HEARTBEAT_SECONDS / 4:
                answered_at = now
                continue
            if message.type is web.WSMsgType.TEXT:
                order = activity_actions.read(message.data)
                if order is not None and order[0] == "add":
                    # Only a song this page was shown, never one it would name itself.
                    place = order[2]
                    order = ("add", None, found[place]) if place < len(found) else None
                if order is not None:
                    said = await self._do(user_id, order)
                    if isinstance(said, list):
                        found = said
                        await say(room_view.found(found))
                        said = activity_actions.count(found)
                    elif isinstance(said, dict):  # the lyrics
                        await say(said)
                        said = ""
                    if order[0] == "favorite":
                        liked.clear()  # read it again
                    shown = None  # a small move is no news, but this page is waiting for it
                    continue
            await self._close(socket, WSCloseCode.POLICY_VIOLATION)  # nothing if it left
            return
        await self._close(socket, CLOSE_TICKET)

    async def _do(self, user_id, order):
        """Run one action; what to tell the member, the songs a search found or the lyrics."""
        if not self._actions.hit(user_id):
            await asyncio.sleep(TOO_FAST_SECONDS)  # for a page that never waits
            return _("You are clicking too fast - give it a moment.")
        # Never cancelled: a skip cut half-way has moved the queue and not the sound.
        task = asyncio.create_task(self._act(user_id, order))
        self._acting.add(task)
        task.add_done_callback(self._acting.discard)
        await asyncio.wait({task}, timeout=ACTION_SECONDS)
        return task.result() if task.done() else _("That didn't work")

    async def _act(self, user_id, order):
        try:
            if order[0] == "search":
                return await activity_actions.search(self.bot, user_id, order[2])
            if order[0] == "lyrics":
                return await activity_actions.find_lyrics(self.bot, user_id, order[1])
            if order[0] == "favorite":
                return await activity_actions.favorite(self.bot, user_id, *order[1:])
            return await activity_actions.act(self.bot, user_id, *order)
        except PRIVATE_ERRORS as error:
            log.warning("Player page: %s failed (%s)", order[0], type(error).__name__)
        except Exception:
            log.exception("Player page: %s failed", order[0])
        return _("That didn't work")

    async def _state_for(self, user_id, liked):
        """What this member sees now, None to leave their page as it is."""
        # Without Discord's gateway nobody knows who left the room: show nothing new.
        webstats, music = self.bot.get_cog("Webstats"), self.bot.get_cog("Music")
        if webstats is None or music is None or not webstats.gateway_connected:
            return {"t": "offline"}
        player, member = room_view.seat(self.bot, user_id)
        if player is None:
            guild = room_view.without_player(self.bot, user_id)
            if guild is None:
                return {"t": "nowhere"}
            open_there = await activity_actions.is_open(self.bot, guild.id)
            return {"t": "idle" if open_there else "closed"}
        if not await activity_actions.is_open(self.bot, playerinfo.guild_id_of(player)):
            return {"t": "closed"}
        rights = await activity_actions.rights(music, player, member)
        # While Autoplay looks for a song, the one that ended would show again at 0:00.
        if player.choosing:
            return None
        state, track = room_view.state(player, rights), player.current
        if track is not None:
            if state["n"] not in liked:
                liked.clear()
                liked[state["n"]] = await self._likes(music, user_id, track)
            state["liked"] = liked[state["n"]]
        return state

    async def _likes(self, music, user_id, track):
        try:
            return await music.is_favourite(user_id, track)
        except Exception as error:  # the music shows without it
            log.warning("Player page: favourites failed (%s)", type(error).__name__)
            return False

    async def _close_all(self, _app):
        sockets = [socket for mine in self._open.values() for socket in mine]
        await asyncio.gather(
            *(self._close(socket, WSCloseCode.GOING_AWAY) for socket in sockets),
            return_exceptions=True,
        )


async def setup(bot):
    await bot.add_cog(Activity(bot))
