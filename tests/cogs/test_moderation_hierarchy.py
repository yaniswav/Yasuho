"""Role/member hierarchy guards on the role-management and warn commands.

Covers the privilege-escalation fixes:

* ``addrole``/``removerole``/``moverole`` (gated only by ``manage_roles``) now
  refuse to touch a role the invoker does not outrank, unless the invoker owns
  the guild (an Administrator is NOT exempt, exactly as in Discord), and refuse
  when the bot itself cannot manage the role (or, for ``moverole``, the target
  position, which must also sit below the invoker's own top role).
* ``warn`` (gated by ``kick_members``) now runs ``modchecks.hierarchy_error``
  before recording anything, like its ban/kick/mute siblings.
* ``move`` (voice) now runs the same check ``voicekick`` runs. It had none, and
  it is a voice kick with extra steps: ``move_to(None)`` disconnects, and an
  unmatched room name resolved to None, so it ejected anyone - the owner
  included - from a command that carried no rank guard at all.
* ``move``/``voicekick`` are gated on Move Members (guild-level), not Kick
  Members, and ``move`` refuses a destination the invoker cannot see or join:
  the bot moves with its own permission, so a moderator could otherwise drop
  an alt into a private channel they have no access to. Both also refuse when
  the invoker lacks Move Members in the member's CURRENT voice channel (a
  channel overwrite, or one hidden from them).

Pure fakes only - no Discord, DB or network.
"""

import inspect
import types

import discord
import pytest
from discord.ext import commands

from cogs.moderation import moderation
from cogs.moderation.warns import Warns
from cogs.system import arg_completion, error_text
from tools import modchecks


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class _Role:
    def __init__(self, position, name="role"):
        self.position = position
        self.name = name
        self.edits = []

    def __ge__(self, other):
        return self.position >= other.position

    async def edit(self, *, position):
        self.edits.append(position)


class _Ctx:
    def __init__(self, author, guild):
        self.author = author
        self.guild = guild
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _author(uid, top_pos, admin=False):
    return types.SimpleNamespace(
        id=uid,
        top_role=_Role(top_pos, "author-top"),
        guild_permissions=types.SimpleNamespace(administrator=admin),
    )


def _guild(owner_id, bot_top_pos, members=None):
    lookup = {m.id: m for m in (members or [])}
    return types.SimpleNamespace(
        owner_id=owner_id,
        me=types.SimpleNamespace(top_role=_Role(bot_top_pos, "bot-top")),
        get_member=lookup.get,
    )


def _mod_cog():
    return moderation.Moderation(types.SimpleNamespace())


def _last_text(ctx):
    return ctx.sent[-1][0][0]


# ---------------------------------------------------------------------------
# M1 - role_hierarchy_error unit behaviour (owner bypass only, bot guard)
# ---------------------------------------------------------------------------
def test_role_guard_rejects_non_admin_below_target():
    author = _author(1, top_pos=5)  # below the role
    guild = _guild(owner_id=100, bot_top_pos=50)
    role = _Role(10, "staff")
    assert modchecks.role_hierarchy_error(_Ctx(author, guild), role) is not None


def test_role_guard_owner_bypasses():
    author = _author(100, top_pos=1)  # low role but owns the guild
    guild = _guild(owner_id=100, bot_top_pos=50)
    role = _Role(10, "staff")
    assert modchecks.role_hierarchy_error(_Ctx(author, guild), role) is None


def test_role_guard_admin_does_not_bypass():
    # Discord only lets the owner skip role hierarchy: an Administrator below
    # the role must be refused, or they could grant themselves a role above
    # the other admins through the bot.
    author = _author(1, top_pos=5, admin=True)
    guild = _guild(owner_id=100, bot_top_pos=50)
    role = _Role(10, "Head Admin")
    assert modchecks.role_hierarchy_error(_Ctx(author, guild), role) is not None
    # Equal to their own top role is refused too.
    assert modchecks.role_hierarchy_error(_Ctx(author, guild), _Role(5, "Admin")) is not None
    # Strictly below their top role is still fine.
    assert modchecks.role_hierarchy_error(_Ctx(author, guild), _Role(4, "Mod")) is None


