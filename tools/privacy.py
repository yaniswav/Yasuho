"""User-controlled export and avatar-history deletion."""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import zipfile

from tools import settings
from tools.db import affected_rows

EXPORT_ARCHIVE_TARGET_BYTES = 6 * 1024 * 1024
AVATAR_TRACKING_KEY = "avatar_history_tracking"

# One personal-data export per user per hour, wherever it is asked from. Was a
# per-process ``@commands.cooldown(1, 3600, user)`` bucket on ``?mydata export``;
# it is now the window of the DB clock below, so the Discord command and the
# dashboard's ``mydata_export`` queue action share ONE limiter and a restart no
# longer hands out a free export.
EXPORT_COOLDOWN_SECONDS = 3600

# Export schema version. v2 added the social profile: `profile` (user_profiles)
# and `profile_visibility`, and moved the old gamer-ID row to `legacy_profile`.
# v3 added `profile_connections`: the external accounts linked to a profile,
# with the display cache each one keeps. v4 added the two rows the dashboard
# lot created under this user's id: `data_export_requests` (the single timestamp
# the shared export limiter keeps - see claim_export_slot) and
# `dashboard_requests` (the user-scoped rows of the dashboard action queue: what
# was asked, when, and how it ended).
# v5 added `topgg_votes`: the vote ledger (when you last voted for the bot, your
# streak, your lifetime count and the deadline of the XP boost it armed).
# v6 added `tickets_opened`: the METADATA of the support tickets this user
# opened (server, number, thread, status, timestamps). Never any content - a
# ticket's conversation is a Discord thread and is not stored at all.
# v7 added `rank_card`: the personal /rank card style (user_rank_cards) - the
# accent colour, and whether a background image is stored plus its size. The
# IMAGE ITSELF is deliberately not in the archive, and that is a considered
# call, not an omission: it is a derivative the bot made of a file the user
# uploaded and still holds (re-encoded WebP, cropped to the card), unlike
# `avatar_history`, whose blobs DO ship because they are images the user has no
# other copy of. The row is stated in full otherwise, so nothing about it is
# hidden - and it is erasable from both delete paths below.
# v8 added `has_encoded` to every `music_favorites` row: whether the favourite
# carries the Lavalink blob it is replayed from (rows saved before that column
# existed do not, and are resolved by search on first use). The BLOB itself is
# not in the archive, for the same reason the rank-card image is not - see the
# note at the query - so the row is still described completely.
# Everything up to here was additive, but a consumer that keys on the version
# must be able to tell them apart.
# v9 REMOVES fields, which is why the bump matters more than any before it: the
# `moderation_cases_as_moderator` rows are now the requester's OWN action facts
# only (guild, case number, action, timestamp). The target's user id and the
# moderator's free-text reason are gone from that projection - they are data
# about a THIRD PARTY that happens to be filed next to this user's id, and the
# old shape handed a former moderator a roster of who they sanctioned and why.
# A consumer written against v8 must not assume those columns are still there.
# v10 added two rows the archive had no way to show before:
#   * `season_podiums` - the monthly leveling podiums this user placed on. The
#     ONE permanent leveling record the bot keeps (every other XP row is a
#     running total that is overwritten), it is what PRIVACY.md means by
#     "monthly season results per server", and until now nothing surfaced it. It
#     is guild-scoped, so it dies with the guild like the rest of that server's
#     records - which is why it is exported but appears on no user erasure list.
#   * `bot_access` - whether this user is on the bot-wide blacklist (`blbot`).
#     One boolean, keyed by user alone with no guild anywhere, so no guild purge
#     can ever reach it and the export is the only thing that can state it. See
#     the note above USER_DELETE_QUERIES for why it is exported and never
#     deleted.
# v11 added `dashboard_audit`: the dashboard configuration journal, reduced to
# the requester's OWN entries (which server, which section, what verb, when).
# It is a COURTESY, and the same reduction `moderation_cases_as_moderator` got
# in v9: an admin can see the changes THEY made, never another actor's rows.
# Guild-scoped (guild_id NOT NULL), so it dies with the guild like `cases` and
# appears on no user erasure list - a departing admin does not get to erase the
# server's audit trail. The bot never writes this table; the dashboard does.
# v12 added `premium_entitlements`: this user's OWN Pack Confort rows (sku,
# entitlement type, deleted/consumed, the validity window, when it was last
# confirmed with Discord) - WHERE user_id, never WHERE guild_id, so a Yasuho+
# row (which belongs to a guild, not to any one member) never appears here.
# It is a PROJECTION of Discord's own ledger (tools/premium.py), so it is on
# the user erasure list too: deleting the local copy loses nothing, a resync
# restores it if the entitlement is still actually granted.
# v13 added `premium_grants`: this user's OWN owner-gifted Pack Confort rows
# (product, reason, who granted it and when, the validity window, who revoked
# it and when) - WHERE user_id, same carve-out as premium_entitlements: a
# gifted Yasuho+ row belongs to a GUILD and carries user_id NULL, so it never
# appears here. UNLIKE premium_entitlements this is NOT a projection of
# anything - it is the owner's own audit trail of a gift that Discord never
# saw - and that is exactly why it is on NO user erasure list, narrow or wide:
# deleting it would erase the record of what the owner did, not just what the
# user holds. It ships here, exported but never erasable, the same posture
# `blbot`/`dashboard_audit` already hold for the same reason (the record
# belongs to whoever wrote it, not to its subject).
# v14 added `premium_upsells`: this user's OWN limit-reached upsell throttle
# rows (tools/premium_upsell.py) - which limit key, and when they last saw the
# "a higher tier would help" line for it, plus the `*` row ("the last time
# this person opened /premium"). It is on the user erasure list too (see
# USER_DELETE_QUERIES below): deleting it costs the user nothing but an
# earlier-than-usual repeat of a message they can simply dismiss, so there is
# no reason to hold it past a forget request. v14 ALSO moves
# `premium_entitlements` from exported-but-not-yet-erasable onto the erasure
# list - the gap the M3a module docstring (tools/premium.py) and the comment
# that used to sit above USER_DELETE_QUERIES both deferred "to the UI lot":
# `/premium` (cogs/system/premium_panel.py) shipped in M3c, so the
# confirmation screen this gap was waiting on now exists, and the reasoning
# that justified the entry (it is a PROJECTION of Discord's own ledger - a
# resync restores it for free while the entitlement is still actually
# granted, so deleting the local copy loses nothing real) finally has
# somewhere to be said out loud. `premium_grants` is UNCHANGED: it stays
# exported, never erasable - it is the OWNER's audit trail of a gift, not a
# projection of anything, so forgetting it is not the recipient's call.
# v15 adds authored scheduled announcements, erased with their pending timers.
# v16 adds the suggestion box: the suggestions this user wrote (`suggestions_authored`)
# and the votes they cast (`suggestion_votes_cast`, by guild and number), both erased
# on request; the posted messages are deleted best effort by the confirm view.
# v17 adds birthdays: the day and month this user shared per server
# (`birthdays_shared`, no year is ever stored), erased on request.
# v18 adds the temporary roles a moderator gave this user (`temp_roles_held`: server,
# role, expiry), erased on request; the scheduled removal (a timers row) is kept.
# v19 adds the temporary-room settings remembered for this user (`room_prefs_saved`:
# server, hub, name, user limit, locked, hidden, updated_at; `room_prefs_opted_out` lists the servers
# where saving is turned off), erased on request.
# v20 adds the satisfaction rating, the optional comment and the rating time to each
# `tickets_opened` row (the comment is text the user wrote), erased on request.
# v21 adds what still named the user without being shown: servers where they are muted
# (`muted_in_servers`), scheduled actions about them (`pending_actions`: end of a ban or of
# a role, vote reminder), tickets they took or closed as staff (`tickets_handled`, their
# half only), Twitch watch lists (`twitch_watch_lists`) and the AniList follows and titles
# they added to a server's feeds (`anilist_feed_follows_added`, `anilist_feed_titles_added`).
# v22 adds `dashboard_logout`: when this user last logged out of the web dashboard.
# v23 adds `birthday_celebrations`: the last day this user was celebrated, per server.
EXPORT_VERSION = 23

