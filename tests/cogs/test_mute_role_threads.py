"""A muted member must not be able to keep talking in a thread.

The "Muted" role was provisioned denying ``send_messages`` and nothing else about
threads. On Discord those are different permissions: ``send_messages`` governs
the channel body, ``send_messages_in_threads`` governs posting inside a thread,
and ``create_public_threads`` / ``create_private_threads`` govern opening one. So
the mute silenced the channel and the member simply opened a thread under it and
carried on. Forum channels were worse than partial: a forum post IS a thread, and
``guild.text_channels`` does not list forums at all, so the old three loops
(text / voice / categories) never applied a single overwrite to one.

These tests pin the deny SHAPE per channel type and the fact that
``_ensure_mute_role`` visits every channel type that can carry speech. No
Discord, no DB: the channels are subclasses of the real discord.py classes (so
the ``isinstance`` dispatch under test is the real one) with a recording
``set_permissions``, and the pool is the in-memory fake.

Typography rule: ASCII '-' and '...' only.
"""

import asyncio
import contextlib
import types

import discord
import pytest

from cogs.moderation import moderation, mute_perms

THREAD_PERMS = (
    "send_messages_in_threads",
    "create_public_threads",
    "create_private_threads",
)


# ---------------------------------------------------------------------------
# Fakes: real discord channel types (for isinstance) + a recording set_permissions
# ---------------------------------------------------------------------------
class _Recording:
    def __init__(self, name, existing=None, bot_perms=None):
        self.name = name
        # What permissions_for(guild.me) answers here; None = cannot be read.
        self._bot_perms = bot_perms
        self.id = abs(hash(name)) % 100000
        self.applied = []
        # What the channel already has for the mute role. Everything but a fresh
        # guild has something here, and that is the case the re-apply path lives
        # or dies on.
        self._existing = existing or discord.PermissionOverwrite()

    def permissions_for(self, _me):
        if self._bot_perms is None:
            raise AttributeError("permissions cannot be read")
        return self._bot_perms

    def overwrites_for(self, _role):
        return self._existing

    async def set_permissions(self, role, *, overwrite=None, **_kwargs):
        self.applied.append((role, overwrite))
        self._existing = overwrite


class _Text(_Recording, discord.TextChannel):
    pass


class _Voice(_Recording, discord.VoiceChannel):
    pass


class _Stage(_Recording, discord.StageChannel):
    pass


class _Category(_Recording, discord.CategoryChannel):
    pass


class _Forum(_Recording, discord.ForumChannel):
    pass


class _Role:
    managed = False

    def __init__(self, role_id=77, position=1, name="Muted"):
        self.id = role_id
        self.position = position
        self.name = name

    def __ge__(self, other):
        return self.position >= other.position

    def is_default(self):
        return False


class _Guild:
    def __init__(self, channels):
        self.id = 42
        self.channels = channels
        # Not cached: the full deny shape is written, unfiltered.
        self.me = None
        self.created = []
        # Present so a reverted implementation walking the old three lists still
        # runs: the point of the forum assertion is that those lists MISS it.
        self.text_channels = [c for c in channels if isinstance(c, _Text)]
        self.voice_channels = [c for c in channels if isinstance(c, _Voice)]
        self.categories = [c for c in channels if isinstance(c, _Category)]

    async def create_role(self, *, name, permissions):
        self.created.append((name, permissions))
        return _Role()


def _bot(pool):
    return types.SimpleNamespace(
        db_pool=pool, muteroles={}, eager_cache_lock=asyncio.Lock()
    )


def _denied(overwrite):
    """The set of permission names this overwrite explicitly denies."""
    return {name for name, value in overwrite if value is False}


# ---------------------------------------------------------------------------
# The deny shape, per channel type
# ---------------------------------------------------------------------------
def test_a_text_channel_denies_the_thread_permissions():
    denied = _denied(mute_perms.overwrite_for(_Text("general")))

    assert "send_messages" in denied  # the original deny, unchanged
    assert set(THREAD_PERMS) <= denied


def test_a_forum_channel_denies_the_thread_permissions():
    # A forum has no channel body: posting there is creating a thread, so
    # send_messages alone would have left it completely unmuted.
    denied = _denied(mute_perms.overwrite_for(_Forum("help")))

    assert set(THREAD_PERMS) <= denied


