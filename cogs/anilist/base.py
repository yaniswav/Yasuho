import datetime
import logging
import time

import discord

from . import feed_policy as af
from .edit_forms import EditSelectView, OnListSelectView, SeasonSelectView, TypeView
from .helpers import (
    API_URL,
    DEFAULT_SCORE_FORMAT,
    REDIRECT_URI,
    SCORE_FORMATS,
    TOKEN_URL,
    EntryUnavailable,
    _api_word,
    _format_score,
    _media_title,
    _media_unit,
    _progress_max,
    _status_label,
    channel_allows_adult,
    no_answer,
    no_answer_message,
    render_score,
)
from .media_view import MediaView, ResultView, SeasonView, adult_blocked_message
from .queries import (
    CANDIDATE_QUERY,
    ID_MEDIA_QUERY,
    MEDIA_ENTRY_QUERY,
    MEDIA_QUERY,
    PAGE_QUERY,
    SAVE_ENTRY_QUERY,
    SEARCH_ENTRY_QUERY,
    SEARCH_QUERY,
    VIEWER_QUERY,
)
from .throttle import (
    GLOBAL_LIMIT,
    GLOBAL_WINDOW,
    AniListCallRecorder,
    AniListThrottle,
    note_response,
)
from tools import crypto
from tools.config_loader import config_loader
from tools.http import TIMEOUT, get_session
from tools.i18n import _

log = logging.getLogger(__name__)


# --- Score-format cache -----------------------------------------------------
#
# The viewer's list score format (mediaListOptions.scoreFormat) drives how every
# ENTRY score is rendered/parsed. It changes rarely, so it is cached per Discord
# user with a LONG TTL (~1h) and simply self-heals at expiry; a fresh format is
# one authed call. Only the format STRING is ever cached - never a token. Times
# use ``time.monotonic()`` so a wall-clock change can never skew the window, and
# the map is swept past a hard size cap, mirroring the bounded ``account`` list
# cache and ``tools.cooldowns``.
_SCORE_FORMAT_TTL = 3600.0
_SCORE_FORMAT_SWEEP_AT = 500
# user_id -> (monotonic_ts, score_format_str).
_score_format_cache: dict = {}


def _score_format_get(user_id, now):
    """Return the cached score format for a user, or None if stale/absent."""

    hit = _score_format_cache.get(user_id)
    if hit is None:
        return None
    ts, fmt = hit
    if now - ts >= _SCORE_FORMAT_TTL:
        return None
    return fmt


def _score_format_put(user_id, fmt, now):
    """Cache a user's score format, sweeping stale rows once past the size cap."""

    _score_format_cache[user_id] = (now, fmt)
    if len(_score_format_cache) > _SCORE_FORMAT_SWEEP_AT:
        cutoff = now - _SCORE_FORMAT_TTL
        for key in [k for k, (ts, _f) in _score_format_cache.items() if ts < cutoff]:
            del _score_format_cache[key]