# THE list of tables a profile lives in, deleted together. This mirrors
# retention.GUILD_DELETE_QUERIES for the USER side: profile data is keyed by
# user_id and carries no guild_id, so the guild purge never sees it - it is
# erased here, on the user's own request, or not at all.
# cogs/community/profile/storage.delete_profile delegates to this so the cog and
# the privacy path cannot drift.
PROFILE_DELETE_QUERIES = (
    ("user_profiles", "DELETE FROM user_profiles WHERE user_id = $1"),
    ("profile_visibility", "DELETE FROM profile_visibility WHERE user_id = $1"),
    # The external accounts linked to the profile, and the display cache each
    # one holds. Forgetting a profile that leaves a Steam handle (and the games
    # fetched with it) behind is not forgetting it.
    (
        "profile_connections",
        "DELETE FROM profile_connections WHERE user_id = $1",
    ),
    # The pre-migration table. Still holds the same gamer IDs until it is
    # dropped, so forgetting a profile must clear it too.
    ("profiles", "DELETE FROM profiles WHERE user_id = $1"),
)

# THE statement that unlinks an AniList account, written ONCE. `?anilist logout`
# runs it through :func:`delete_anilist_token` and the wide erasure list below
# runs the same string, so the voluntary unlink and the forget cannot drift into
# meaning two different things (the same reason
# cogs/community/profile/storage.delete_profile delegates here).
ANILIST_TOKEN_DELETE = "DELETE FROM anilist_tokens WHERE user_id = $1"