def test_a_category_denies_both_halves():
    # Children synchronised to the category inherit this one, so it has to carry
    # the thread bits AND speak.
    denied = _denied(mute_perms.overwrite_for(_Category("Text")))

    assert set(THREAD_PERMS) <= denied
    assert "speak" in denied


def test_a_voice_channel_denies_its_text_chat_too():
    """A voice channel is two rooms wearing one name.

    Denying ``speak`` alone left the muted member typing in the text chat
    attached to the very channel they had just been silenced in - a mute anybody
    walks around by switching from their microphone to their keyboard.
    """
    denied = _denied(mute_perms.overwrite_for(_Voice("General")))

    assert "speak" in denied
    assert "send_messages" in denied
    assert "add_reactions" in denied
    # A voice channel has no threads, so the thread bits are not asserted there.
    assert not set(THREAD_PERMS) & denied


def test_a_stage_channel_gets_the_voice_shape():
    denied = _denied(mute_perms.overwrite_for(_Stage("Stage")))

    assert "speak" in denied
    assert "send_messages" in denied


def test_an_unknown_channel_type_takes_no_overwrite():
    assert mute_perms.overwrite_for(object()) is None


def test_the_role_bitfield_is_still_all_deny():
    """Byte identity: naming the thread bits cannot change a value of 0.

    Role permissions are OR-ed together by Discord, so a role can only GRANT.
    The bitfield is documentation; the overwrites are the mute.
    """
    assert mute_perms.role_permissions().value == 0


# ---------------------------------------------------------------------------
# ... and the creation path applies it everywhere
# ---------------------------------------------------------------------------
async def test_ensure_mute_role_denies_threads_in_every_talking_channel(fake_pool):
    text = _Text("general")
    forum = _Forum("help")
    category = _Category("Text")
    voice = _Voice("General")
    stage = _Stage("Stage")
    guild = _Guild([text, forum, category, voice, stage])
    cog = moderation.Moderation(_bot(fake_pool))

    role = await cog._ensure_mute_role(guild)

    for channel in (text, forum, category):
        assert channel.applied, f"{channel.name} got no overwrite at all"
        applied_role, overwrite = channel.applied[-1]
        assert applied_role is role
        assert set(THREAD_PERMS) <= _denied(overwrite), (
            f"{channel.name} can still be talked in through a thread"
        )

    for channel in (voice, stage):
        denied = _denied(channel.applied[-1][1])
        assert "speak" in denied
        assert "send_messages" in denied, (
            f"{channel.name}'s built-in text chat is still open"
        )


async def test_ensure_mute_role_visits_a_forum_channel(fake_pool):
    """The regression proper: forums are in none of text/voice/categories."""
    forum = _Forum("help")
    guild = _Guild([forum])
    cog = moderation.Moderation(_bot(fake_pool))

    await cog._ensure_mute_role(guild)

    assert forum.applied, "a forum is pure threads and was never muted"


async def test_ensure_mute_role_creates_an_all_deny_role_and_caches_it(fake_pool):
    guild = _Guild([])
    bot = _bot(fake_pool)
    cog = moderation.Moderation(bot)

    role = await cog._ensure_mute_role(guild)

    name, permissions = guild.created[-1]
    assert name == "Muted"
    assert permissions.value == 0
    # Persisted once and primed in the eager cache, as before.
    assert any("INTO muterole" in call[1] for call in fake_pool.calls)
    assert bot.muteroles == {42: role.id}


# ---------------------------------------------------------------------------
# B1: the fix has to REACH a guild that already has a Muted role
# ---------------------------------------------------------------------------
# The deny shape was only ever written when the role was CREATED, and every
# guild running this bot created its Muted role long ago - so a correction to
# that shape reached, in production, exactly nobody. Worse, the new-channel
# listener carried its own inline copy of the OLD shape, so even a freshly
# provisioned guild re-opened the hole in every channel created afterwards.
# These pin both legs.


class _RoleGuild(_Guild):
    """A guild that already HAS the mute role (the only kind that exists live)."""

    def __init__(self, channels, role):
        super().__init__(channels)
        self._role = role

    def get_role(self, role_id):
        return self._role if role_id == self._role.id else None


