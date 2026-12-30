"""The web side of the player page people open in a voice channel (a Discord Activity).

Off unless bot.ini has an ``[Activity]`` section with ``client_id`` and
``client_secret``: without them nothing listens. ``host`` is the address to bind,
127.0.0.1 by default.

A page signs in with a code Discord gave it. This cog trades the code for the
member's id, forgets Discord's token at once and answers with a ticket kept in
memory for an hour. The page then opens one connection and shows the ticket. From
there it only receives what ``cogs/music/room_view.py`` says that member may see, and
anything it sends closes the connection: the page is read only.

No address, id, code or ticket is ever logged.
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
from aiohttp import WSCloseCode, web
from discord.ext import commands

from cogs.music import room_view
from cogs.system.webstats import (
    WEBHOOK_TRUSTED_PROXIES,
    ScannerNoiseFilter,
    resolve_client_key,
)
from tools import i18n
from tools.config_loader import config_loader
from tools.i18n import _
from tools.lru_cache import BoundedLRU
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
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self' wss://*.discordsays.com; base-uri 'none'; form-action 'none'"
    ),
}

TICKET_SECONDS = 3600
HELLO_SECONDS = 5
TICK_SECONDS = 1.0
HEARTBEAT_SECONDS = 20
# Sign-ins per minute for everybody: each one is a call to Discord from this address,
# and Discord blocks an address that sends it too many bad ones.
LOGINS_PER_MINUTE = 60
LOGINS_AT_ONCE = 3
LOGIN_PAUSE_SECONDS = 60
# For one source. Discord's own proxy is a single source for many people, so the first
# one is wide and only the sign-ins Discord refuses are counted closely.
REQUESTS_PER_MINUTE = 300
FAILURES_PER_MINUTE = 10
# Connections that have not shown a ticket yet, half of them at most for one source.
MAX_WAITING = 50
MAX_PAGES = 200
PAGES_PER_MEMBER = 2

# Why a connection was closed, for the page.
CLOSE_TICKET = 4001  # unknown or too old: sign in again
CLOSE_FULL = 4003
CLOSE_ELSEWHERE = 4004  # the member opened the page again somewhere else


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
        }


class Activity(commands.Cog):
    """Serves the player page and keeps each open one up to date."""

    def __init__(self, bot):
        self.bot = bot
        self.client_id = config_loader.get("Activity", "client_id", fallback=None)
        self._secret = config_loader.get("Activity", "client_secret", fallback=None)
        self._runner = None
        self._tickets: dict[str, tuple[int, float]] = {}  # -> member id, end
        self._open: dict[int, list[web.WebSocketResponse]] = {}  # oldest first
        self._waiting = collections.Counter()  # by source
        self._sources = FixedWindowRateLimiter(
            limit=REQUESTS_PER_MINUTE, window=60.0, capacity=1024
        )
        self._failures = FixedWindowRateLimiter(
            limit=FAILURES_PER_MINUTE, window=60.0, capacity=1024
        )
        self._refused = BoundedLRU(1024)  # source -> when it may sign in again
        self._logins = FixedWindowRateLimiter(
            limit=LOGINS_PER_MINUTE, window=60.0, capacity=1
        )
        self._login_slots = asyncio.Semaphore(LOGINS_AT_ONCE)
        self._login_after = 0.0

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

    async def cog_unload(self):
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()

    def app(self) -> web.Application:
        app = web.Application(client_max_size=4096)
        for path, (name, kind) in PAGES.items():
            app.router.add_get(path, self._file((FILES / name).read_bytes(), kind))
        app.router.add_get("/api/config", self._config)
        app.router.add_post("/api/session", self._session)
        app.router.add_get("/api/ws", self._socket)
        app.on_shutdown.append(self._close_all)
        return app

    def _file(self, body, kind):
        tag = hashlib.sha256(body).hexdigest()[:32]

        async def send(request):
            self._check_source(request)
            headers = {**PAGE_HEADERS, "ETag": f'"{tag}"'}
            if any(known.value == tag for known in request.if_none_match or ()):
                return web.Response(status=304, headers=headers)
            return web.Response(
                body=body, content_type=kind, charset="utf-8", headers=headers
            )

        return send

    def _check_source(self, request):
        """The address asking, or a refusal when it asks too much."""
        forwarded = ",".join(request.headers.getall("X-Forwarded-For", ())) or None
        source = resolve_client_key(
            request.remote or "?", forwarded, WEBHOOK_TRUSTED_PROXIES
        )
        if not self._sources.check(source)[0]:
            raise web.HTTPTooManyRequests()
        return source

    async def _config(self, request):
        """What the page needs before it knows who is looking."""
        self._check_source(request)
        locale = i18n.normalize(request.query.get("lang", "")[:20])
        return web.json_response(
            {"client_id": self.client_id, "words": words(locale or i18n.DEFAULT_LOCALE)},
            headers={"Cache-Control": "no-store"},
        )

    # -- sign-in ----------------------------------------------------------
    async def _session(self, request):
        source = self._check_source(request)
        try:
            code = (await request.json())["code"]
        except (LookupError, ValueError, TypeError, RecursionError, web.RequestPayloadError):
            raise web.HTTPBadRequest() from None
        if not isinstance(code, str) or not re.fullmatch(r"[\w.-]{10,200}", code, re.ASCII):
            raise web.HTTPBadRequest()
        async with self._login_slots:
            # Read once it is this one's turn: those before it may have changed them.
            now = time.monotonic()
            if now < self._refused.get(source, 0.0):
                raise web.HTTPTooManyRequests()
            if now < self._login_after or not self._logins.check("all")[0]:
                raise web.HTTPServiceUnavailable()
            who = await self._who(code, source)
        if who is None or who[0] in self.bot.blacklist:
            raise web.HTTPForbidden()
        user_id, client_locale = who
        # The stand-in carries what an interaction would: Discord's own language.
        locale = await i18n.resolve_locale(
            self.bot,
            user_id=user_id,
            interaction=types.SimpleNamespace(locale=client_locale),
        )
        return web.json_response(
            {"ticket": self._ticket(user_id), "words": words(locale)},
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

    def _ticket(self, user_id):
        now = time.monotonic()
        self._tickets = {k: v for k, v in self._tickets.items() if v[1] > now}
        ticket = secrets.token_urlsafe(32)
        self._tickets[ticket] = (user_id, now + TICKET_SECONDS)
        return ticket

    # -- live connection --------------------------------------------------
    async def _socket(self, request):
        source = self._check_source(request)
        if (
            self._waiting.total() >= MAX_WAITING
            or self._waiting[source] >= MAX_WAITING // 2
        ):
            raise web.HTTPServiceUnavailable()
        if "Sec-WebSocket-Protocol" in request.headers:
            raise web.HTTPBadRequest()  # aiohttp would log what it says
        # No autoping: aiohttp answers a flood of pings in one go, without ever giving
        # the hand back to the bot. A page has no reason to send one.
        socket = web.WebSocketResponse(
            autoping=False, heartbeat=HEARTBEAT_SECONDS, timeout=2, max_msg_size=1024
        )
        self._waiting[source] += 1
        try:
            await socket.prepare(request)
            user_id, end = await self._hello(socket)
        finally:
            self._waiting[source] -= 1
            self._waiting += collections.Counter()  # drops the sources at zero
        if end <= time.monotonic():
            await socket.close(code=CLOSE_TICKET)
        elif sum(map(len, self._open.values())) >= MAX_PAGES:
            await socket.close(code=CLOSE_FULL)
        else:
            await self._watch(socket, user_id, end)
        return socket

    async def _hello(self, socket):
        """The member and the end of the ticket shown first; an end of 0 without one."""
        try:
            hello = await socket.receive_json(timeout=HELLO_SECONDS)
            return self._tickets[hello["ticket"]]
        except (TimeoutError, TypeError, ValueError, KeyError, RecursionError):
            return 0, 0.0

    async def _watch(self, socket, user_id, end):
        """Keep one page up to date until it leaves or its ticket ends."""
        mine = self._open.setdefault(user_id, [])
        mine.append(socket)
        began = time.monotonic()
        try:
            for oldest in mine[:-PAGES_PER_MEMBER]:
                await oldest.close(code=CLOSE_ELSEWHERE)
            with contextlib.suppress(ConnectionError):
                await self._show_until(socket, user_id, end)
        finally:
            mine.remove(socket)
            if not mine:
                self._open.pop(user_id, None)
            # 1001: the page was closed. 1006: the line was cut on the way. 1000 is also
            # what a page closed from another task (too many, bot stopping) reads as.
            log.info(
                "Player page: closed with code %s after %d s",
                socket.close_code,
                time.monotonic() - began,
            )

    async def _show_until(self, socket, user_id, end):
        shown, sent_at, answered_at = None, 0.0, 0.0
        while (now := time.monotonic()) < end:
            fresh = self._state_for(user_id)
            if shown is None or room_view.differs(shown, fresh, now - sent_at):
                await socket.send_json(fresh)
                shown, sent_at = fresh, now
            try:
                message = await socket.receive(timeout=TICK_SECONDS)
            except TimeoutError:
                continue
            # The only thing a page sends is its answer to our heartbeat.
            if message.type is web.WSMsgType.PONG and now - answered_at > HEARTBEAT_SECONDS / 4:
                answered_at = now
                continue
            await socket.close(code=WSCloseCode.POLICY_VIOLATION)  # nothing if it left
            return
        await socket.close(code=CLOSE_TICKET)

    def _state_for(self, user_id):
        # Without Discord's gateway nobody knows who left the room: show nothing new.
        webstats = self.bot.get_cog("Webstats")
        if webstats is None or not webstats.gateway_connected:
            return {"t": "offline"}
        return room_view.state(room_view.player_for(self.bot, user_id))

    async def _close_all(self, _app):
        sockets = [socket for mine in self._open.values() for socket in mine]
        await asyncio.gather(
            *(socket.close(code=WSCloseCode.GOING_AWAY) for socket in sockets),
            return_exceptions=True,
        )


async def setup(bot):
    await bot.add_cog(Activity(bot))