# THE WIDER list: everything a profile is, PLUS the user-scoped records that are
# not profile data but are still "about you". Behind `?mydata deleteprofile`
# (delete_user_data) and nothing else.
#
# WHY TWO LISTS. The narrow one above is reached by `/profile clear`, which has
# no confirmation step at all - it deletes inside a `ctx.typing()`. That is fine
# for data the user typed in and can type again, and it is the whole of what
# that command promises ("clear your entire profile, including who could see
# what"). It is NOT fine for a record the user cannot recreate: a member who
# runs `profile clear` to reset a bio must not silently lose an earned vote
# streak and a lifetime count with no undo and no warning. So anything
# unrecreatable goes here instead, on the path that asks first and says what it
# is about to destroy.
#
# The privacy invariant is untouched by the split: every table below is still
# user-erasable on request, still exported, and `?mydata deleteprofile` is the
# erasure verb PRIVACY.md names.
#
# WHAT IS ON NEITHER LIST, and why. Three user-keyed tables are deliberately
# exported and deliberately never deleted, for the SAME reason: erasing them
# would hand somebody something.
#   * `dashboard_logouts` - deleting it would let a copy of an old dashboard
#     cookie in again. Its rows go within two days anyway.
#   * `mydata_export_cooldown` - deleting it grants a fresh export slot, so
#     "delete my profile" would become a one-click way around the rate limit.
#   * `blbot` - the bot-wide blacklist. It is one column (member_id) and it is
#     moderation state, not profile data: it is set by the bot owner alone, it
#     is guild-independent (which is exactly why no guild purge reaches it), and
#     deleting it here would be a self-service unban of the bot's only
#     anti-abuse decision. It is still EXPORTED rather than hidden - the person
#     is already told in as many words when it happens (they are banned from
#     every guild with reason "Blacklisted", or "Blacklisted from bot" when
#     they join one later, and DMed why), so the fact is theirs
#     to read, and the structural guard in tests/tools/test_privacy.py holds
#     every user-keyed table to that rule with no exemption spent here.
#
# ANOTHER used to be exported but deliberately kept off both lists, for a
# different reason than those above: `premium_entitlements` (tools/premium.py)
# is a user's own Pack Confort rows, and deleting it costs them nothing to
# forget in principle (it is a PROJECTION of Discord's own ledger - the next
# resync would just restore it while the entitlement is still actually
# granted, same as a guild's rows on guild purge). The structural guard that
# otherwise requires this
# (`tests/tools/test_privacy.py::test_the_confirmation_names_everything_it_
# destroys`) demands that anything added to the WIDE list also be NAMED in the
# ``?mydata deleteprofile`` confirmation screen and its result message - a
# user-facing string that the foundations-only lot which first exported this
# table (M3a) deliberately did not add (no /premium command, no UI yet). That
# UI (`/premium`, cogs/system/premium_panel.py) shipped in M3c, so EXPORT_VERSION
# 14 (M5) closes the gap: `premium_entitlements` is now on the list below, with
# its phrase registered in usersettings.py's confirmation screen.
# `premium_grants` gets NO such entry, on purpose: it is the OWNER's audit
# trail of a gift, never a projection of anything Discord can hand back, so
# forgetting it is not the recipient's call - see its own comment in
# schema.sql for the full reasoning.
USER_DELETE_QUERIES = PROFILE_DELETE_QUERIES + (
    # The foreign-key cascade cancels pending deliveries in the same transaction.
    ("scheduled_announcements", "DELETE FROM scheduled_announcements WHERE author_id = $1"),
    # The suggestion box (cogs/community/suggestions): the votes this user cast
    # and the suggestions they wrote (other members' votes on them cascade). The
    # posted messages and threads are deleted best effort by the caller, from refs
    # read BEFORE this runs (cogs.community.suggestions.store.message_refs).
    ("suggestion_votes", "DELETE FROM suggestion_votes WHERE user_id = $1"),
    ("suggestions", "DELETE FROM suggestions WHERE author_id = $1"),
    # Birthdays (cogs/community/birthdays): one row per server the user shared it in.
    ("birthdays", "DELETE FROM birthdays WHERE user_id = $1"),
    ("birthday_celebrations", "DELETE FROM birthday_celebrations WHERE user_id = $1"),
    # Temporary roles (cogs/moderation/temprole): the record only. The scheduled
    # removal lives in its own `timers` row, which is NOT touched here, so the
    # role still comes off on time - forgetting the record must never turn a
    # temporary role into a permanent one.
    ("temp_roles", "DELETE FROM temp_roles WHERE user_id = $1"),
    # Remembered temporary-room settings (tools/roomprefs): one row per server.
    # room_prefs_off (the opt-out: only an on/off choice, no settings) is NOT in
    # this list on purpose, so erasing the profile never turns saving back on.
    ("room_prefs", "DELETE FROM room_prefs WHERE user_id = $1"),
    # The satisfaction ratings and comments this user left on tickets they opened
    # (cogs/config/tickets/rating). An UPDATE, not a DELETE: the ticket row is the
    # server's bookkeeping (who asked, when) and stays; what the member WROTE or
    # SCORED is cleared, so the server's counts simply lose that one vote.
    (
        "tickets_ratings",
        "UPDATE tickets SET rating = NULL, rating_comment = NULL, rated_at = NULL "
        "WHERE opener_id = $1 AND rating IS NOT NULL",
    ),
    # This user's OWN Pack Confort rows (tools/premium.py) - WHERE user_id
    # only, same carve-out the export query above uses, so a Yasuho+ row
    # (guild-scoped, user_id NULL) is never reachable from here. Safe to erase
    # outright: it is a PROJECTION of Discord's own ledger, and the next
    # reconciliation pass (tools.premium.reconcile) restores it for free while
    # the purchase is still actually active - see this list's own module
    # comment above for the gap this entry closes.
    (
        "premium_entitlements",
        "DELETE FROM premium_entitlements WHERE user_id = $1",
    ),
    # The limit-reached upsell throttle (tools/premium_upsell.py) - purely
    # internal pacing state (which limit key, and when it was last shown, plus
    # the `*` /premium-opened sentinel). Erasing it costs the user nothing but
    # possibly seeing a dismissible upsell line again sooner than usual, so
    # there is no reason to hold it past a forget request.
    ("premium_upsells", "DELETE FROM premium_upsells WHERE user_id = $1"),
    # The top.gg vote ledger. Not "profile" data in the fields-and-visibility
    # sense, but it is a per-user record of a behaviour ("this person votes for
    # us, and last did on this date") with no other way out, so a forget that
    # left it behind would not be a forget.
    # This is the OPPOSITE call from mydata_export_cooldown, which is exported
    # but deliberately NOT deleted, and the difference is the direction of the
    # gain: deleting the limiter row would HAND the user a fresh export slot,
    # while deleting this one only ever costs them (streak back to 1, boost
    # gone). There is nothing here to game.
    # The row is the durable half; the live XP boost is an in-memory entry on
    # the Leveling cog, dropped by cogs/community/votes.forget_vote_boost at the
    # one call site of delete_user_data.
    ("topgg_votes", "DELETE FROM topgg_votes WHERE user_id = $1"),
    # ... and the reminder that vote scheduled.
    (
        "vote_reminders",
        "DELETE FROM timers WHERE event = 'vote_reminder' "
        "AND extra->>'user_id' = ($1::bigint)::text",
    ),
    # The personal /rank card style (lot U1): the accent colour a member chose
    # and the BACKGROUND IMAGE they uploaded. Here and not on the narrow list
    # above, for two independent reasons:
    #   * the image is not "data the user typed in and can type again" - it is a
    #     file they may no longer hold, and `/profile clear` has no confirmation
    #     step and says nothing about rank cards, so it must not be able to
    #     destroy one. Same reasoning as topgg_votes right above.
    #   * it is not profile data at all: it is a LEVELING row, and the narrow
    #     list is "THE list of tables a profile lives in".
    # The member's own verb for this is `/rankcard clear` (which is instant and
    # explicit); `?mydata deleteprofile` erases it here, behind the confirmation
    # view that names what is about to go.
    ("user_rank_cards", "DELETE FROM user_rank_cards WHERE user_id = $1"),
    # The AniList OAuth token. It is ciphertext at rest, and it is still a LIVE
    # credential the bot holds on this user's behalf: a forget that left it
    # behind would leave the bot able to read and write their AniList list after
    # they asked to be forgotten. Wide list rather than narrow, for the standard
    # reason: `/profile clear` neither warns about AniList nor mentions it, and
    # this row is not something its owner can type back - it only exists again
    # after a fresh OAuth round trip (`/anilist login`).
    # The voluntary verb for the same row is `?anilist logout`, which runs the
    # very same statement - see ANILIST_TOKEN_DELETE above.
    ("anilist_tokens", ANILIST_TOKEN_DELETE),
    # The two notification opt-ins (airing episodes, new chapters). Their
    # off-switch (`/anilist airing`, `/anilist chapters`) only sets
    # `enabled = FALSE`, deliberately - a member whose DMs closed can flip it
    # back on without re-resolving anything - so until this list grew, NOTHING
    # anywhere deleted these rows: the Discord id, the resolved AniList numeric
    # id and the opt-in date outlived every erasure path the bot had. Both are
    # keyed by user alone, so the guild purge can never reach them either, which
    # made /mydata the only possible home for their deletion.
    (
        "anilist_airing_optins",
        "DELETE FROM anilist_airing_optins WHERE user_id = $1",
    ),
    (
        "anilist_chapter_optins",
        "DELETE FROM anilist_chapter_optins WHERE user_id = $1",
    ),
)