def test_role_guard_rejects_when_role_at_or_above_bot():
    # Invoker outranks the role, but the bot does not -> still refused.
    author = _author(1, top_pos=100)
    guild = _guild(owner_id=100, bot_top_pos=40)
    role = _Role(50, "staff")
    assert modchecks.role_hierarchy_error(_Ctx(author, guild), role) is not None


# ---------------------------------------------------------------------------
# M1 - command-level rejection before any mutation
# ---------------------------------------------------------------------------
async def test_addrole_rejects_non_admin_below_target():
    author = _author(1, top_pos=5)
    guild = _guild(owner_id=100, bot_top_pos=50)
    ctx = _Ctx(author, guild)
    role = _Role(10, "staff")

    await moderation.Moderation.addrole.callback(_mod_cog(), ctx, "-all", role)

    # Rejected before the mass-add ever runs.
    assert ctx.sent and "highest role" in _last_text(ctx)


async def test_removerole_rejects_non_admin_below_target():
    author = _author(1, top_pos=5)
    guild = _guild(owner_id=100, bot_top_pos=50)
    ctx = _Ctx(author, guild)
    role = _Role(10, "staff")

    await moderation.Moderation.removerole.callback(_mod_cog(), ctx, "-all", role)

    assert ctx.sent and "highest role" in _last_text(ctx)


async def test_moverole_rejects_non_admin_below_target():
    author = _author(1, top_pos=5)
    guild = _guild(owner_id=100, bot_top_pos=50)
    ctx = _Ctx(author, guild)
    role = _Role(10, "staff")

    await moderation.Moderation.moverole.callback(_mod_cog(), ctx, role, 3)

    assert role.edits == []  # never touched the role
    assert "highest role" in _last_text(ctx)


async def test_moverole_rejects_admin_below_target():
    # Same rule as addrole: being an Administrator does not lift the role
    # hierarchy, only owning the guild does.
    author = _author(1, top_pos=5, admin=True)
    guild = _guild(owner_id=100, bot_top_pos=50)
    ctx = _Ctx(author, guild)
    role = _Role(10, "Head Admin")

    await moderation.Moderation.moverole.callback(_mod_cog(), ctx, role, 3)

    assert role.edits == []
    assert "highest role" in _last_text(ctx)


async def test_addrole_rejects_admin_below_target():
    author = _author(1, top_pos=5, admin=True)
    guild = _guild(owner_id=100, bot_top_pos=50)
    ctx = _Ctx(author, guild)
    role = _Role(10, "Head Admin")

    await moderation.Moderation.addrole.callback(_mod_cog(), ctx, "-all", role)

    assert ctx.sent and "highest role" in _last_text(ctx)


async def test_moverole_rejects_position_at_or_above_bot():
    # Invoker outranks the role, but the destination position is above the bot.
    author = _author(1, top_pos=100)
    guild = _guild(owner_id=100, bot_top_pos=20)
    ctx = _Ctx(author, guild)
    role = _Role(10, "staff")

    await moderation.Moderation.moverole.callback(_mod_cog(), ctx, role, 25)

    assert role.edits == []
    assert "my highest role" in _last_text(ctx).lower()


async def test_moverole_rejects_position_at_or_above_invoker():
    # Mod (top role at 5) holds Helper at 2: moving Helper to 15 would make it
    # their new top role, above the staff ranked 6-14. The bot (20) could host
    # it, so only the invoker check can stop the climb.
    author = _author(1, top_pos=5)
    guild = _guild(owner_id=100, bot_top_pos=20)

    for pos in (15, 5):  # above, and level with, their own top role
        ctx = _Ctx(author, guild)
        role = _Role(2, "Helper")
        await moderation.Moderation.moverole.callback(_mod_cog(), ctx, role, pos)
        assert role.edits == []
        assert "your highest role" in _last_text(ctx)