def _sync_cog(pool, role_id=77):
    cog = moderation.Moderation(_bot(pool))

    async def _get_mute_role_id(_guild_id):
        return role_id

    cog._get_mute_role_id = _get_mute_role_id
    return cog


class _Ctx:
    def __init__(self, guild):
        self.guild = guild
        self.interaction = None
        self.sent = []

    @contextlib.asynccontextmanager
    async def typing(self):
        yield

    async def send(self, content=None, **_kwargs):
        self.sent.append(content)


async def test_a_guild_that_already_has_the_role_can_take_the_fix(fake_pool):
    """The regression: without a re-apply path the thread fix ships INERT.

    ``_ensure_mute_role`` is called from exactly one place and only when the
    guild has no mute role id at all, so a server that muted somebody once, ever,
    keeps its thread-permissive overwrites for good.
    """
    role = _Role()
    text = _Text("general")
    forum = _Forum("help")
    guild = _RoleGuild([text, forum], role)
    cog = _sync_cog(fake_pool, role.id)
    ctx = _Ctx(guild)

    await cog.mutesync(cog, ctx)

    for channel in (text, forum):
        assert channel.applied, f"{channel.name} never received the fix"
        assert set(THREAD_PERMS) <= _denied(channel.applied[-1][1])


async def test_resyncing_an_already_correct_guild_costs_no_api_calls(fake_pool):
    """Idempotent AND free: a 500-channel guild must not pay 500 edits to change
    nothing (and eat the rate limit doing it)."""
    role = _Role()
    text = _Text("general")
    guild = _RoleGuild([text], role)
    cog = _sync_cog(fake_pool, role.id)

    await cog.mutesync(cog, _Ctx(guild))
    first = len(text.applied)
    await cog.mutesync(cog, _Ctx(guild))

    assert first == 1
    assert len(text.applied) == 1


async def test_resyncing_never_widens_an_unrelated_deny(fake_pool):
    """A security fix that silently opens a staff-only channel is not a fix.

    ``set_permissions(role, overwrite=...)`` REPLACES the overwrite, so writing
    ours flat would drop whatever else the server had put there by hand.
    """
    role = _Role()
    text = _Text("staff", existing=discord.PermissionOverwrite(view_channel=False))
    guild = _RoleGuild([text], role)
    cog = _sync_cog(fake_pool, role.id)

    await cog.mutesync(cog, _Ctx(guild))

    written = text.applied[-1][1]
    assert written.view_channel is False, "the guild's own deny was wiped"
    assert set(THREAD_PERMS) <= _denied(written)


async def test_a_channel_that_refuses_the_edit_does_not_abort_the_rest(fake_pool):
    class _Hostile(_Text):
        async def set_permissions(self, role, *, overwrite=None, **kwargs):
            raise discord.HTTPException(
                types.SimpleNamespace(status=403, reason="test"), "nope"
            )

    role = _Role()
    hostile = _Hostile("locked")
    ok = _Text("general")
    guild = _RoleGuild([hostile, ok], role)
    cog = _sync_cog(fake_pool, role.id)

    applied, failed = await cog._sync_mute_overwrites(guild, role)

    assert (applied, failed) == (1, 1)
    assert ok.applied


async def test_mutesync_says_so_when_there_is_no_role_yet(fake_pool):
    guild = _RoleGuild([], _Role())
    cog = _sync_cog(fake_pool, None)
    ctx = _Ctx(guild)

    await cog.mutesync(cog, ctx)

    assert ctx.sent and "mute role" in ctx.sent[0].lower()


# --- leg two: every NEW channel used to re-open the hole --------------------
def _events_cog(role, muteroles):
    from cogs.system import events as events_module

    bot = types.SimpleNamespace(muteroles=muteroles)
    cog = events_module.Events.__new__(events_module.Events)
    cog.bot = bot
    return cog


async def test_a_channel_created_after_the_mute_is_denied_threads_too():
    """The listener used to re-apply the OLD inline shape, so in a guild where
    the mute role was correct, every channel created afterwards re-opened it."""
    role = _Role()
    channel = _Text("brand-new")
    channel.guild = _RoleGuild([channel], role)
    cog = _events_cog(role, {channel.guild.id: role.id})

    await cog.on_guild_channel_create(channel)

    assert channel.applied
    assert set(THREAD_PERMS) <= _denied(channel.applied[-1][1])