def _records(rows):
    return [dict(row) for row in rows]


def _json_value(value, default):
    """asyncpg returns JSONB as text (no codec is registered on the pool)."""
    if value is None:
        return default
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return default
    return value


async def _write_avatar_tracking(connection, user_id, enabled):
    await connection.execute(
        "INSERT INTO user_settings (user_id, settings) "
        "VALUES ($1, jsonb_build_object($2::text, $3::boolean)) "
        "ON CONFLICT (user_id) DO UPDATE SET settings = "
        "jsonb_set(user_settings.settings, ARRAY[$2::text], "
        "to_jsonb($3::boolean), true)",
        user_id,
        AVATAR_TRACKING_KEY,
        enabled,
    )


async def set_avatar_tracking(pool, user_id, enabled):
    """Persist avatar consent while serialized against in-flight captures."""
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.fetchval(
                "SELECT pg_advisory_xact_lock($1)", user_id
            )
            await _write_avatar_tracking(connection, user_id, bool(enabled))
    settings.invalidate_user(user_id)


_CLAIM_EXPORT_SLOT = """
WITH claimed AS (
    INSERT INTO mydata_export_cooldown AS slot (user_id, last_export_at)
    VALUES ($1, now())
    ON CONFLICT (user_id) DO UPDATE SET last_export_at = now()
    WHERE slot.last_export_at <= now() - $2 * INTERVAL '1 second'
    RETURNING 1
)
SELECT
    EXISTS (SELECT 1 FROM claimed) AS granted,
    COALESCE((
        SELECT LEAST(GREATEST(0, CEIL(EXTRACT(EPOCH FROM
            (prior.last_export_at + $2 * INTERVAL '1 second') - now()
        ))), $2)
        FROM mydata_export_cooldown AS prior
        WHERE prior.user_id = $1
    ), 0)::bigint AS retry_after
"""


async def claim_export_slot(pool, user_id, *, cooldown=EXPORT_COOLDOWN_SECONDS):
    """Consume this user's one export per window; return ``(granted, retry_after)``.

    THE gate, shared by ``?mydata export`` and the dashboard's ``mydata_export``
    action, so neither can be used to work around the other. ``granted`` is True
    only for the caller that actually took the slot; every other caller inside
    the window gets ``(False, seconds_left)`` with ``seconds_left`` rounded UP
    (a caller told to wait N seconds and waiting exactly N is never refused
    again for the same reason).

    ``retry_after`` is BOUNDED by the window at both ends: never negative, never
    more than ``cooldown`` seconds. The upper clamp is not cosmetic - a row
    stamped in the future (a backwards clock adjustment on the database host, a
    restored dump) would otherwise be reported verbatim, and the UI would tell
    somebody to come back in a day for an hourly limit. The lower one is applied
    in Python below: a refusal always reports at least one second, so "wait
    ``retry_after`` and try again" is never the advice "retry immediately", which
    would be refused again.

    ONE statement, so the claim is atomic without a transaction: the
    ``INSERT ... ON CONFLICT DO UPDATE ... WHERE`` is the whole test-and-set, and
    two concurrent claims serialise on the row lock - the loser re-evaluates its
    WHERE against the row the winner just wrote and updates nothing, exactly like
    the queue's own single-flight claim. The ``retry_after`` sub-select reads the
    table from the statement's own snapshot, i.e. the row as it was BEFORE the
    CTE's write, which is precisely the deadline a refused caller must be told
    (and is why it is computed in the same statement rather than in a follow-up
    round trip that a concurrent grant could shift).

    The slot is consumed the moment it is granted and is NEVER released, even if
    the export then fails to build or to deliver. That matches the bucket this
    replaces (discord.py charges its cooldown before the callback runs, so a
    closed-DM failure already burned the hour) and it is the safe direction:
    releasing on failure would let a user with DMs closed re-trigger the most
    expensive job the bot has, over and over.
    """
    row = await pool.fetchrow(_CLAIM_EXPORT_SLOT, user_id, cooldown)
    if row is None:  # defensive: a single-row SELECT always returns one
        return False, int(cooldown)
    if row["granted"]:
        return True, 0
    # Floor a refusal at one second. The sub-select reads the row from the
    # statement's own snapshot, so a caller that loses a race on the very last
    # tick of the window can compute 0 from a row the winner has already moved;
    # reporting "retry in 0s" would send it straight back into a refusal.
    return False, max(1, int(row["retry_after"] or 0))


