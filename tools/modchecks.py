"""Shared moderation authorization checks (role hierarchy / self / owner).

discord.py's has_permissions only proves the INVOKER holds a permission, not
that the target is actually actionable. This stops a moderator from punishing
themselves, the guild owner, or anyone whose top role is equal to or above their
own (unless they own the guild), and flags when the bot itself is not high enough
to act. Returning a user-facing reason (or None) keeps the call sites a two-liner.

MEMBER RESOLUTION IS PART OF THE CHECK. Yasuho runs with
``chunk_guilds_at_startup=False`` (core.py), so ``guild.get_member`` is a SPARSE
cache: a miss means "unknown", NOT "not in this server". Deciding on a miss is
therefore a fail-OPEN bug - the guard would wave through exactly the staff member
nobody has spoken to recently. Anything holding a bare ``User``/``Object`` (a
``discord.User`` annotation, a massban id) must resolve the target first with
:func:`hierarchy_error_resolved` (one target) or :func:`resolve_guild_members`
(a lot), and an unresolvable target is REFUSED.
"""

from __future__ import annotations

import logging

import discord

from tools import permission_names
from tools.i18n import _

log = logging.getLogger(__name__)

# query_members is a gateway op (REQUEST_GUILD_MEMBERS) capped at 100 ids per
# request by Discord; discord.py clamps ``limit`` to 100 as well.
MEMBER_QUERY_CHUNK = 100

# The longest moderation reason accepted. The case embed shows the reason in a
# field Discord caps at 1024 characters, and the case is written BEFORE that
# embed is sent - so the bound is checked up front, before any action.
MAX_REASON_LENGTH = 1000

# How long a refusal stays in the channel, in seconds: the time to read it on a phone
# and to fix what it says.
REFUSAL_SECONDS = 60


def reason_error(reason):
    """A user-facing refusal when ``reason`` is over the cap, else None."""

    if reason is not None and len(reason) > MAX_REASON_LENGTH:
        return _(
            "That reason is too long - keep it to {limit} characters or fewer."
        ).format(limit=MAX_REASON_LENGTH)
    return None


def _unverifiable_error():
    """The fail-closed reason used when a target's rank cannot be established."""

    return _(
        "I couldn't check that user's rank in this server right now, so I "
        "won't act on them. Try again in a moment."
    )


def hierarchy_error_with_member(ctx, target, member, *, check_bot=True):
    """The hierarchy check with the target's Member ALREADY resolved.

    ``member`` is the target's :class:`discord.Member` in this guild, or None
    when the target has been PROVEN absent from it (a hackban by id). Never pass
    a plain ``guild.get_member`` miss as None - see the module docstring: that is
    the fail-open hole this split exists to close. Callers that legitimately hold
    a resolved Member (a ``discord.Member`` annotation, whose converter already
    did the lookup) can go through :func:`hierarchy_error` instead.

    ``check_bot=False`` drops the bot-outranks-target half, for actions that
    never touch the member through Discord (removing a warn is a database
    write): the bot's own rank is irrelevant there, and requiring it would
    stop even the owner from clearing the warns of someone above the bot.
    """
    author = ctx.author
    guild = ctx.guild

    if target.id == author.id:
        return _("You can't do that to yourself.")

    if member is None:
        return None  # proven not in the guild: no hierarchy to compare

    if member.id == guild.owner_id:
        return _("You can't action the server owner.")

    # The invoker must outrank the target, unless they own the guild.
    if author.id != guild.owner_id and member.top_role >= author.top_role:
        return _("You can't action someone whose role is equal to or above yours.")

    # The bot must also outrank the target to act on them.
    if check_bot and member.top_role >= guild.me.top_role:
        return _("My highest role isn't above that member, so I can't act on them.")

    return None