class AniListBase:
    """AniList lookups plus per-user account linking to edit your lists."""

    def __init__(self, bot):
        self.bot = bot

        # Bounds ONLY the user-driven interactive surface (lookups + button
        # clicks routed through _graphql). Separate from the pollers' own budget:
        # they never call this _graphql, so a burst here cannot starve them.
        self._throttle = AniListThrottle()

        # The ONE process-wide 429 diagnostic recorder (audit 2026-10-08): every
        # AniList call site - this cog's own lookups/oauth AND the pollers/feed
        # actions, which reach it via throttle.recorder_for(bot) - reports here,
        # so a 429 WARNING can say how much of the last 60s was OUR volume.
        self._call_recorder = AniListCallRecorder()

        try:
            self.client_id = config_loader.get("AniList", "clientId")
        except Exception:
            self.client_id = ""

        try:
            self.client_secret = config_loader.get("AniList", "clientSecret")
        except Exception:
            self.client_secret = ""

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _graphql(self, query, variables, token=None):
        """POST a GraphQL request to AniList. Returns the parsed JSON or None.

        User-driven ONLY: the airing / feed / chapter pollers use their own
        authenticated fetch, never this method. A process-wide interactive ceiling
        (see :class:`~cogs.anilist.throttle.AniListThrottle`) is applied here so no
        burst of lookups or button clicks can starve the pollers' share of the
        shared per-IP 429 budget - a dropped call never reaches the wire. A 429
        response is logged distinctly and counted so the operator can correlate
        interactive throttling with poller embargoes; the pollers' own embargo
        behaviour is untouched.
        """

        if not self._throttle.allow_global():
            log.warning(
                "AniList interactive ceiling reached (%d per %ds); dropping a "
                "user-driven GraphQL call to protect the pollers",
                GLOBAL_LIMIT,
                int(GLOBAL_WINDOW),
            )
            return None

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if token:
            headers["Authorization"] = "Bearer " + token

        try:
            async with get_session(self.bot).post(
                API_URL,
                json={"query": query, "variables": variables},
                headers=headers,
                timeout=TIMEOUT,
            ) as r:
                note_response(self._call_recorder, "lookup", r.headers, r.status)
                if r.status == 429:
                    self._throttle.note_throttled()
                    log.warning(
                        "AniList returned HTTP 429 on an interactive request; the "
                        "shared per-IP budget is under pressure and the airing / "
                        "feed / chapter pollers may be embargoed"
                    )
                return await r.json()
        except Exception:
            log.exception("AniList GraphQL request failed")
            return None

    async def _store_token(self, user_id, access_token, expires_in):
        """Persist the encrypted access token (never the plaintext)."""

        encrypted = crypto.encrypt(access_token)
        expires = None
        if expires_in:
            expires = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
                seconds=expires_in
            )

        query = """
            INSERT INTO anilist_tokens (user_id, token, expires)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id) DO UPDATE SET token = $2, expires = $3;
            """
        await self.bot.db_pool.execute(query, user_id, encrypted, expires)

    async def _token_status(self, user_id):
        """Classify a user's stored AniList token, without ever logging it.

        Returns ``(status, token)`` where ``status`` is one of:

          * ``"missing"`` - no linked account at all (no row);
          * ``"relink"``  - a row exists but the token is expired or can no
            longer be decrypted (key rotated / ciphertext tampered);
          * ``"ok"``      - a live token, decrypted into the returned string.

        The plaintext token is only ever handed back to the caller as a local
        value; it is never logged or echoed. Callers that only need the token
        (and treat every failure the same) can use :meth:`_get_token`.
        """

        query = "SELECT token, expires FROM anilist_tokens WHERE user_id = $1;"
        row = await self.bot.db_pool.fetchrow(query, user_id)
        if row is None:
            return "missing", None

        if row["expires"] and row["expires"] < datetime.datetime.now(
            datetime.timezone.utc
        ):
            return "relink", None

        token = crypto.decrypt(row["token"])
        if not token:
            return "relink", None
        return "ok", token

    async def _get_token(self, user_id):
        """Return the decrypted access token, or None if missing/expired/invalid."""

        _status, token = await self._token_status(user_id)
        return token

    async def _viewer_entry(self, user_id, media_id):
        """Return ``(entry, logged_in)`` for the user's list entry on a media.

        ``entry`` is the authenticated viewer's ``mediaListEntry`` (or ``None``
        when the media is not on their list), and ``logged_in`` is ``True`` only
        when a valid token was found. The query is sent with the user's OAuth
        token so AniList resolves the entry per-viewer; the token is never
        logged.

        Raises :class:`EntryUnavailable` when AniList did not answer: "not on the
        list" and "could not read the list" must not look the same, or a +1 would
        save progress 1 over the real one.
        """

        if media_id is None:
            return None, False

        token = await self._get_token(user_id)
        if not token:
            return None, False

        data = await self._graphql(
            MEDIA_ENTRY_QUERY, {"id": media_id}, token=token
        )
        media = ((data or {}).get("data") or {}).get("Media")
        if not media:
            raise EntryUnavailable(media_id)
        return media.get("mediaListEntry"), True

    async def _get_score_format(self, user_id):
        """Return the viewer's AniList score format, cached with a long TTL.

        Falls back to POINT_100 silently on any failure (no linked account,
        network error, unexpected shape) - that is exactly the behaviour the bot
        had before it read the format at all. The fallback is NEVER cached, so a
        fresh link or a transient blip self-heals on the next read; a real format
        is cached for ~1h since a user changes it rarely. The token is resolved
        only to authenticate the query and is never logged or cached.
        """

        now = time.monotonic()
        cached = _score_format_get(user_id, now)
        if cached is not None:
            return cached

        token = await self._get_token(user_id)
        if not token:
            return DEFAULT_SCORE_FORMAT

        try:
            data = await self._graphql(VIEWER_QUERY, {}, token=token)
            options = (
                ((data or {}).get("data") or {}).get("Viewer") or {}
            ).get("mediaListOptions") or {}
            fmt = options.get("scoreFormat")
            if fmt in SCORE_FORMATS:
                _score_format_put(user_id, fmt, now)
                return fmt
        except Exception:
            log.exception("AniList score format fetch failed")
        return DEFAULT_SCORE_FORMAT

    async def _exchange_code(self, user_id, code):
        """Exchange an OAuth PIN for a token and store it.

        Returns the AniList viewer name on success, or ``None`` on failure.
        The token and code are never logged or echoed.
        """

        payload = {
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": REDIRECT_URI,
            "code": (code or "").strip(),
        }

        try:
            async with get_session(self.bot).post(
                TOKEN_URL, json=payload, timeout=TIMEOUT
            ) as r:
                note_response(self._call_recorder, "oauth", r.headers, r.status)
                data = await r.json()
        except Exception:
            log.exception("AniList token exchange failed")
            return None

        access_token = (data or {}).get("access_token")
        if not access_token:
            return None

        await self._store_token(user_id, access_token, data.get("expires_in"))

        viewer = await self._graphql(VIEWER_QUERY, {}, token=access_token)
        viewer_data = ((viewer or {}).get("data") or {}).get("Viewer") or {}
        # Re-point any existing airing / chapter opt-in at the freshly linked
        # account: each poller keys off the stored numeric AniList id, so relinking
        # a DIFFERENT account while alerts are on would otherwise keep it reading the
        # old account's public list until the user toggled that tracker off then on.
        await self._repoint_airing_optin(user_id, viewer_data.get("id"))
        await self._repoint_chapter_optin(user_id, viewer_data.get("id"))
        name = viewer_data.get("name")
        return name or _("AniList user")

    async def _repoint_airing_optin(self, user_id, anilist_user_id):
        """Point ``user_id``'s existing airing opt-in at their freshly linked account.

        Best-effort and a no-op unless the user already has an airing opt-in row:
        linking never opts anyone in, it only re-targets a tracker that would
        otherwise poll a stale AniList id. A missing viewer id is ignored so a
        transient resolve failure cannot blank the stored id.
        """

        if anilist_user_id is None:
            return
        try:
            await self.bot.db_pool.execute(
                "UPDATE anilist_airing_optins SET anilist_user_id = $2 "
                "WHERE user_id = $1;",
                user_id,
                anilist_user_id,
            )
        except Exception:
            log.exception("AniList: could not re-point airing opt-in for %s", user_id)

    async def _repoint_chapter_optin(self, user_id, anilist_user_id):
        """Point ``user_id``'s existing chapter opt-in at their freshly linked account.

        Best-effort and a no-op unless the user already has a chapter opt-in row:
        linking never opts anyone in, it only re-targets a tracker that would
        otherwise poll a stale AniList id. A missing viewer id is ignored so a
        transient resolve failure cannot blank the stored id.
        """

        if anilist_user_id is None:
            return
        try:
            await self.bot.db_pool.execute(
                "UPDATE anilist_chapter_optins SET anilist_user_id = $2 "
                "WHERE user_id = $1;",
                user_id,
                anilist_user_id,
            )
        except Exception:
            log.exception("AniList: could not re-point chapter opt-in for %s", user_id)

    async def _search_candidates(self, title):
        """Return up to ~10 search candidates across both anime and manga, or None
        when AniList did not answer.

        The lack of a type filter is deliberate: it lets the edit flow tell
        the user that, e.g., "Berserk" exists as both an anime and a manga.
        """

        data = await self._graphql(SEARCH_QUERY, {"search": title})
        if no_answer(data):
            return None
        page = ((data or {}).get("data") or {}).get("Page") or {}
        return page.get("media") or []

    async def _search_candidates_for_user(self, title, token):
        """Like :meth:`_search_candidates`, but each media is tagged with the
        viewer's own ``mediaListEntry`` (resolved via their token). A candidate
        is "on their list" when that entry is not ``None``. The token is never
        logged. Used only by the update wizard; status/score keep the anonymous
        :meth:`_search_candidates`. Returns ``(error, candidates)``: one is None.
        """

        data = await self._graphql(
            SEARCH_ENTRY_QUERY, {"search": title}, token=token
        )
        if no_answer(data):
            return no_answer_message(data), None
        page = ((data or {}).get("data") or {}).get("Page") or {}
        return None, page.get("media") or []

    async def _reply(self, sender, content):
        """Send ``content`` via either a Context or an Interaction."""

        try:
            if isinstance(sender, discord.Interaction):
                if sender.response.is_done():
                    await sender.followup.send(content, ephemeral=True)
                else:
                    await sender.response.send_message(content, ephemeral=True)
            else:
                await sender.send(content)
        except Exception:
            log.exception("AniList reply failed")

    def _save_variables(self, media, field, value):
        """Build the SaveMediaListEntry variables for a single-field quick edit.

        ``field`` is one of ``progress``/``step``/``status``/``score``/``complete``.
        ``progress`` also sets the status to CURRENT, ``step`` leaves it alone and ``complete`` sets it to
        COMPLETED (plus the total progress when known), all in one mutation. This
        is the pure mapping the media editor and the collection dashboard both
        drive; keeping it in one place means both surfaces mutate identically.
        """

        variables = {"mediaId": media.get("id")}
        if field == "progress":
            variables["progress"] = value
            variables["status"] = "CURRENT"
        elif field == "step":
            variables["progress"] = value
        elif field == "status":
            variables["status"] = value
        elif field == "score":
            variables["score"] = value
        elif field == "complete":
            variables["status"] = "COMPLETED"
            total = _progress_max(media)
            if total:
                variables["progress"] = total
        return variables

    async def _save_entry(self, token, media, field, value):
        """Run a single-field quick edit as ``token``'s owner; return the entry.

        Resolves the shared :meth:`_save_variables` mapping, POSTs the mutation
        with the caller-supplied (never logged) token, and returns the saved
        ``SaveMediaListEntry`` dict (or ``None`` on failure). No user-facing side
        effects: the caller owns the confirmation. Shared by :meth:`_apply_edit`
        (which resolves the token then formats a reply) and the collection
        dashboard (which patches its local state and re-renders in place).
        """

        variables = self._save_variables(media, field, value)
        data = await self._graphql(SAVE_ENTRY_QUERY, variables, token=token)
        return ((data or {}).get("data") or {}).get("SaveMediaListEntry")

    async def _apply_edit(self, sender, user_id, media, field, value):
        """Apply a single ``field`` edit to ``user_id``'s list entry for ``media``.

        ``field`` is one of ``progress``/``status``/``score``/``complete``.
        ``complete`` sets the status to COMPLETED and, when the total is known,
        the progress to it in a single mutation. ``sender`` may be a Context or
        an Interaction; the type-aware confirmation is routed accordingly
        (episode vs chapter).
        """

        token = await self._get_token(user_id)
        if not token:
            return await self._reply(
                sender, _("Link your account first with `/anilist login`.")
            )

        entry = await self._save_entry(token, media, field, value)
        if not entry:
            return await self._reply(sender, _("Could not update that entry."))

        name = ((entry.get("media") or {}).get("title") or {}).get(
            "romaji"
        ) or _media_title(media)

        if field in ("progress", "step"):
            unit = _media_unit(media)
            message = _("Set **{name}** to {unit} {progress} ({status}).").format(
                name=name,
                unit=unit,
                progress=entry.get("progress"),
                status=_status_label(entry.get("status"), media),
            )
        elif field == "status":
            message = _("Set **{name}** to {status}.").format(
                name=name, status=_status_label(entry.get("status"), media)
            )
        elif field == "complete":
            progress = entry.get("progress")
            if progress:
                unit = _media_unit(media, plural=True)
                message = _("Completed **{name}** ({progress} {unit}).").format(
                    name=name, progress=progress, unit=unit
                )
            else:
                message = _("Marked **{name}** as completed.").format(name=name)
        else:
            score_format = await self._get_score_format(user_id)
            score = render_score(entry.get("score"), score_format) or _format_score(
                entry.get("score")
            )
            message = _("Scored **{name}** {score}.").format(name=name, score=score)

        await self._reply(sender, message)
        return entry

    async def _media_by_id(self, media_id):
        """Fetch a lightweight media object by id (for the autocomplete path)."""

        data = await self._graphql(ID_MEDIA_QUERY, {"id": media_id})
        return ((data or {}).get("data") or {}).get("Media")

    async def _edit_flow(self, ctx, title, field, value):
        """Resolve ``title`` (disambiguating anime/manga) then apply an edit."""

        token = await self._get_token(ctx.author.id)
        if not token:
            return await ctx.send(
                _("Link your account first with `/anilist login`.")
            )

        # Slash autocomplete supplies an "id:<n>" sentinel (collision-safe vs a
        # numeric title like "86"): resolve it directly, skipping the search.
        if title.startswith("id:") and title[3:].isdigit():
            async with ctx.typing():
                media = await self._media_by_id(int(title[3:]))
            if not media:
                return await ctx.send(_("Could not load that title."))
            return await self._apply_edit(ctx, ctx.author.id, media, field, value)

        async with ctx.typing():
            candidates = await self._search_candidates(title)

        if candidates is None:
            return await ctx.send(no_answer_message())
        if not candidates:
            return await ctx.send(
                _("No result for **{title}**.").format(title=title)
            )

        if len(candidates) == 1:
            return await self._apply_edit(
                ctx, ctx.author.id, candidates[0], field, value
            )

        view = EditSelectView(self, candidates, ctx.author.id, field, value)
        view.message = await ctx.send(
            content=_(
                "Multiple matches for **{title}** - pick the right one:"
            ).format(title=title),
            view=view,
        )

    async def _open_media_editor(self, ctx, media_id, token, fallback=None):
        """Open the full MediaView editor for a resolved media (ctx-driven path).

        Used by the wizard's single-candidate / ``id:`` entry points, where a
        ``Context`` (not a component interaction) cannot send a modal. The
        MediaView carries the StatusSelect / +1 / Complete / Edit tools, and its
        Edit button opens the same pre-filled modal from a component interaction.
        """

        data = await self._graphql(MEDIA_QUERY, {"id": media_id})
        media = ((data or {}).get("data") or {}).get("Media") or fallback
        if not media:
            return await ctx.send(_("Could not load that title."))
        # The wizard is a WRITE flow, but the editor it opens is the same public
        # card (cover, banner, synopsis) the lookups draw, so it obeys the same
        # rule - editing an adult entry is done in a channel allowed to show it.
        if af.blocks_adult(media.get("isAdult"), channel_allows_adult(ctx.channel)):
            return await ctx.send(adult_blocked_message())

        view = MediaView(self, media, ctx.author.id, token=token)
        view.message = await ctx.send(embed=view.overview_embed(), view=view)

    async def _update_wizard(self, ctx, title):
        """Guided ``update``, prioritising titles the user already tracks.

        update saves to the user's list, so a linked account is required.
        Routing:
          * exactly one matching entry on their list -> edit it directly;
          * several matching entries -> ask which one, scoped to their list;
          * nothing tracked -> the full add-a-new-entry wizard.
        """

        token = await self._get_token(ctx.author.id)
        if not token:
            return await ctx.send(
                _("Link your account first with `/anilist login`.")
            )

        # Autocomplete supplies an "id:<n>" sentinel: resolve straight to editor.
        if title.startswith("id:") and title[3:].isdigit():
            async with ctx.typing():
                return await self._open_media_editor(ctx, int(title[3:]), token)

        # Token-aware search so each candidate carries the viewer's own entry.
        async with ctx.typing():
            error, candidates = await self._search_candidates_for_user(title, token)

        if error:
            return await ctx.send(error)
        if not candidates:
            return await ctx.send(
                _("No result for **{title}**.").format(title=title)
            )

        on_list = [c for c in candidates if c.get("mediaListEntry")]

        # Exactly one tracked entry -> edit it directly, no questions asked.
        if len(on_list) == 1:
            async with ctx.typing():
                return await self._open_media_editor(
                    ctx, on_list[0].get("id"), token, fallback=on_list[0]
                )

        # Several tracked entries -> pick among ONLY what they actually track.
        if len(on_list) > 1:
            view = OnListSelectView(self, on_list, ctx.author.id)
            view.message = await ctx.send(
                content=_(
                    "You track several titles matching **{title}** - which one?"
                ).format(title=title),
                view=view,
            )
            return

        # Nothing tracked -> full wizard over the global results to add an entry.
        if len(candidates) == 1:
            async with ctx.typing():
                return await self._open_media_editor(
                    ctx, candidates[0].get("id"), token, fallback=candidates[0]
                )

        types_present = []
        for media in candidates:
            mtype = media.get("type")
            if mtype and mtype not in types_present:
                types_present.append(mtype)

        if len(types_present) >= 2:
            view = TypeView(self, candidates, ctx.author.id)
            view.message = await ctx.send(
                content=_("**{title}** - is it an anime or a manga?").format(
                    title=title
                ),
                view=view,
            )
            return

        only_type = types_present[0] if types_present else None
        view = SeasonSelectView(self, candidates, ctx.author.id, only_type)
        view.message = await ctx.send(
            content=_("Pick the exact title to update:"), view=view
        )

    # ------------------------------------------------------------------
    # Lookup commands (no auth required)
    # ------------------------------------------------------------------
    async def _lookup_payload(self, author_id, search, media_type, allow_adult=False):
        """Search AniList and build the interactive send payload.

        Returns ``(kwargs, view)``: ``kwargs`` are the send arguments
        (content/embed/view) and ``view`` is the AuthorView whose ``.message``
        the caller binds once sent (``None`` for the no-result case). Shared by
        the ``anime``/``manga`` command path (:meth:`_media_lookup`) and the
        discoverability hub's Search button, so both re-enter the exact same
        ResultSelect / MediaView experience without duplicating the fetch.

        ``allow_adult`` is the DESTINATION's answer to "may adult media be shown
        here?" (``helpers.channel_allows_adult`` of the channel this payload is
        being sent to). It defaults to False so a new caller that forgets it is
        safe rather than permissive: adult candidates are dropped from the picker
        and a single adult hit is refused outright, exactly as the feed drops
        adult activities outside an age-restricted channel.
        """

        data = await self._graphql(
            CANDIDATE_QUERY, {"search": search, "type": media_type}
        )
        if no_answer(data):
            return {"content": no_answer_message()}, None
        found = (((data or {}).get("data") or {}).get("Page") or {}).get("media") or []
        candidates = af.drop_adult(found, allow_adult)
        if not candidates:
            # A search that DID find something, all of it adult, is answered with
            # the rule rather than with "No result.": the member typed a title
            # they know exists, and a false empty only makes them retype it.
            # Browsing is different (see _browse_payload): nobody asked for a
            # particular title there, so the drop stays silent.
            if found:
                return {"content": adult_blocked_message()}, None
            return {"content": _("No result.")}, None

        token = await self._get_token(author_id)

        # A single match jumps straight to the full media view.
        if len(candidates) == 1:
            full = await self._graphql(MEDIA_QUERY, {"id": candidates[0]["id"]})
            if no_answer(full):
                return {"content": no_answer_message()}, None
            media = ((full or {}).get("data") or {}).get("Media")
            if not media:
                return {"content": _("No result.")}, None
            # Re-checked on the FULL media, not only on the candidate row: the
            # card is built from this object, and it is the object that carries
            # the cover, banner and synopsis being drawn.
            if af.blocks_adult(media.get("isAdult"), allow_adult):
                return {"content": adult_blocked_message()}, None
            view = MediaView(self, media, author_id, token=token)
            return {"embed": view.overview_embed(), "view": view}, view

        view = ResultView(self, candidates, author_id, media_type)
        return {
            "content": _(
                "Found {count} results for **{search}** - pick one:"
            ).format(count=len(candidates), search=search),
            "view": view,
        }, view

    async def _turned_away(self, ctx) -> bool:
        """Count one lookup command of the member; True (and said) past their limit."""
        if self._throttle.allow_lookup(ctx.author.id):
            return False
        await ctx.send(
            _("That's a lot of AniList searches. Try again in a minute."),
            ephemeral=True,
        )
        return True

    async def _media_lookup(self, ctx, search, media_type):
        """Search AniList and present results via the interactive flow."""

        if await self._turned_away(ctx):
            return
        allow_adult = channel_allows_adult(ctx.channel)
        async with ctx.typing():
            kwargs, view = await self._lookup_payload(
                ctx.author.id, search, media_type, allow_adult
            )
            message = await ctx.send(**kwargs)
        if view is not None:
            view.message = message

    async def _browse_payload(
        self, author_id, variables, media_type, label, allow_adult=False
    ):
        """Run a PAGE_QUERY browse and build the picker payload.

        Returns ``(kwargs, view)`` like :meth:`_lookup_payload`, and applies the
        same ``allow_adult`` rule to the listing: AniList's trending / popular
        pages do carry adult titles, and a picker row is one click away from the
        full card.
        """

        data = await self._graphql(PAGE_QUERY, variables)
        if no_answer(data):
            return {"content": no_answer_message()}, None
        media = af.drop_adult(
            (((data or {}).get("data") or {}).get("Page") or {}).get("media"),
            allow_adult,
        )
        if not media:
            return {"content": _("No result.")}, None

        view = ResultView(self, media, author_id, media_type)
        return {
            "content": _("**{label}** - pick one for details:").format(
                label=label
            ),
            "view": view,
        }, view

    async def _browse(self, ctx, variables, media_type, label):
        """Run a PAGE_QUERY browse and offer the results as a picker."""

        if await self._turned_away(ctx):
            return
        allow_adult = channel_allows_adult(ctx.channel)
        async with ctx.typing():
            kwargs, view = await self._browse_payload(
                ctx.author.id, variables, media_type, label, allow_adult
            )
            message = await ctx.send(**kwargs)
        if view is not None:
            view.message = message

    async def _seasonal_payload(self, author_id, season, year, allow_adult=False):
        """Fetch a season's anime and build the seasonal browser payload.

        Returns ``(kwargs, view)`` like :meth:`_browse_payload`, under the same
        ``allow_adult`` rule. Stepping to another season re-asks the question of
        the channel the click came from (SeasonView._change_season), so the
        navigation cannot walk around it either.
        """

        data = await self._graphql(
            PAGE_QUERY,
            {
                "sort": ["POPULARITY_DESC"],
                "type": "ANIME",
                "season": season,
                "seasonYear": year,
            },
        )
        if no_answer(data):
            return {"content": no_answer_message()}, None
        media = af.drop_adult(
            (((data or {}).get("data") or {}).get("Page") or {}).get("media"),
            allow_adult,
        )
        if not media:
            return {
                "content": _("No anime found for {season} {year}.").format(
                    season=_api_word(season), year=year
                )
            }, None

        view = SeasonView(self, media, author_id, season, year)
        return {
            "content": _(
                "**{season} {year} anime** - pick one for details:"
            ).format(season=_api_word(season), year=year),
            "view": view,
        }, view