async def collect_user_export(pool, user_id):
    """Collect exportable personal data without ever reading OAuth ciphertext."""
    preferences = await pool.fetchval(
        "SELECT settings FROM user_settings WHERE user_id = $1", user_id
    )
    if isinstance(preferences, str):
        preferences = json.loads(preferences)
    elif preferences is not None:
        preferences = dict(preferences)

    legacy_profile = await pool.fetchrow(
        "SELECT switch_fc, threeds_fc, battletag, riotid, steamid "
        "FROM profiles WHERE user_id = $1",
        user_id,
    )
    social_profile = await pool.fetchrow(
        "SELECT bio, pronouns, accent, custom_fields, gaming_ids, "
        "created_at, updated_at FROM user_profiles WHERE user_id = $1",
        user_id,
    )
    profile_visibility = await pool.fetch(
        "SELECT field, level FROM profile_visibility "
        "WHERE user_id = $1 ORDER BY field",
        user_id,
    )
    # Handles are public by nature (a username, a SteamID64) and the payload is
    # the display cache the profile card draws, so both belong in the archive.
    # No credential can appear here: none is stored in this table by design
    # (see schema.sql), which is why - unlike anilist_tokens above - the whole
    # row is selected rather than a redacted projection.
    profile_connections = await pool.fetch(
        "SELECT connector, external_id, display_name, linked_at, "
        "last_refresh, payload FROM profile_connections "
        "WHERE user_id = $1 ORDER BY connector",
        user_id,
    )
    token = await pool.fetchrow(
        "SELECT expires FROM anilist_tokens WHERE user_id = $1", user_id
    )
    airing = await pool.fetchrow(
        "SELECT anilist_user_id, enabled, created_at "
        "FROM anilist_airing_optins WHERE user_id = $1",
        user_id,
    )
    chapters = await pool.fetchrow(
        "SELECT anilist_user_id, enabled, created_at "
        "FROM anilist_chapter_optins WHERE user_id = $1",
        user_id,
    )
    afk = await pool.fetchrow(
        "SELECT message, since FROM afk WHERE user_id = $1", user_id
    )
    # The export limiter's own row (see claim_export_slot). One timestamp, but it
    # is stored under this user's id, so it is theirs and it ships - the
    # structural guard in tests/tools/test_privacy.py holds every user-scoped
    # table to that rule precisely so a new one cannot be quietly left out.
    export_slot = await pool.fetchrow(
        "SELECT last_export_at FROM mydata_export_cooldown WHERE user_id = $1",
        user_id,
    )
    dashboard_logout = await pool.fetchrow(
        "SELECT valid_after FROM dashboard_logouts WHERE user_id = $1", user_id
    )
    # The top.gg vote ledger: every column that is a fact ABOUT this user, and
    # none of it is a credential. Absent row = never voted, stated as null below
    # rather than as an invented zero.
    # ``caught_up`` is deliberately left out and is the one column that is not
    # theirs: it records HOW WE LEARNED of the vote (a missed webhook that the
    # catch-up poll reconciled, versus a webhook that arrived), which is our own
    # delivery bookkeeping and tells the member nothing about their own
    # behaviour. Everything they did - when they last voted, the streak, the
    # lifetime count, the boost they are holding - is here.
    votes = await pool.fetchrow(
        "SELECT last_vote_at, streak, total_votes, boost_expires_at "
        "FROM topgg_votes WHERE user_id = $1",
        user_id,
    )
    # The dashboard -> bot queue, USER-scoped rows ONLY (WHERE user_id, never
    # WHERE id): "you asked for this, at this time, and here is how it ended".
    # Guild-scoped rows of the same table belong to the guild, are gated by
    # manage-guild, and go after 30 days or with it (tools/retention); PRIVACY.md
    # says they are not in this export, and the predicate cannot reach them (a
    # guild row carries user_id NULL). ``payload`` is deliberately not selected:
    # it is written by the dashboard, is empty for every user kind today, and
    # would be the one field able to carry something that is not this user's.
    dashboard_requests = await pool.fetch(
        "SELECT id, kind, status, result, requested_by, created_at, updated_at "
        "FROM dashboard_actions WHERE user_id = $1 ORDER BY id",
        user_id,
    )
    # The dashboard's configuration journal, reduced to THIS actor's own entries
    # (WHERE actor_user_id, never a guild-wide read): which server, which
    # section, what verb, when. A COURTESY, not an obligation, and the same call
    # made for `moderation_cases_as_moderator` below - the rows are the SERVER's
    # audit trail, not the admin's personal data, so what ships is the requester's
    # own action facts and nothing else. Another actor's lines in the same guild
    # are none of their business and the predicate cannot reach them.
    # `actor_user_id` is deliberately not selected: it is $1 by construction, so
    # repeating it would only add noise. The row is guild-scoped (guild_id NOT
    # NULL), which is why it dies with the guild
    # (retention.GUILD_DELETE_QUERIES) and appears on NO user erasure list: a
    # departing admin exports their trail, they do not erase it.
    dashboard_audit = await pool.fetch(
        "SELECT guild_id, section, action, detail, created_at "
        "FROM dashboard_audit WHERE actor_user_id = $1 ORDER BY id",
        user_id,
    )
    # The saved-track rows. `encoded` is the Lavalink blob the row is replayed
    # from - stated by existence, never carried, on the same reasoning as the
    # rank-card background below: it is a derivative the bot cached of a track
    # the user does not own and cannot use outside a Lavalink node, and it is
    # long enough to bloat the archive for no reader. `identifier`, `uri` and
    # the metadata already say WHICH track it is, which is the user's fact.
    favorites = await pool.fetch(
        "SELECT identifier, title, author, uri, source_name, "
        "encoded IS NOT NULL AS has_encoded, added_at "
        "FROM music_favorites WHERE user_id = $1 ORDER BY added_at",
        user_id,
    )
    # The personal /rank card style. The BLOB is deliberately not selected (see
    # EXPORT_VERSION's v7 note): its size and its existence are stated instead,
    # so the archive describes the row completely without carrying a derivative
    # of a file its owner uploaded and still holds.
    rank_card = await pool.fetchrow(
        "SELECT accent, background IS NOT NULL AS has_background, "
        "octet_length(background) AS background_bytes, updated_at "
        "FROM user_rank_cards WHERE user_id = $1",
        user_id,
    )
    levels = await pool.fetch(
        "SELECT guild_id, xp FROM levels WHERE user_id = $1 ORDER BY guild_id",
        user_id,
    )
    periods = await pool.fetch(
        "SELECT guild_id, period_key, xp FROM xp_period "
        "WHERE user_id = $1 ORDER BY guild_id, period_key",
        user_id,
    )
    # The monthly season podiums this user placed on. THE permanent leveling
    # record: `levels` and `xp_period` are running totals that get overwritten
    # (and pruned), while a podium row is written once when a month closes and
    # is never touched again - it is the "monthly season results per server"
    # PRIVACY.md promises, and nothing surfaced it to its owner before v10.
    # Guild-scoped by construction, so it dies with the guild
    # (retention.GUILD_DELETE_QUERIES) and is on no user erasure list; the
    # export is what makes it visible while it lives. `rank` is quoted because
    # it reads as a window function otherwise.
    podiums = await pool.fetch(
        'SELECT guild_id, period_key, "rank", xp, snapshot_at '
        "FROM season_podiums WHERE user_id = $1 "
        "ORDER BY guild_id, period_key",
        user_id,
    )
    warns = await pool.fetch(
        "SELECT guild_id, warns_count FROM warns "
        "WHERE user_id = $1 ORDER BY guild_id",
        user_id,
    )
    cases = await pool.fetch(
        "SELECT guild_id, case_number, action, reason, expires, created_at "
        "FROM cases WHERE user_id = $1 ORDER BY created_at",
        user_id,
    )
    # Cases this user filed AS A MODERATOR: their own ACTION facts only - which
    # server, which case number, what they did, when. The target's user id, the
    # free-text reason and the sanction's expiry are deliberately not selected:
    # all three are about the person who was moderated, not about the requester,
    # and an export must not be a way to walk out of a staff team holding a list
    # of who you sanctioned and what you wrote about them. Exactly the call made
    # for `closed_by` on tickets below, and the mirror image of the target-side
    # projection just above, which carries the reason (it is about the requester)
    # but never the moderator id (that is the server's record). Each side gets
    # its own half; neither gets the other party's.
    moderated_cases = await pool.fetch(
        "SELECT guild_id, case_number, action, created_at FROM cases "
        "WHERE moderator_id = $1 ORDER BY created_at",
        user_id,
    )
    # Support tickets this user OPENED, metadata only. There is no content to
    # export - the conversation was a Discord thread and nothing of it was ever
    # stored (see schema.sql) - so this is the ids, the timestamps and the
    # status. `closed_by` is deliberately not selected: like the moderator id on
    # `cases` above, who acted on the ticket is the server's record, not this
    # user's.
    tickets = await pool.fetch(
        "SELECT guild_id, ticket_number, thread_id, status, opened_at, "
        "closed_at, rating, rating_comment, rated_at "
        "FROM tickets WHERE opener_id = $1 ORDER BY opened_at",
        user_id,
    )
    announcements = await pool.fetch(
        "SELECT * FROM scheduled_announcements WHERE author_id = $1 ORDER BY id",
        user_id,
    )
    suggestions = await pool.fetch(
        "SELECT guild_id, number, channel_id, message_id, thread_id, title, details, "
        "status, status_reason, created_at, updated_at "
        "FROM suggestions WHERE author_id = $1 ORDER BY id",
        user_id,
    )
    suggestion_votes = await pool.fetch(
        "SELECT s.guild_id, s.number, v.value FROM suggestion_votes v "
        "JOIN suggestions s ON s.id = v.suggestion_id "
        "WHERE v.user_id = $1 ORDER BY s.guild_id, s.number",
        user_id,
    )
    birthdays = await pool.fetch(
        "SELECT guild_id, month, day, created_at FROM birthdays "
        "WHERE user_id = $1 ORDER BY guild_id",
        user_id,
    )
    birthday_celebrations = await pool.fetch(
        "SELECT guild_id, day FROM birthday_celebrations WHERE user_id = $1 ORDER BY guild_id",
        user_id,
    )
    temp_roles = await pool.fetch(
        "SELECT guild_id, role_id, expires_at FROM temp_roles "
        "WHERE user_id = $1 ORDER BY expires_at",
        user_id,
    )
    room_prefs = await pool.fetch(
        "SELECT guild_id, hub_channel_id, name, user_limit, locked, hidden, updated_at "
        "FROM room_prefs WHERE user_id = $1 ORDER BY guild_id, hub_channel_id",
        user_id,
    )
    room_prefs_off = await pool.fetch(
        "SELECT guild_id FROM room_prefs_off WHERE user_id = $1 ORDER BY guild_id",
        user_id,
    )
    reminders = await pool.fetch(
        "SELECT id, expires, created, extra FROM timers "
        "WHERE event = 'reminder' "
        "AND extra->>'author_id' = ($1::bigint)::text "
        "ORDER BY created",
        user_id,
    )
    pending_actions = await pool.fetch(
        "SELECT event, expires, created, extra FROM timers "
        "WHERE event <> 'reminder' "
        "AND extra->>'user_id' = ($1::bigint)::text "
        "ORDER BY created",
        user_id,
    )
    muted = await pool.fetch(
        "SELECT mguild_id AS guild_id FROM mutedmembers "
        "WHERE member_id = $1 ORDER BY mguild_id",
        user_id,
    )
    # Tickets this user took or closed AS STAFF: their own half, as for the cases above.
    # Never who opened the ticket, the rating or the comment.
    tickets_handled = await pool.fetch(
        "SELECT guild_id, ticket_number, claimed_by IS NOT DISTINCT FROM $1 AS claimed, "
        "closed_by IS NOT DISTINCT FROM $1 AS closed, "
        "CASE WHEN closed_by = $1 THEN closed_at END AS closed_at "
        "FROM tickets WHERE claimed_by = $1 OR closed_by = $1 "
        "ORDER BY guild_id, ticket_number",
        user_id,
    )
    twitch_watch_lists = await pool.fetch(
        "SELECT guild_id, channel_id FROM twitch_alert "
        "WHERE user_id = $1 ORDER BY guild_id, channel_id",
        user_id,
    )
    # Not the AniList account that is followed: it may be somebody else's.
    follows_added = await pool.fetch(
        "SELECT guild_id, channel_id, added_at FROM anilist_follows "
        "WHERE added_by = $1 ORDER BY added_at",
        user_id,
    )
    titles_added = await pool.fetch(
        "SELECT guild_id, channel_id, media_id, media_type, title, created_at "
        "FROM anilist_channel_subs WHERE added_by = $1 ORDER BY created_at",
        user_id,
    )
    playlists = await pool.fetch(
        "SELECT guild_id, name, track_count, total_ms, created_at "
        "FROM guild_playlists WHERE creator_id = $1 ORDER BY created_at",
        user_id,
    )
    custom_commands = await pool.fetch(
        "SELECT guild_id, name, response, uses, created_at "
        "FROM custom_commands "
        "WHERE created_by = $1 ORDER BY created_at",
        user_id,
    )
    # The bot-wide blacklist. One BOOLEAN, and the row is the whole of it: the
    # table has a single column (member_id), so "there is a row" is the entire
    # fact and there is nothing else to select. Keyed by user with no guild
    # anywhere, so the guild purge cannot reach it and this export is the only
    # thing that can state it. It is stated rather than hidden because the
    # person was already told directly when it happened; it is not erasable
    # here, and the note above USER_DELETE_QUERIES says why.
    blocked = await pool.fetchrow(
        "SELECT member_id FROM blbot WHERE member_id = $1", user_id
    )
    avatar_rows = await pool.fetch(
        "SELECT id, guild_id, kind, ref, image_format, changed_at, avatar "
        "FROM avatar_history WHERE user_id = $1 "
        "ORDER BY changed_at, id",
        user_id,
    )
    # This user's OWN Pack Confort rows (tools/premium.py): which SKU, Discord's
    # entitlement type, deleted/consumed, the validity window, and when it was
    # last confirmed with Discord. WHERE user_id only - a Yasuho+ row belongs to
    # a GUILD (an admin's purchase on behalf of everyone there), not to any one
    # member, and carries user_id NULL, so the predicate cannot reach it.
    premium_entitlements = await pool.fetch(
        "SELECT sku_id, entitlement_type, deleted, consumed, starts_at, "
        "ends_at, last_synced_at FROM premium_entitlements "
        "WHERE user_id = $1 ORDER BY entitlement_id",
        user_id,
    )
    # This user's OWN owner-gifted rows (tools/premium.py): which product, the
    # reason text, who granted it and when, the validity window, and who
    # revoked it and when (both NULL for a still-active or permanent grant).
    # WHERE user_id only - a gifted Yasuho+ row belongs to a GUILD, not to any
    # one member, and carries user_id NULL. `granted_by`/`revoked_by` are the
    # OWNER's id, not this user's - stated anyway, since the user is entitled
    # to know who acted on their own account, same as `moderation_cases_as_
    # target` states the acting moderator's id.
    premium_grants = await pool.fetch(
        "SELECT product, reason, granted_by, granted_at, expires_at, "
        "revoked_at, revoked_by FROM premium_grants "
        "WHERE user_id = $1 ORDER BY id",
        user_id,
    )
    # This user's OWN limit-reached upsell throttle rows (tools/premium_upsell.py):
    # which limit key, and when they were last shown the "a higher tier would
    # help" line for it - plus the `*` row, which just means "the last time
    # they opened /premium". Entirely internal pacing state, never anything the
    # user typed or that identifies anything about a limit itself.
    premium_upsells = await pool.fetch(
        "SELECT limit_key, shown_at FROM premium_upsells "
        "WHERE user_id = $1 ORDER BY limit_key",
        user_id,
    )

    if social_profile is not None:
        social_profile = dict(social_profile)
        social_profile["custom_fields"] = _json_value(
            social_profile.get("custom_fields"), []
        )
        social_profile["gaming_ids"] = _json_value(
            social_profile.get("gaming_ids"), {}
        )

    connections = []
    for row in profile_connections:
        connection = dict(row)
        # asyncpg hands JSONB back as text, so decode it: the archive must hold
        # the cache as an object, not a quoted blob nobody can read.
        connection["payload"] = _json_value(connection.get("payload"), {})
        connections.append(connection)

    data = {
        "export_version": EXPORT_VERSION,
        "generated_at": datetime.datetime.now(datetime.timezone.utc),
        "user_id": user_id,
        "preferences": preferences or {},
        "profile": social_profile,
        # Absent row = private, so a field missing here is one the user never
        # published. The export states the rows, not the defaults.
        "profile_visibility": _records(profile_visibility),
        "profile_connections": connections,
        "legacy_profile": dict(legacy_profile) if legacy_profile else None,
        "anilist": {
            # Deliberately report linkage/expiry without selecting the encrypted
            # token. Neither ciphertext nor plaintext can enter the archive.
            "linked": token is not None,
            "token_expires": token["expires"] if token else None,
            "airing_notifications": dict(airing) if airing else None,
            "chapter_notifications": dict(chapters) if chapters else None,
        },
        "afk": dict(afk) if afk else None,
        "data_export_requests": dict(export_slot) if export_slot else None,
        "dashboard_logout": dict(dashboard_logout) if dashboard_logout else None,
        "topgg_votes": dict(votes) if votes else None,
        # asyncpg hands JSONB back as text (no codec on the pool), so ``result``
        # is decoded rather than embedded as a quoted blob.
        "dashboard_requests": [
            {**dict(row), "result": _json_value(row["result"], None)}
            for row in dashboard_requests
        ],
        "dashboard_audit": _records(dashboard_audit),
        # Absent row = never customised, stated as null rather than as invented
        # defaults (the same discipline as `afk` and `topgg_votes` above).
        "rank_card": dict(rank_card) if rank_card else None,
        "music_favorites": _records(favorites),
        "levels": _records(levels),
        "period_xp": _records(periods),
        "season_podiums": _records(podiums),
        # A fact, not a row: the table holds nothing but the id, so there is
        # nothing to state except whether it is there.
        "bot_access": {"blacklisted": blocked is not None},
        "warnings": _records(warns),
        "moderation_cases_as_target": _records(cases),
        "moderation_cases_as_moderator": _records(moderated_cases),
        "tickets_opened": _records(tickets),
        "tickets_handled": _records(tickets_handled),
        "muted_in_servers": _records(muted),
        "twitch_watch_lists": _records(twitch_watch_lists),
        "anilist_feed_follows_added": _records(follows_added),
        "anilist_feed_titles_added": _records(titles_added),
        "scheduled_announcements": [
            {**dict(row), "embed": _json_value(row["embed"], None)}
            for row in announcements
        ],
        "suggestions_authored": _records(suggestions),
        "suggestion_votes_cast": _records(suggestion_votes),
        "birthdays_shared": _records(birthdays),
        "birthday_celebrations": _records(birthday_celebrations),
        "temp_roles_held": _records(temp_roles),
        "room_prefs_saved": _records(room_prefs),
        "room_prefs_opted_out": _records(room_prefs_off),
        "pending_reminders": _records(reminders),
        "pending_actions": [
            {**dict(row), "extra": _json_value(row["extra"], {})} for row in pending_actions
        ],
        "guild_playlists_created": _records(playlists),
        "custom_commands_created": _records(custom_commands),
        "premium_entitlements": _records(premium_entitlements),
        "premium_grants": _records(premium_grants),
        "premium_upsells": _records(premium_upsells),
    }
    return data, avatar_rows