async def test_a_forum_created_after_the_mute_is_muted_at_all():
    """A forum is nothing but threads and the old listener had no branch for
    one, so a new forum came up 100% unmuted."""
    role = _Role()
    forum = _Forum("new-help")
    forum.guild = _RoleGuild([forum], role)
    cog = _events_cog(role, {forum.guild.id: role.id})

    await cog.on_guild_channel_create(forum)

    assert forum.applied, "a new forum got no overwrite at all"
    assert set(THREAD_PERMS) <= _denied(forum.applied[-1][1])


async def test_a_new_voice_channel_denies_its_text_chat():
    role = _Role()
    voice = _Voice("new-room")
    voice.guild = _RoleGuild([voice], role)
    cog = _events_cog(role, {voice.guild.id: role.id})

    await cog.on_guild_channel_create(voice)

    denied = _denied(voice.applied[-1][1])
    assert {"speak", "send_messages"} <= denied


async def test_a_guild_with_no_mute_role_still_costs_the_listener_nothing():
    channel = _Text("brand-new")
    channel.guild = _RoleGuild([channel], _Role())
    cog = _events_cog(None, {})

    await cog.on_guild_channel_create(channel)

    assert channel.applied == []


# ---------------------------------------------------------------------------
# Only what the bot itself holds may be denied
# ---------------------------------------------------------------------------
# Discord refuses the whole overwrite with a 403 when it touches a permission
# the bot does not hold. Its documentation says "in the guild or parent channel",
# and nobody has checked whether the channel's own overwrites count too. So
# ``_strict`` channels can apply either reading, and the ``rule`` tests must end
# in the same place under both.


@pytest.fixture(params=["guild", "channel"])
def rule(request):
    return request.param


def _without(*names):
    perms = discord.Permissions.all()
    perms.update(administrator=False, **dict.fromkeys(names, False))
    return perms


def _strict(
    cls,
    name,
    bot_perms,
    existing=None,
    *,
    guild_perms=None,
    rule="channel",
    exempt=False,
):
    """A channel that refuses what the bot lacks, judged by ``rule``.

    ``guild_perms`` is what the bot holds outside the channel's own overwrites;
    it defaults to the same as in the channel. ``exempt`` is the documented
    exception: a bot with a Manage Permissions overwrite may write anything.
    """
    judged = bot_perms if rule == "channel" or guild_perms is None else guild_perms

    class _StrictChannel(cls):
        refusals = 0

        async def set_permissions(self, role, *, overwrite=None, **kwargs):
            held = dict(judged)
            if not exempt and any(
                value is not None and not held[key] for key, value in overwrite
            ):
                self.refusals += 1
                raise discord.Forbidden(
                    types.SimpleNamespace(status=403, reason="test"), "nope"
                )
            await super().set_permissions(role, overwrite=overwrite, **kwargs)

    return _StrictChannel(name, existing=existing, bot_perms=bot_perms)


def _with_bot(guild, guild_perms=None):
    guild.me = types.SimpleNamespace(
        guild_permissions=guild_perms or discord.Permissions.none(),
        top_role=_Role(1, position=50),
    )
    return guild


async def test_a_bot_without_tts_still_mutes_every_channel(fake_pool):
    perms = _without("send_tts_messages")
    channels = [
        _strict(cls, cls.__name__, perms)
        for cls in (_Text, _Forum, _Category, _Voice, _Stage)
    ]
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(_with_bot(_Guild(channels)), _Role())

    # Silent: a member denied send_messages cannot send a TTS message anyway.
    assert counts == (5, 0)
    for channel in channels:
        full = _denied(mute_perms.overwrite_for(channel))
        assert _denied(channel.applied[-1][1]) == full - {"send_tts_messages"}


async def test_resyncing_a_filtered_overwrite_costs_no_api_calls(fake_pool):
    text = _strict(_Text, "general", _without("send_tts_messages"))
    guild = _with_bot(_Guild([text]))
    cog = _sync_cog(fake_pool)

    assert await cog._sync_mute_overwrites(guild, _Role()) == (1, 0)
    assert await cog._sync_mute_overwrites(guild, _Role()) == (0, 0)
    assert len(text.applied) == 1