def hierarchy_error(ctx, target, *, check_bot=True):
    """Return a reason string if ctx.author may not action target, else None.

    CACHE-ONLY: safe when ``target`` is already a :class:`discord.Member` (the
    ``discord.Member`` converter resolved it, so there is nothing left to miss).
    For a bare User or Object use :func:`hierarchy_error_resolved` - on this bot
    a cache miss does not mean the target is absent from the guild.
    """
    member = (
        target
        if isinstance(target, discord.Member)
        else ctx.guild.get_member(target.id)
    )
    return hierarchy_error_with_member(ctx, target, member, check_bot=check_bot)


def voice_source_error(ctx, member):
    """A refusal when ctx.author lacks Move Members where ``member`` sits now.

    The commands are gated on the guild-level permission (they run from a text
    channel), but the bot moves with its OWN permission, so a moderator denied
    Move Members on - or hidden from - one voice channel could still pull
    people out of it. ``permissions_for`` already clears every channel
    permission when View Channel is denied, so one flag covers both. A member
    not in voice has no channel to protect. The reply never names the channel:
    it may be one the invoker cannot see.
    """
    voice = member.voice
    channel = voice.channel if voice is not None else None
    if channel is None or channel.permissions_for(ctx.author).move_members:
        return None
    return _("You can't move members out of the voice channel they are in.")


async def hierarchy_error_resolved(ctx, target, *, check_bot=True):
    """:func:`hierarchy_error`, resolving an uncached target before deciding.

    Used by the single-target punishments annotated ``discord.User``
    (ban/kick/tempban): their converter happily yields a User for someone who IS
    in the guild but is simply not cached, and the old cache-only check then
    returned None - letting a moderator ban or kick staff ranked above them.

    Cost: at most ONE ``GET /guilds/{id}/members/{user}`` per invocation, and
    only on a cache miss. ``NotFound`` is the one negative answer we trust (the
    target really is not in the guild, so a hackban by id stays legal); every
    other failure - Forbidden, 5xx, timeout - leaves the rank UNKNOWN and is
    refused, because "I could not check" must never read as "go ahead".
    """
    guild = ctx.guild

    if isinstance(target, discord.Member):
        return hierarchy_error_with_member(ctx, target, target, check_bot=check_bot)

    cached = guild.get_member(target.id)
    if cached is not None:
        return hierarchy_error_with_member(ctx, target, cached, check_bot=check_bot)

    try:
        member = await guild.fetch_member(target.id)
    except discord.NotFound:
        member = None  # proven absent from the guild
    except Exception:
        log.warning(
            "Could not resolve member %s in guild %s for a hierarchy check",
            target.id,
            getattr(guild, "id", None),
            exc_info=True,
        )
        return _unverifiable_error()

    return hierarchy_error_with_member(ctx, target, member, check_bot=check_bot)


async def resolve_guild_members(guild, user_ids):
    """Resolve many ids at once for a bulk hierarchy decision.

    Returns ``(found, unresolved)``: ``found`` maps id -> Member for the ids that
    ARE in the guild, ``unresolved`` is the set of ids whose membership could not
    be established. An id in neither is proven absent (a legitimate hackban).

    Cost: cache hits are free; the misses go out as ``query_members``, a GATEWAY
    request (REQUEST_GUILD_MEMBERS) batched :data:`MEMBER_QUERY_CHUNK` ids at a
    time. A worst-case massban of 200 uncached ids is therefore TWO gateway
    round-trips, not 200 REST calls - which is why the bulk path does not reuse
    :func:`hierarchy_error_resolved`'s per-target ``fetch_member``. Results are
    NOT cached (``cache=False``): a raid-cleanup lot must not grow the member
    cache of every guild it touches. A chunk that raises (timeout, closed socket)
    marks its whole chunk unresolved, so the caller fails closed on it.
    """
    found = {}
    missing = []
    for uid in dict.fromkeys(user_ids):  # de-duplicated, order preserved
        member = guild.get_member(uid)
        if member is not None:
            found[uid] = member
        else:
            missing.append(uid)

    unresolved = set()
    for start in range(0, len(missing), MEMBER_QUERY_CHUNK):
        chunk = missing[start : start + MEMBER_QUERY_CHUNK]
        try:
            members = await guild.query_members(
                user_ids=chunk, limit=MEMBER_QUERY_CHUNK, cache=False
            )
        except Exception:
            log.warning(
                "Member query failed for %d id(s) in guild %s; treating them as "
                "unresolved",
                len(chunk),
                getattr(guild, "id", None),
                exc_info=True,
            )
            unresolved.update(chunk)
            continue
        for member in members:
            found[member.id] = member

    return found, unresolved