async def test_moverole_admin_cannot_lift_role_above_themselves():
    author = _author(1, top_pos=5, admin=True)
    guild = _guild(owner_id=100, bot_top_pos=20)
    ctx = _Ctx(author, guild)
    role = _Role(2, "Helper")

    await moderation.Moderation.moverole.callback(_mod_cog(), ctx, role, 10)

    assert role.edits == []
    assert "your highest role" in _last_text(ctx)


async def test_moverole_below_invoker_still_moves():
    author = _author(1, top_pos=10)
    guild = _guild(owner_id=100, bot_top_pos=20)
    ctx = _Ctx(author, guild)
    role = _Role(2, "Helper")

    await moderation.Moderation.moverole.callback(_mod_cog(), ctx, role, 9)

    assert role.edits == [9]


async def test_moverole_owner_below_role_still_moves():
    # The owner may move a role above their own, as long as the bot can host the
    # target position - the guard must not block a legitimate move.
    author = _author(100, top_pos=1)  # owns the guild
    guild = _guild(owner_id=100, bot_top_pos=50)
    ctx = _Ctx(author, guild)
    role = _Role(10, "staff")

    await moderation.Moderation.moverole.callback(_mod_cog(), ctx, role, 5)

    assert role.edits == [5]


# ---------------------------------------------------------------------------
# M1b - move (voice) refuses a higher-ranked target, and refuses to "move"
#       someone to a room that does not exist (which used to disconnect them)
# ---------------------------------------------------------------------------
class _VoiceMember:
    """A move target that records every move_to it is asked to perform."""

    def __init__(self, uid, top_pos, in_room=None):
        self.id = uid
        self.name = f"member-{uid}"
        self.mention = f"<@{uid}>"
        self.top_role = _Role(top_pos, f"member-{uid}")
        self.voice = (
            types.SimpleNamespace(channel=in_room) if in_room is not None else None
        )
        self.display_avatar = types.SimpleNamespace(url="https://example.invalid/a.png")
        self.moves = []

    async def move_to(self, channel, reason=None):
        self.moves.append(channel)


class _VoiceRoom:
    """A voice channel granting the invoker the given view/connect access."""

    def __init__(self, cid, name, view=True, connect=True, move=True):
        self.id = cid
        self.name = name
        self._perms = discord.Permissions(
            view_channel=view, connect=connect, move_members=move
        )

    def permissions_for(self, _obj):
        return self._perms


def _voice_guild(owner_id, bot_top_pos, members=(), rooms=(), view=True, connect=True):
    guild = _guild(owner_id, bot_top_pos, members=list(members))
    guild.voice_channels = [
        _VoiceRoom(i, name, view=view, connect=connect)
        for i, name in enumerate(rooms, 1)
    ]
    return guild


async def _run_move(ctx, user, room):
    """Resolve the typed room the way the prefix command does, then move."""
    channel = await moderation.VisibleVoiceChannel().convert(ctx, room)
    await moderation.Moderation._move.callback(_mod_cog(), ctx, user, room=channel)


@pytest.fixture(autouse=True)
def _by_exact_name(monkeypatch):
    """The library's converter, reduced to its exact name match."""

    async def convert(_self, ctx, argument):
        for channel in ctx.guild.voice_channels:
            if channel.name == argument:
                channel.guild = ctx.guild
                return channel
        raise commands.ChannelNotFound(argument)

    monkeypatch.setattr(commands.VoiceChannelConverter, "convert", convert)


@pytest.mark.parametrize(
    "kind, status, code, said",
    [
        (discord.HTTPException, 400, 40032, "This member is not in a voice channel."),
        (discord.Forbidden, 403, 50013, "missing a permission"),
        (discord.HTTPException, 500, 0, "Something went wrong"),
    ],
)
async def test_a_failed_move_says_why(kind, status, code, said):
    target = _VoiceMember(2, top_pos=5)

    async def move_to(_channel, reason=None):
        raise kind(
            types.SimpleNamespace(status=status, reason="no"),
            {"code": code, "message": "no"},
        )

    target.move_to = move_to
    guild = _voice_guild(100, bot_top_pos=50, members=[target], rooms=["afk"])
    ctx = _Ctx(_author(1, top_pos=10), guild)
    await _run_move(ctx, target, "afk")
    assert said in _last_text(ctx)