async def test_a_missing_deny_that_matters_is_counted_and_the_rest_applied(fake_pool):
    partial = _strict(_Text, "rules", _without("send_messages", "send_tts_messages"))
    ok = _strict(_Text, "general", _without())
    guild = _with_bot(_Guild([partial, ok]))
    cog = _sync_cog(fake_pool)

    assert await cog._sync_mute_overwrites(guild, _Role()) == (1, 1)
    denied = _denied(partial.applied[-1][1])
    assert "send_messages" not in denied
    assert set(THREAD_PERMS) | {"add_reactions"} == denied

    # Still open, so still reported, but there is nothing left to write.
    assert await cog._sync_mute_overwrites(guild, _Role()) == (0, 1)
    assert len(partial.applied) == 1


async def test_a_read_only_channel_is_muted_as_far_as_discord_allows(fake_pool, rule):
    """The bot holds send_messages in the guild, and #rules takes it away."""
    in_guild = _without("send_tts_messages")
    in_channel = _without("send_tts_messages", "send_messages")
    rules = _strict(_Text, "rules", in_channel, guild_perms=in_guild, rule=rule)
    guild = _with_bot(_Guild([rules]), in_guild)
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(guild, _Role())

    # Whatever Discord accepts is written, and the count says what is missing.
    threads_and_reactions = set(THREAD_PERMS) | {"add_reactions"}
    if rule == "guild":
        assert counts == (1, 0)
        assert _denied(rules._existing) == threads_and_reactions | {"send_messages"}
    else:
        assert counts == (0, 1)
        assert _denied(rules._existing) == threads_and_reactions
    assert rules.refusals == (0 if rule == "guild" else 1)

    # A second pass writes nothing: only the incomplete channel is tried again.
    again = await cog._sync_mute_overwrites(guild, _Role())
    assert again == ((0, 0) if rule == "guild" else (0, 1))
    assert len(rules.applied) == 1
    assert rules.refusals == (0 if rule == "guild" else 2)


async def test_a_permission_held_only_in_the_channel_is_not_fatal(fake_pool, rule):
    in_guild = _without("send_tts_messages", "add_reactions")
    in_channel = _without("send_tts_messages")
    text = _strict(_Text, "bots", in_channel, guild_perms=in_guild, rule=rule)
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(
        _with_bot(_Guild([text]), in_guild), _Role()
    )

    assert {"send_messages", *THREAD_PERMS} <= _denied(text._existing)
    assert counts == ((0, 1) if rule == "guild" else (1, 0))


async def test_what_the_bot_holds_in_the_category_counts(fake_pool):
    in_category = _without("send_tts_messages")
    in_channel = _without("send_tts_messages", "send_messages")

    class _InCategory(_Text):
        category = _Category("news", bot_perms=in_category)

    rules = _strict(
        _InCategory, "rules", in_channel, guild_perms=in_category, rule="guild"
    )
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(_with_bot(_Guild([rules])), _Role())

    assert counts == (1, 0)
    assert "send_messages" in _denied(rules._existing)


async def test_a_failure_that_is_not_a_refusal_is_not_tried_again(fake_pool):
    in_guild = _without("send_tts_messages")
    calls = []

    class _Broken(_Text):
        async def set_permissions(self, role, *, overwrite=None, **kwargs):
            calls.append(overwrite)
            raise discord.HTTPException(
                types.SimpleNamespace(status=500, reason="test"), "nope"
            )

    broken = _Broken("rules", bot_perms=_without("send_messages"))
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(
        _with_bot(_Guild([broken]), in_guild), _Role()
    )

    assert counts == (0, 1)
    assert len(calls) == 1


async def test_a_manage_permissions_overwrite_lets_the_bot_deny_everything(fake_pool):
    perms = _without("send_tts_messages", "send_messages", "create_private_threads")
    staff = _strict(_Text, "staff", perms, guild_perms=perms, exempt=True)
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(_with_bot(_Guild([staff]), perms), _Role())

    assert counts == (1, 0)
    assert {"send_messages", *THREAD_PERMS} <= _denied(staff._existing)