def _json_default(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    raise TypeError(f"unsupported export value: {type(value).__name__}")


def _avatar_filename(row):
    changed = row["changed_at"]
    stamp = (
        changed.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        if changed is not None
        else "unknown"
    )
    scope = (
        f"guild-{row['guild_id']}"
        if row["guild_id"] is not None
        else "global"
    )
    extension = "webp" if row["image_format"] == "webp" else "png"
    return (
        f"avatars/{row['kind']}/{scope}/"
        f"{stamp}-{row['id']}.{extension}"
    )


def build_export_archives(
    data,
    avatar_rows,
    *,
    target_bytes=EXPORT_ARCHIVE_TARGET_BYTES,
):
    """Build bounded ZIP parts containing JSON metadata and every avatar blob."""
    avatars = []
    groups = [[]]
    current_bytes = 0

    for row in avatar_rows:
        raw = bytes(row["avatar"])
        filename = _avatar_filename(row)
        avatars.append(
            {
                "id": row["id"],
                "guild_id": row["guild_id"],
                "kind": row["kind"],
                "ref": row["ref"],
                "image_format": row["image_format"],
                "changed_at": row["changed_at"],
                "filename": filename,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
            }
        )
        if groups[-1] and current_bytes + len(raw) > target_bytes:
            groups.append([])
            current_bytes = 0
        groups[-1].append((filename, raw))
        current_bytes += len(raw)

    manifest = dict(data)
    manifest["avatar_history"] = avatars
    manifest_json = json.dumps(
        manifest,
        ensure_ascii=False,
        indent=2,
        default=_json_default,
    ).encode("utf-8")

    archives = []
    total_parts = len(groups)
    for index, files in enumerate(groups, start=1):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", allowZip64=True) as archive:
            if index == 1:
                archive.writestr(
                    "data.json",
                    manifest_json,
                    compress_type=zipfile.ZIP_DEFLATED,
                )
            else:
                archive.writestr(
                    "part.json",
                    json.dumps(
                        {
                            "user_id": data["user_id"],
                            "part": index,
                            "parts": total_parts,
                        },
                        indent=2,
                    ),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
            for filename, raw in files:
                # PNG and WebP are already compressed. Storing them avoids
                # wasting CPU for effectively no size reduction.
                archive.writestr(
                    filename, raw, compress_type=zipfile.ZIP_STORED
                )
        output.seek(0)
        archives.append((f"yasuho-data-{index}-of-{total_parts}.zip", output))
    return archives


async def _delete_tables(pool, user_id, queries):
    """Run one erasure list in ONE transaction; return per-table row counts.

    Every table in the list dies together or none does, so a half-forgotten user
    (say the profile fields gone but the visibility rows, or a linked Steam
    handle, left behind) cannot exist.
    """
    counts = {}
    async with pool.acquire() as connection:
        async with connection.transaction():
            for table, query in queries:
                status = await connection.execute(query, user_id)
                counts[table] = affected_rows(status)
    return counts


async def delete_user_profile(pool, user_id):
    """Erase a user's whole PROFILE in one transaction; per-table counts.

    :data:`PROFILE_DELETE_QUERIES` only - the data the user typed in and can
    type again. This is what `/profile clear` runs, and that command asks for no
    confirmation, so the list it reaches must never grow to hold something its
    owner cannot recreate.

    Nothing here needs an in-memory invalidation afterwards: no cog caches a
    value read from these tables. Contrast :func:`delete_user_data`, whose caller
    must drop real cached values.
    """
    return await _delete_tables(pool, user_id, PROFILE_DELETE_QUERIES)


async def delete_anilist_token(pool, user_id):
    """Unlink an AniList account: drop the token row, return how many died.

    The VOLUNTARY verb (`?anilist logout`) for the row `?mydata deleteprofile`
    also erases, running the same :data:`ANILIST_TOKEN_DELETE` statement so the
    two can never come to mean different things.

    Nothing needs invalidating in memory afterwards: every reader of the token
    re-reads this table on each use (cogs/anilist/base._token_status), so the
    unlink takes effect on the very next command rather than at some cache TTL.
    """
    return affected_rows(await pool.execute(ANILIST_TOKEN_DELETE, user_id))


async def delete_user_data(pool, user_id):
    """Erase everything /mydata promises, in one transaction; per-table counts.

    :data:`USER_DELETE_QUERIES`: the profile, plus the user-scoped records that
    are not profile data (today, the top.gg vote ledger, the personal rank card,
    the AniList OAuth token and the two AniList/MangaDex notification opt-ins).
    The wider, one-way verb, and the reason it is a separate function is that its
    only caller sits behind a confirmation button that names what is about to be
    destroyed.

    In-memory twins of the deleted rows (the presence opt-in set, the live XP
    boost) are dropped by that caller, right after this returns. The rank card
    needs no such hook, and that is a property of its cache rather than an
    oversight: Leveling keeps a self-healing "does this member have a row?" HINT
    and never a value, so a stale hint costs one lookup that finds nothing,
    renders the guild card correctly and corrects itself (see
    cogs/community/leveling/rank_card_user.py).

    The AniList rows need no hook either, for the same kind of reason: the token
    is re-read from the table on every use, and both pollers select the opt-in
    rows themselves each tick, so a deleted user simply stops being fanned out
    to. The one residue is the per-process viewer-id map in
    cogs/anilist/schedule.py, which can still answer "this Discord user is that
    AniList user" for up to its one-hour TTL; it is never a delivery path (the
    pollers read the table), it holds no credential, and it dies with the TTL.
    """
    return await _delete_tables(pool, user_id, USER_DELETE_QUERIES)


async def delete_user_avatar_history(pool, user_id):
    """Delete every avatar row and atomically disable future capture."""
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.fetchval(
                "SELECT pg_advisory_xact_lock($1)", user_id
            )
            await _write_avatar_tracking(connection, user_id, False)
            row = await connection.fetchrow(
                "WITH deleted AS ("
                "DELETE FROM avatar_history WHERE user_id = $1 "
                "RETURNING octet_length(avatar) AS bytes"
                ") SELECT COUNT(*)::integer AS deleted_count, "
                "COALESCE(SUM(bytes), 0)::bigint AS deleted_bytes FROM deleted",
                user_id,
            )
    settings.invalidate_user(user_id)
    return int(row["deleted_count"]), int(row["deleted_bytes"])


async def store_avatar_if_tracking(
    pool,
    *,
    user_id,
    guild_id,
    kind,
    ref,
    avatar,
    history_limit,
):
    """Atomically recheck consent, store one image and enforce its series cap.

    The same per-user transaction lock is used by deletion. An in-flight
    capture therefore either commits before deletion and is removed by it, or
    observes the opt-out after deletion and stores nothing.
    """
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.fetchval(
                "SELECT pg_advisory_xact_lock($1)", user_id
            )
            enabled = await connection.fetchval(
                "SELECT COALESCE(("
                "SELECT (settings->>$2)::boolean FROM user_settings "
                "WHERE user_id = $1"
                "), TRUE)",
                user_id,
                AVATAR_TRACKING_KEY,
            )
            if not enabled:
                return False
            await connection.execute(
                "INSERT INTO avatar_history("
                "user_id, guild_id, kind, ref, avatar, image_format"
                ") VALUES($1, $2, $3, $4, $5, 'webp')",
                user_id,
                guild_id,
                kind,
                ref,
                avatar,
            )
            await connection.execute(
                "DELETE FROM avatar_history "
                "WHERE user_id = $1 AND kind = $2 "
                "AND guild_id IS NOT DISTINCT FROM $3 "
                "AND id NOT IN ("
                "SELECT id FROM avatar_history "
                "WHERE user_id = $1 AND kind = $2 "
                "AND guild_id IS NOT DISTINCT FROM $3 "
                "ORDER BY changed_at DESC, id DESC LIMIT $4)",
                user_id,
                kind,
                guild_id,
                history_limit,
            )
    return True