async def test_move_refuses_a_higher_ranked_member():
    author = _author(1, top_pos=10)
    target = _VoiceMember(2, top_pos=20)  # staff, ranked above the moderator
    guild = _voice_guild(100, bot_top_pos=50, members=[target], rooms=["afk"])
    ctx = _Ctx(author, guild)

    await _run_move(ctx, target, "afk")

    assert target.moves == []  # never dragged anywhere
    assert "role is equal to or above yours" in _last_text(ctx)


async def test_move_to_an_unknown_room_never_disconnects_the_target():
    """A typo must not be a voice kick: move_to(None) ejects from voice."""
    author = _author(1, top_pos=10)
    target = _VoiceMember(2, top_pos=5)
    guild = _voice_guild(100, bot_top_pos=50, members=[target], rooms=["General"])
    ctx = _Ctx(author, guild)

    with pytest.raises(commands.BadArgument, match="Genral"):
        await _run_move(ctx, target, "Genral")  # room that does not exist

    assert target.moves == []


@pytest.mark.parametrize("typed", [
        "general chat",
        "GENERAL CHAT",
        " General Chat ",
        '"General Chat"',
        "\u201cgeneral chat\u201d",
    ],
)
async def test_move_finds_a_room_whatever_its_capitals(typed):
    author = _author(1, top_pos=10)
    target = _VoiceMember(2, top_pos=5)
    guild = _voice_guild(
        100, bot_top_pos=50, members=[target], rooms=["afk", "General Chat"]
    )
    await _run_move(_Ctx(author, guild), target, typed)
    assert [c.name for c in target.moves] == ["General Chat"]


async def test_the_picker_refuses_a_channel_the_bot_does_not_know():
    guild = types.SimpleNamespace(get_channel=lambda _id: None)
    picked = types.SimpleNamespace(id=4, name="Lounge")
    with pytest.raises(commands.BadArgument, match="Lounge"):
        await moderation.VisibleVoiceChannel().transform(
            types.SimpleNamespace(guild=guild), picked
        )


def test_move_shows_the_voice_channel_picker_and_reads_the_whole_name():
    command = moderation.Moderation._move
    (room,) = [p for p in command.app_command.parameters if p.name == "room"]
    assert room.type is discord.AppCommandOptionType.channel
    assert room.channel_types == [discord.ChannelType.voice]
    assert command.clean_params["room"].kind is inspect.Parameter.KEYWORD_ONLY
    field = arg_completion._build_fields(command)[-1]
    assert (field.kind, field.channel_types) == ("channel", [discord.ChannelType.voice])


async def test_move_refuses_the_guild_owner():
    author = _author(1, top_pos=10)
    owner = _VoiceMember(100, top_pos=5)  # low role, but owns the guild
    guild = _voice_guild(100, bot_top_pos=50, members=[owner], rooms=["afk"])
    ctx = _Ctx(author, guild)

    await _run_move(ctx, owner, "afk")

    assert owner.moves == []
    assert "server owner" in _last_text(ctx)


async def test_move_of_an_eligible_member_still_moves_them():
    """The guard must not break the command it protects."""
    author = _author(1, top_pos=10)
    target = _VoiceMember(2, top_pos=5)
    guild = _voice_guild(100, bot_top_pos=50, members=[target], rooms=["afk"])
    ctx = _Ctx(author, guild)

    await _run_move(ctx, target, "afk")

    assert [c.name for c in target.moves] == ["afk"]
    assert "has been moved to" in _last_text(ctx)