def bot_can_assign_role(role, guild):
    """Whether Yasuho could actually add/remove ``role`` in ``guild`` right now.

    Not @everyone, not managed by an integration, strictly below the bot's top
    role, and with Manage Roles: a change Discord would refuse is not tried, every
    refusal counts towards a limit that is for the whole bot. It is the same
    hierarchy shape :func:`role_hierarchy_error` checks for a human invoker, but
    asked purely about the BOT: before a role she gives on her own, and before one
    is published for members to take. Shared home for a check that started life duplicated in
    cogs/community/leveling/level_rewards.py (level rewards) and cogs/community/leveling/seasons.py
    (the season champion role) - both import it from here now.
    """
    me = guild.me
    return (
        me is not None
        and not role.is_default()
        and not role.managed
        and role < me.top_role
        and me.guild_permissions.manage_roles
    )


def bot_can_punish(guild, member, permission):
    """Whether Discord would let Yasuho time ``member`` out or kick them."""
    return (
        getattr(guild.me.guild_permissions, permission)
        and member.id != guild.owner_id
        and member.top_role < guild.me.top_role
    )


def may_ping(_guild, role, member):
    """Whether ``member`` could ping ``role`` by hand."""
    return not role.is_default() and (
        role.mentionable or member.guild_permissions.mention_everyone
    )


def role_pingable(guild, role, member):
    """Whether ``member`` may have Yasuho ping ``role``, and she can."""
    me = guild.me
    return may_ping(guild, role, member) and (
        role.mentionable or (me is not None and me.guild_permissions.mention_everyone)
    )


# The commands a person uses on their own data: PRIVACY.md promises them to everybody.
OWN_DATA_COMMAND = "mydata"


async def is_ignored(client, user):
    """Whether Yasuho answers nothing to ``user``: on her own blacklist, and not her owner."""
    return user.id in getattr(client, "blacklist", ()) and not await client.is_owner(user)


def role_hierarchy_error_for(author, guild, role):
    """Return a reason string if ``author`` may not manage ``role``, else None.

    The member/guild-shaped core of :func:`role_hierarchy_error`, split out so
    the component surfaces (a modal submit, a builder select) can run the exact
    same check: they only ever hold an ``Interaction`` (``interaction.user``),
    never a ``commands.Context``, and duplicating the comparison per builder is
    how the self-role builders ended up with no configurer guard at all.

    Only the guild owner skips the author-vs-role comparison, exactly as in
    Discord and in :func:`hierarchy_error_with_member`: an Administrator still
    cannot hand out a role at or above their own top role, or the bot would
    let them climb past the other admins.
    """
    if author.id != guild.owner_id and role >= author.top_role:
        return _("You can't manage a role that is equal to or above your highest role.")

    if role >= guild.me.top_role:
        return _("My highest role isn't above that role, so I can't manage it.")

    return None


def role_hierarchy_error(ctx, role):
    """Return a reason string if ctx.author may not manage ``role``, else None.

    The role-management commands (addrole/removerole) are gated only by
    ``manage_roles``, which does not prove the invoker outranks the role they
    are handing out. This mirrors :func:`hierarchy_error` for roles: the guild
    owner may touch any role, but everyone else (Administrators included) must
    sit strictly above it, and the bot must outrank it too or the edit just
    fails with a confusing silent Forbidden.
    """
    return role_hierarchy_error_for(ctx.author, ctx.guild, role)


def permission_error(member, permission):
    """Why ``member`` may not go on without ``permission`` on the server, or None."""
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and getattr(perms, permission):
        return None
    return _("You need the {permission} permission on this server to do that.").format(
        permission=permission_names.name(permission)
    )