async def test_each_side_holding_what_the_other_lacks_keeps_the_best(fake_pool, rule):
    """A reaction-only channel: send_messages in the guild, add_reactions here."""
    in_guild = _without("add_reactions", "send_tts_messages")
    in_channel = _without("send_messages", "send_tts_messages")
    text = _strict(_Text, "votes", in_channel, guild_perms=in_guild, rule=rule)
    cog = _sync_cog(fake_pool)

    await cog._sync_mute_overwrites(_with_bot(_Guild([text]), in_guild), _Role())

    kept = "send_messages" if rule == "guild" else "add_reactions"
    assert _denied(text._existing) == {kept, *THREAD_PERMS}


async def test_the_larger_deny_is_tried_first(fake_pool, rule):
    """One pass must reach the best deny: /mute and the listener run only once."""
    in_guild = _without("send_messages", "create_private_threads", "send_tts_messages")
    in_channel = _without("send_messages", "send_tts_messages")
    text = _strict(_Text, "general", in_channel, guild_perms=in_guild, rule=rule)
    cog = _sync_cog(fake_pool)

    await cog._sync_mute_overwrites(_with_bot(_Guild([text]), in_guild), _Role())

    missing = {"create_private_threads"} if rule == "guild" else set()
    expected = {"add_reactions", *THREAD_PERMS} - missing
    assert _denied(text._existing) == expected


async def test_a_refused_request_is_not_repeated_through_the_existing_deny(fake_pool):
    perms = _without("send_messages", "send_tts_messages")
    text = _strict(
        _Text,
        "general",
        perms,
        guild_perms=perms,
        existing=discord.PermissionOverwrite(send_messages=False),
    )
    cog = _sync_cog(fake_pool)

    await cog._sync_mute_overwrites(_with_bot(_Guild([text]), perms), _Role())

    assert text.refusals == 1


async def test_tts_never_costs_a_call_or_a_deny_that_matters(fake_pool, rule):
    in_guild = _without()
    in_channel = _without("send_tts_messages")
    text = _strict(_Text, "general", in_channel, guild_perms=in_guild, rule=rule)
    guild = _with_bot(_Guild([text]), in_guild)
    cog = _sync_cog(fake_pool)

    assert await cog._sync_mute_overwrites(guild, _Role()) == (1, 0)
    assert await cog._sync_mute_overwrites(guild, _Role()) == (0, 0)
    assert (len(text.applied), text.refusals) == (1, 0)


async def test_the_fallback_log_names_what_discord_accepted(fake_pool, rule, caplog):
    in_guild = _without("add_reactions")
    in_channel = _without("send_messages")
    text = _strict(_Text, "votes", in_channel, guild_perms=in_guild, rule=rule)
    cog = _sync_cog(fake_pool)

    with caplog.at_level("INFO"):
        await cog._sync_mute_overwrites(_with_bot(_Guild([text]), in_guild), _Role())

    left_out = "add_reactions" if rule == "guild" else "send_messages"
    assert f"accepted={rule} left_out={left_out}" in caplog.text


async def test_the_same_deny_is_never_sent_twice(fake_pool):
    calls = []

    class _Refusing(_Text):
        async def set_permissions(self, role, *, overwrite=None, **kwargs):
            calls.append(overwrite)
            raise discord.Forbidden(
                types.SimpleNamespace(status=403, reason="test"), "nope"
            )

    refusing = _Refusing("locked", bot_perms=_without())
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(
        _with_bot(_Guild([refusing]), _without()), _Role()
    )

    assert counts == (0, 1)
    assert len(calls) == 1


async def test_a_channel_the_bot_cannot_manage_costs_one_call(fake_pool):
    hidden = _strict(_Text, "hidden", discord.Permissions.none())
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(
        _with_bot(_Guild([hidden]), _without()), _Role()
    )

    assert counts == (0, 1)
    assert hidden.applied == []
    assert hidden.refusals == 1


async def test_a_channel_already_fully_muted_is_not_reported(fake_pool):
    text = _Text("hidden", bot_perms=discord.Permissions.none())
    text._existing = mute_perms.overwrite_for(text)
    cog = _sync_cog(fake_pool)

    counts = await cog._sync_mute_overwrites(_with_bot(_Guild([text])), _Role())

    assert counts == (0, 0)