async def test_move_refuses_a_destination_the_invoker_cannot_see():
    """A hidden channel answers like a missing one: no move, no leak."""
    author = _author(1, top_pos=10)
    target = _VoiceMember(2, top_pos=5)
    guild = _voice_guild(
        100, bot_top_pos=50, members=[target], rooms=["staff"], view=False
    )
    ctx = _Ctx(author, guild)

    with pytest.raises(commands.BadArgument):
        await _run_move(ctx, target, "staff")

    assert target.moves == []


async def test_move_refuses_a_destination_the_invoker_cannot_join():
    author = _author(1, top_pos=10)
    target = _VoiceMember(2, top_pos=5)
    guild = _voice_guild(
        100, bot_top_pos=50, members=[target], rooms=["staff"], connect=False
    )
    ctx = _Ctx(author, guild)

    await _run_move(ctx, target, "staff")

    assert target.moves == []
    assert "can't join" in _last_text(ctx)


# --- the member's CURRENT channel counts too -------------------------------
# The gate is guild-level, but the bot moves with its own permission: a
# moderator denied Move Members on (or hidden from) the channel the member sits
# in must not be able to pull them out of it.
async def _run_voicekick(ctx, user):
    ctx.message = types.SimpleNamespace(created_at=discord.utils.utcnow())
    ctx.author.name = ctx.author.mention = "mod"
    ctx.guild.icon = None
    await moderation.Moderation._voicekick.callback(_mod_cog(), ctx, user)


@pytest.mark.parametrize("view", [True, False])
async def test_move_refuses_when_the_source_channel_denies_move_members(view):
    author = _author(1, top_pos=10)
    source = _VoiceRoom(9, "staff-room", view=view, move=False)
    target = _VoiceMember(2, top_pos=5, in_room=source)
    guild = _voice_guild(100, bot_top_pos=50, members=[target], rooms=["afk"])
    ctx = _Ctx(author, guild)

    await _run_move(ctx, target, "afk")

    assert target.moves == []
    assert "out of the voice channel" in _last_text(ctx)
    assert "staff-room" not in _last_text(ctx)  # may be hidden from them


async def test_voicekick_refuses_when_the_source_channel_denies_move_members():
    author = _author(1, top_pos=10)
    source = _VoiceRoom(9, "staff-room", move=False)
    target = _VoiceMember(2, top_pos=5, in_room=source)
    ctx = _Ctx(author, _voice_guild(100, bot_top_pos=50, members=[target]))

    await _run_voicekick(ctx, target)

    assert target.moves == []
    assert "out of the voice channel" in _last_text(ctx)


async def test_move_and_voicekick_still_work_from_an_allowed_source_channel():
    author = _author(1, top_pos=10)
    source = _VoiceRoom(9, "general")
    target = _VoiceMember(2, top_pos=5, in_room=source)
    guild = _voice_guild(100, bot_top_pos=50, members=[target], rooms=["afk"])

    await _run_move(_Ctx(author, guild), target, "afk")
    ctx = _Ctx(author, guild)
    await _run_voicekick(ctx, target)

    assert [getattr(c, "name", c) for c in target.moves] == ["afk", None]
    assert "embed" in ctx.sent[-1][1]


def _gate_ctx(perms):
    # Run from a text channel: ctx.permissions carries no voice permission at
    # all (discord.py strips them), only the guild-level value does.
    member = types.SimpleNamespace(guild_permissions=perms)
    return types.SimpleNamespace(
        guild=types.SimpleNamespace(id=1),
        author=member,
        me=types.SimpleNamespace(guild_permissions=discord.Permissions.all()),
        permissions=discord.Permissions(perms.value & ~discord.Permissions.voice().value),
        bot_permissions=discord.Permissions.all(),
    )


async def _passes_checks(command, ctx):
    for check in command.checks:
        try:
            outcome = check(ctx)
            if inspect.isawaitable(outcome):
                outcome = await outcome
        except commands.CheckFailure:
            return False
        if outcome is False:
            return False
    return True