def self_assignable_role_error(author, guild, role):
    """Return a reason string if ``role`` may not be PUBLISHED as self-assignable.

    The self-role surfaces (reaction roles, button panels, role menus) ask a
    strictly bigger question than addrole does: the configurer must outrank the
    role (:func:`role_hierarchy_error_for`) AND Yasuho must be able to hand it
    out at all (:func:`bot_can_assign_role`). Position alone is not enough here
    - @everyone sits below everyone and an integration-managed role (a Nitro
    booster role, another bot's own role) can sit below both parties, yet
    neither can ever be granted: publishing one yields a button/emoji/option
    whose grant 403s forever, and the failure is swallowed at the grant site, so
    the member just sees nothing happen. Refusing at publish time is the only
    place the configurer can be told.

    The two halves are kept as separate functions because addrole/removerole
    want the hierarchy half ALONE (a moderator legitimately removes a managed
    role from someone), and the automatic grants (level rewards, season
    champion) want the bot half alone (no invoker exists).
    """
    err = role_hierarchy_error_for(author, guild, role)
    if err:
        return err

    if not bot_can_assign_role(role, guild):
        if guild.me is not None and not guild.me.guild_permissions.manage_roles:
            return _("I can't give roles here: I need the Manage Roles permission.")
        return _(
            "I can't assign that role - it's either managed by an "
            "integration or above my highest role."
        )

    return None


def published_roles_error(member, guild, role_ids):
    """Why ``member`` may not publish these roles now, naming the first one, or None."""
    for role_id in role_ids:
        role = guild.get_role(role_id)
        problem = role and self_assignable_role_error(member, guild, role)
        if problem:
            return f"<@&{role_id}>: {problem}"
    return None


def everyone_can_read(channel, *, unknown):
    """Can @everyone read ``channel``? ``unknown`` answers a channel that
    cannot be evaluated (partial, no guild, a lookup that raises).

    Callers that only ADVISE pass ``unknown=False`` (a warning nobody can
    verify is noise); callers that decide whether to copy message text - the
    mod log, ticket transcripts - pass ``unknown=True``, so an unverifiable
    channel never receives somebody's words.
    """
    guild = getattr(channel, "guild", None)
    everyone = getattr(guild, "default_role", None)
    if channel is None or everyone is None:
        return unknown
    try:
        return bool(channel.permissions_for(everyone).view_channel)
    except Exception:
        return unknown


def outside_reader(channel, source, *, private=False, team=()):
    """The name of a role that reads ``channel`` but not ``source``, or None.

    Empty when it cannot be known: the copy stays out then too.

    Asked before somebody's words are copied from ``source`` into a log channel: the
    copy may not reach people the original was closed to. Roles are compared one by
    one: a member let in by name is not seen (members are rarely cached), nor one whose
    second role closes ``source`` to them. The role of a bot is not asked: it needs the
    channel to write in it. ``team`` holds role ids that may read the copy anyway.

    A private thread, or a ``source`` announced as ``private``, is read by those who
    have Manage Threads, and the chat of a voice channel takes Connect.
    """
    try:
        private = private or (isinstance(source, discord.Thread) and source.is_private())
        needed = ["view_channel"]
        if private:
            needed.append("manage_threads")
        if isinstance(source, (discord.VoiceChannel, discord.StageChannel)):
            needed.append("connect")
        for role in channel.guild.roles:
            if role.is_bot_managed() or role.id in team:
                continue
            if role.permissions.administrator:  # reads everything
                continue
            if not channel.permissions_for(role).view_channel:
                continue
            if isinstance(source, discord.PartialMessageable):
                return ""  # a thread that is not cached: it refuses everybody
            perms = source.permissions_for(role)
            if not all(getattr(perms, each) for each in needed):
                return role.name
        return None
    except Exception:
        log.debug("Could not compare the readers of two channels", exc_info=True)
        return ""