async def test_an_administrator_and_unreadable_permissions_keep_the_full_shape(
    fake_pool,
):
    admin = _strict(_Text, "admin", discord.Permissions.all())
    unreadable = _Text("unreadable")
    guild = _with_bot(_Guild([admin, unreadable]), discord.Permissions.all())
    cog = _sync_cog(fake_pool)

    assert await cog._sync_mute_overwrites(guild, _Role()) == (2, 0)
    for channel in (admin, unreadable):
        assert _denied(channel.applied[-1][1]) == set(mute_perms.TEXT_DENIES)


async def test_a_new_channel_is_muted_by_a_bot_without_tts(rule):
    role = _Role()
    in_guild = _without("send_tts_messages")
    in_channel = _without("send_tts_messages", "add_reactions")
    channel = _strict(
        _Text, "brand-new", in_channel, guild_perms=in_guild, rule=rule
    )
    channel.guild = _with_bot(_RoleGuild([channel], role), in_guild)
    cog = _events_cog(role, {channel.guild.id: role.id})

    await cog.on_guild_channel_create(channel)

    assert channel.applied
    assert "send_messages" in _denied(channel.applied[-1][1])


# --- /mute says so when the role it just created does not silence everywhere --
async def _first_mute(monkeypatch, pool, channels):
    """Run the real ``mute`` on a server with no mute role; what was sent."""
    guild = _with_bot(_Guild(channels), discord.Permissions(manage_roles=True))
    guild.roles = []
    cases = []
    posted = []

    async def _create_case(_pool, _guild_id, user_id, _mod_id, action, _reason=None):
        cases.append((action, user_id))
        return 1

    async def _post_modlog(_guild, embed):
        posted.append(embed)

    monkeypatch.setattr(moderation.modactions, "create_case", _create_case)
    monkeypatch.setattr(moderation.modchecks, "hierarchy_error", lambda *_a, **_k: None)
    monkeypatch.setattr(
        moderation.role_audit, "refuse_dangerous_role", lambda *_a, **_k: False
    )
    cog = _sync_cog(pool, None)
    monkeypatch.setattr(cog, "_post_modlog", _post_modlog)

    added = []

    async def _add_roles(role, reason=None):
        added.append(role)

    user = types.SimpleNamespace(
        id=2, mention="<@2>", roles=[], add_roles=_add_roles
    )
    ctx = _Ctx(guild)
    ctx.author = types.SimpleNamespace(id=1, mention="<@1>")

    await cog.mute.callback(cog, ctx, user, reason="spam")

    assert len(added) == 1
    assert cases == [("mute", 2)]
    assert len(posted) == 1
    assert cog._mute_refusals == {}
    return ctx.sent


async def test_the_creating_mute_warns_about_channels_that_refused(
    monkeypatch, fake_pool
):
    refused = _strict(_Text, "rules", _without("send_messages"))
    ok = _strict(_Text, "general", _without())

    sent = await _first_mute(monkeypatch, fake_pool, [refused, ok])

    # Last, after the case embed (sent without content).
    assert sent[:2] == ["I created the role `Muted` for this server.", None]
    assert sent[-1].startswith("1 channel refused the change")


async def test_the_creating_mute_says_nothing_more_when_all_is_well(
    monkeypatch, fake_pool
):
    ok = _strict(_Text, "general", _without("send_tts_messages"))

    sent = await _first_mute(monkeypatch, fake_pool, [ok])

    assert not any(text and "refused" in text for text in sent)
    assert sent == ["I created the role `Muted` for this server.", None]


@pytest.mark.parametrize("wrong", [
    {"is_default": lambda: True}, {"managed": True},
    {"permissions": discord.Permissions(manage_messages=True)},
])
async def test_a_role_that_is_not_a_mute_role_is_never_muted_everywhere(fake_pool, wrong):
    """The website can name any role, and its mute is written in every channel."""
    role = _Role()
    for name, value in wrong.items():
        setattr(role, name, value)
    channel = _Text("general")
    guild = _RoleGuild([channel], role)
    channel.guild = guild
    ctx = _Ctx(guild)
    cog = _sync_cog(fake_pool, role.id)
    await cog.mutesync(cog, ctx)
    assert "ordinary role" in ctx.sent[0]
    await _events_cog(role, {guild.id: role.id}).on_guild_channel_create(channel)
    assert channel.applied == []