@pytest.mark.parametrize("name", ["_move", "_voicekick"])
async def test_voice_moderation_needs_move_members_not_kick_members(name):
    command = getattr(moderation.Moderation, name)
    kick_only = _gate_ctx(discord.Permissions(kick_members=True))
    move_only = _gate_ctx(discord.Permissions(move_members=True))

    assert not await _passes_checks(command, kick_only)
    assert await _passes_checks(command, move_only)


async def test_the_unknown_room_is_quoted_short_and_inside_its_code_span():
    """The refusal quotes what was typed, publicly: no masked link, no flood."""
    author = _author(1, top_pos=10)
    guild = _voice_guild(100, bot_top_pos=50, rooms=["General"])
    ctx = _Ctx(author, guild)
    for typed in ("`[click](https://evil.example)`", "x" * 4000):
        with pytest.raises(commands.BadArgument) as refused:
            await moderation.VisibleVoiceChannel().convert(ctx, typed)
        said = error_text.refused_value(refused.value)
        assert said.count("`") == 2 and "](" not in said.split("`")[2]
        assert len(said) < 120


# ---------------------------------------------------------------------------
# M2 - warn refuses a higher-ranked target before record_warn
# ---------------------------------------------------------------------------
class _WarnBot:
    def __init__(self, pool):
        self.db_pool = pool


async def test_warn_refuses_higher_ranked_member_before_record(fake_pool):
    author = _author(5, top_pos=10)
    target = types.SimpleNamespace(id=2, mention="<@2>", top_role=_Role(20))
    guild = _guild(owner_id=100, bot_top_pos=50, members=[target])
    ctx = _Ctx(author, guild)
    cog = Warns(_WarnBot(fake_pool))

    await Warns.warn.callback(cog, ctx, target, reason="nope")

    # The guard fired before any persistence: record_warn never touched the DB.
    assert fake_pool.calls == []
    assert ctx.sent and "role is equal to or above yours" in _last_text(ctx)


# ---------------------------------------------------------------------------
# M3 - massban filters higher-ranked members out of the bulk_ban lot
#
# bulk_ban is evaluated against the BOT's top role, so without a per-target
# hierarchy guard a Ban-Members moderator could wipe staff ranked above them.
# ---------------------------------------------------------------------------
class _EditMsg:
    def __init__(self):
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class _MassCtx:
    def __init__(self, author, guild):
        self.author = author
        self.guild = guild
        self.sent = []
        self.confirm_message = _EditMsg()

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


class _MassGuild:
    def __init__(self, owner_id, bot_top_pos, members=None):
        self.id = 10
        self.owner_id = owner_id
        self.me = types.SimpleNamespace(top_role=_Role(bot_top_pos, "bot-top"))
        self._members = {m.id: m for m in (members or [])}
        self.bulk_ban_lots = []

    def get_member(self, uid):
        return self._members.get(uid)

    async def query_members(self, *, user_ids, limit=100, cache=True):
        """Gateway confirmation that the uncached ids really are non-members.

        massban resolves its bare ids before comparing ranks (a sparse member
        cache cannot tell "absent" from "not seen yet"), so the fake must be able
        to answer. Here every real member is already in ``_members``, so anything
        that reaches this call is genuinely not in the guild: an empty reply is
        the truthful answer, and it keeps the hackban cases below eligible.
        See tests/cogs/test_moderation_uncached_target.py for the case where the
        gateway DOES find someone the cache had never seen.
        """
        return []

    already_banned = frozenset()

    async def bulk_ban(self, users, *, reason=None, delete_message_seconds=0):
        ids = [u.id for u in users]
        self.bulk_ban_lots.append(ids)
        return types.SimpleNamespace(
            banned=[types.SimpleNamespace(id=i) for i in ids if i not in self.already_banned],
            failed=[types.SimpleNamespace(id=i) for i in ids if i in self.already_banned],
        )


class _MassBot:
    def __init__(self, pool):
        self.db_pool = pool

    def get_cog(self, name):
        return None


def _mass_author(uid, top_pos):
    return types.SimpleNamespace(
        id=uid,
        top_role=_Role(top_pos, "author-top"),
        display_avatar=types.SimpleNamespace(url="https://example.test/avatar"),
    )


def _target(uid, top_pos=None):
    """A massban target passed by id; a member also carries a top_role."""
    if top_pos is None:
        return types.SimpleNamespace(id=uid)
    return types.SimpleNamespace(id=uid, top_role=_Role(top_pos, f"member-{uid}"))


def _mass_cog(fake_pool):
    cog = moderation.Moderation(_MassBot(fake_pool))

    async def _yes(_ctx, _embed, **_kw):
        return True

    async def _noop(*_a, **_kw):
        return None

    cog._confirm = _yes
    cog._post_modlog = _noop
    return cog


async def _run_massban(cog, ctx, users, reason="raid"):
    await moderation.Moderation.massban.callback(cog, ctx, users, reason=reason)


async def test_massban_skips_member_ranked_above_invoker(fake_pool):
    fake_pool.fetchrow_return = {"case_number": 1}
    author = _mass_author(1, top_pos=10)
    higher = _target(2, top_pos=20)  # a resolvable member ranked above the mod
    guild = _MassGuild(owner_id=100, bot_top_pos=50, members=[higher])
    ctx = _MassCtx(author, guild)

    await _run_massban(_mass_cog(fake_pool), ctx, [_target(2, top_pos=20)])

    # The higher-ranked staffer was removed from the lot and never banned.
    assert guild.bulk_ban_lots == []
    summary = ctx.confirm_message.edits[-1]["embed"]
    fields = {f.name: f.value for f in summary.fields}
    assert fields["Members banned"] == "0"
    assert fields["Skipped"] == "1"


async def test_massban_bans_non_member_hackban(fake_pool):
    fake_pool.fetchrow_return = {"case_number": 1}
    author = _mass_author(1, top_pos=10)
    guild = _MassGuild(owner_id=100, bot_top_pos=50)  # id 42 not in the guild
    ctx = _MassCtx(author, guild)

    await _run_massban(_mass_cog(fake_pool), ctx, [_target(42)])

    assert guild.bulk_ban_lots == [[42]]
    summary = ctx.confirm_message.edits[-1]["embed"]
    fields = {f.name: f.value for f in summary.fields}
    assert fields["Members banned"] == "1"
    assert fields["Skipped"] == "0"


async def test_massban_owner_invoker_bypasses_hierarchy(fake_pool):
    fake_pool.fetchrow_return = {"case_number": 1}
    author = _mass_author(100, top_pos=1)  # low role but owns the guild
    higher = _target(2, top_pos=20)
    guild = _MassGuild(owner_id=100, bot_top_pos=50, members=[higher])
    ctx = _MassCtx(author, guild)

    await _run_massban(_mass_cog(fake_pool), ctx, [_target(2, top_pos=20)])

    # Owner outranks everyone (bot still above the member), so the ban proceeds.
    assert guild.bulk_ban_lots == [[2]]
    summary = ctx.confirm_message.edits[-1]["embed"]
    fields = {f.name: f.value for f in summary.fields}
    assert fields["Skipped"] == "0"


async def test_massban_mixed_lot_bans_only_eligible(fake_pool):
    fake_pool.fetchrow_return = {"case_number": 1}
    author = _mass_author(1, top_pos=10)
    higher = _target(2, top_pos=20)  # skipped: outranks the mod
    lower = _target(3, top_pos=5)  # banned: member below the mod, below the bot
    guild = _MassGuild(owner_id=100, bot_top_pos=50, members=[higher, lower])
    ctx = _MassCtx(author, guild)

    await _run_massban(
        cog=_mass_cog(fake_pool),
        ctx=ctx,
        users=[_target(2, top_pos=20), _target(3, top_pos=5), _target(42)],
    )

    # Only the low-ranked member and the non-member hackban make the lot.
    assert guild.bulk_ban_lots == [[3, 42]]
    summary = ctx.confirm_message.edits[-1]["embed"]
    fields = {f.name: f.value for f in summary.fields}
    assert fields["Members banned"] == "2"
    assert fields["Skipped"] == "1"


async def test_massban_cancels_pending_tempban_timer_per_banned_user(fake_pool):
    fake_pool.fetchrow_return = {"case_number": 1}
    author = _mass_author(1, top_pos=10)
    higher = _target(2, top_pos=20)  # skipped: its tempban timer must survive
    guild = _MassGuild(owner_id=100, bot_top_pos=50, members=[higher])
    ctx = _MassCtx(author, guild)

    await _run_massban(
        _mass_cog(fake_pool), ctx, [_target(2, top_pos=20), _target(42), _target(43)]
    )

    deletes = [
        args
        for method, query, args in fake_pool.calls
        if method == "execute" and "DELETE FROM timers" in query
    ]
    # One cancel per banned user, never for a skipped one.
    assert deletes == [("10", "42"), ("10", "43")]


async def test_massban_cancels_the_timer_of_an_already_tempbanned_user(fake_pool):
    # Discord reports an already banned id under failed_users: the running
    # tempban must still become permanent, so its expiry is cancelled.
    fake_pool.fetchrow_return = {"case_number": 1}
    guild = _MassGuild(owner_id=100, bot_top_pos=50)
    guild.already_banned = frozenset({42})
    ctx = _MassCtx(_mass_author(1, top_pos=10), guild)

    await _run_massban(_mass_cog(fake_pool), ctx, [_target(42), _target(43)])

    deletes = [
        args
        for method, query, args in fake_pool.calls
        if method == "execute" and "DELETE FROM timers" in query
    ]
    assert deletes == [("10", "42"), ("10", "43")]


# ---------------------------------------------------------------------------
# kick / ban / unban say what really went wrong
# ---------------------------------------------------------------------------
def _refusal(kind, status):
    return kind(types.SimpleNamespace(status=status, reason="x"), "x")


@pytest.mark.parametrize(
    "action, absent",
    [
        ("kick", "isn't in this server"),
        ("ban", "doesn't exist"),
        ("unban", "isn't banned here"),
    ],
)
@pytest.mark.parametrize(
    "error, expected",
    [
        (_refusal(discord.NotFound, 404), None),
        (_refusal(discord.Forbidden, 403), "missing a permission"),
        (_refusal(discord.HTTPException, 500), "Something went wrong"),
    ],
)
async def test_a_refusal_reports_the_real_reason(
    monkeypatch, action, absent, error, expected
):
    async def refuse(*_args, **_kwargs):
        raise error

    async def yes(*_args, **_kwargs):
        return True

    async def no_error(*_args, **_kwargs):
        return None

    monkeypatch.setattr(moderation.modactions, "funnel_suppress", lambda *_a: None)
    undone = []
    monkeypatch.setattr(
        moderation.modactions, "funnel_unsuppress", lambda *what: undone.append(what[2:])
    )
    monkeypatch.setattr(moderation.modchecks, "hierarchy_error_resolved", no_error)
    guild = _guild(owner_id=100, bot_top_pos=50)
    guild.id = 7
    setattr(guild, action, refuse)
    ctx = _Ctx(_author(1, top_pos=10), guild)
    cog = _mod_cog()
    cog._confirm = yes
    target = types.SimpleNamespace(
        id=2, mention="<@2>", display_avatar=types.SimpleNamespace(url="https://x.y/a")
    )

    await getattr(moderation.Moderation, f"_{action}").callback(cog, ctx, target)

    assert (expected or absent) in _last_text(ctx)
    # What a moderator then does by hand is logged.
    assert undone == [(2, "remove" if action == "kick" else action)]


def test_warn_commands_insist_on_a_member():
    """An empty /warn is refused by Discord, an empty ?warn opens the form."""
    for command in (Warns.warn, Warns.warninfo, Warns.delwarn):
        assert command.clean_params["member"].required
        (member,) = [p for p in command.app_command.parameters if p.name == "member"]
        assert member.required
