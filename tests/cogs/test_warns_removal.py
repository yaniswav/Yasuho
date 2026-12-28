"""Warn removal (``delwarn`` and the ``/warnings`` Remove button) is guarded and logged.

Both paths used to be gated only by ``kick_members``: a moderator could clear
their own warns (and with them the escalation count), or the warns a senior
admin gave someone ranked above them, and nothing reached the mod-log. Removal
now runs the same ``modchecks`` hierarchy check ``warn`` runs - the button
re-checks the target's live membership at click time - and every successful
removal posts an entry to the mod-log.

Pure fakes only - no Discord, DB or network.
"""

import datetime
import types

import discord

from conftest import Record

from cogs.moderation.warns import WarningsView, Warns


class _Role:
    def __init__(self, position):
        self.position = position

    def __ge__(self, other):
        return self.position >= other.position


class _Member:
    def __init__(self, uid, top_pos):
        self.id = uid
        self.top_role = _Role(top_pos)
        self.mention = f"<@{uid}>"
        self.display_avatar = types.SimpleNamespace(url="https://example.test/a.png")

    def __str__(self):
        return f"member-{self.id}"


class _Guild:
    def __init__(self, cached=(), server_side=(), owner_id=100, bot_top=50, events=None):
        self.id = 10
        self.events = events if events is not None else []
        self.owner_id = owner_id
        self.me = types.SimpleNamespace(top_role=_Role(bot_top))
        self._cached = {m.id: m for m in cached}
        self._server_side = {m.id: m for m in server_side}
        self.fetches = []

    def get_member(self, uid):
        return self._cached.get(uid)

    async def fetch_member(self, uid):
        self.fetches.append(uid)
        self.events.append("fetch_member")
        if uid in self._server_side:
            return self._server_side[uid]
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="gone"), "gone")


class _ModLog:
    def __init__(self):
        self.posts = []

    async def post_action(self, guild, embed):
        self.posts.append(embed)
        guild.events.append("modlog")


class _Bot:
    def __init__(self, pool):
        self.db_pool = pool
        self.modlog = _ModLog()

    def get_cog(self, name):
        return self.modlog if name == "ModLog" else None


class _Ctx:
    def __init__(self, author, guild):
        self.author = author
        self.guild = guild
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _removal_row(removed=1, remaining=0):
    return Record(removed_count=removed, warns_count=remaining)


# ---------------------------------------------------------------------------
# delwarn
# ---------------------------------------------------------------------------
async def test_delwarn_refuses_self(fake_pool):
    mod = _Member(5, top_pos=10)
    ctx = _Ctx(mod, _Guild(cached=[mod]))
    cog = Warns(_Bot(fake_pool))

    await Warns.delwarn.callback(cog, ctx, mod, 2)

    assert fake_pool.calls == []
    assert "yourself" in ctx.sent[-1][0][0]
    assert cog.bot.modlog.posts == []


async def test_delwarn_refuses_higher_ranked_member(fake_pool):
    mod = _Member(5, top_pos=10)
    target = _Member(2, top_pos=20)
    ctx = _Ctx(mod, _Guild(cached=[mod, target]))
    cog = Warns(_Bot(fake_pool))

    await Warns.delwarn.callback(cog, ctx, target, 1)

    assert fake_pool.calls == []
    assert "role is equal to or above yours" in ctx.sent[-1][0][0]


async def test_delwarn_ignores_the_bots_rank(fake_pool):
    # A warn is only a database row: the owner can clear the warns of a member
    # ranked above the bot, and so can a moderator who outranks them.
    owner = _Member(100, top_pos=99)
    mod = _Member(5, top_pos=90)
    target = _Member(2, top_pos=80)
    for author in (owner, mod):
        pool = type(fake_pool)()
        pool.fetchrow_return = _removal_row(removed=1, remaining=0)
        ctx = _Ctx(author, _Guild(cached=[owner, mod, target], bot_top=50))
        cog = Warns(_Bot(pool))

        await Warns.delwarn.callback(cog, ctx, target, 1)

        assert sum("DELETE" in query for _kind, query, _args in pool.calls) == 1
        assert len(cog.bot.modlog.posts) == 1


async def test_delwarn_removes_and_posts_modlog(fake_pool):
    mod = _Member(5, top_pos=10)
    target = _Member(2, top_pos=1)
    ctx = _Ctx(mod, _Guild(cached=[mod, target]))
    cog = Warns(_Bot(fake_pool))
    fake_pool.fetchrow_return = _removal_row(removed=1, remaining=2)

    await Warns.delwarn.callback(cog, ctx, target, 1)

    assert sum("DELETE" in query for _kind, query, _args in fake_pool.calls) == 1
    [embed] = cog.bot.modlog.posts
    assert "<@2>" in embed.description
    assert any(f.value == "<@5>" for f in embed.fields)


# ---------------------------------------------------------------------------
# WarningsView Remove button
# ---------------------------------------------------------------------------
def _warn(case_number):
    return Record(
        case_number=case_number,
        reason="spam",
        moderator_id=7,
        created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
    )


def _view(fake_pool, guild, target, clicker):
    cog = Warns(_Bot(fake_pool))
    view = WarningsView(cog, guild, target, [_warn(3), _warn(1)], clicker.id)
    view.selected = 3
    return view


def _click(make_interaction, clicker, events=None):
    interaction = make_interaction(user_id=clicker.id)
    interaction.user = clicker
    interaction.original_edits = []
    events = events if events is not None else []
    defer = interaction.response.defer

    async def _defer(*args, **kwargs):
        events.append("defer")
        await defer(*args, **kwargs)

    async def _edit_original_response(*args, **kwargs):
        interaction.original_edits.append((args, kwargs))

    interaction.response.defer = _defer
    interaction.edit_original_response = _edit_original_response
    return interaction


async def test_remove_button_refuses_own_warns(fake_pool, make_interaction):
    mod = _Member(5, top_pos=10)
    view = _view(fake_pool, _Guild(cached=[mod]), mod, mod)
    interaction = _click(make_interaction, mod)

    await view.remove_warn.callback(interaction)

    assert fake_pool.calls == []
    assert "yourself" in interaction.followups[-1][0][0]
    assert view.cog.bot.modlog.posts == []


async def test_remove_button_refuses_higher_ranked_target(fake_pool, make_interaction):
    mod = _Member(5, top_pos=10)
    target = _Member(2, top_pos=20)
    # Uncached at click time: the live membership is fetched, not assumed.
    guild = _Guild(cached=[mod], server_side=[target])
    view = _view(fake_pool, guild, target, mod)
    interaction = _click(make_interaction, mod)

    await view.remove_warn.callback(interaction)

    assert guild.fetches == [2]
    assert fake_pool.calls == []
    assert "role is equal to or above yours" in interaction.followups[-1][0][0]


async def test_remove_button_removes_and_posts_modlog(fake_pool, make_interaction):
    mod = _Member(5, top_pos=10)
    target = _Member(2, top_pos=1)
    view = _view(fake_pool, _Guild(cached=[mod, target]), target, mod)
    fake_pool.fetchrow_return = _removal_row(removed=1, remaining=1)
    interaction = _click(make_interaction, mod)

    await view.remove_warn.callback(interaction)

    assert len(fake_pool.calls) == 1
    assert [w["case_number"] for w in view.warns] == [1]
    [embed] = view.cog.bot.modlog.posts
    assert "#3" in embed.description and "<@2>" in embed.description
    assert len(interaction.original_edits) == 1


async def test_remove_button_ignores_the_bots_rank(fake_pool, make_interaction):
    owner = _Member(100, top_pos=99)
    target = _Member(2, top_pos=80)  # above the bot (50)
    view = _view(fake_pool, _Guild(cached=[owner, target], bot_top=50), target, owner)
    fake_pool.fetchrow_return = _removal_row(removed=1, remaining=1)
    interaction = _click(make_interaction, owner)

    await view.remove_warn.callback(interaction)

    assert len(fake_pool.calls) == 1
    assert len(view.cog.bot.modlog.posts) == 1


async def test_remove_button_answers_before_fetch_and_modlog(fake_pool, make_interaction):
    # The live-membership fetch and the mod-log post are round trips: the
    # interaction must be acknowledged before either, or the 3 s window lapses.
    events = []
    mod = _Member(5, top_pos=10)
    target = _Member(2, top_pos=1)
    guild = _Guild(cached=[mod], server_side=[target], events=events)
    view = _view(fake_pool, guild, target, mod)
    fake_pool.fetchrow_return = _removal_row(removed=1, remaining=1)
    interaction = _click(make_interaction, mod, events)

    await view.remove_warn.callback(interaction)

    assert events == ["defer", "fetch_member", "modlog"]


async def test_remove_button_allows_target_who_left(fake_pool, make_interaction):
    mod = _Member(5, top_pos=10)
    gone = _Member(2, top_pos=99)  # stale object; no longer in the guild
    view = _view(fake_pool, _Guild(cached=[mod]), gone, mod)
    fake_pool.fetchrow_return = _removal_row(removed=1, remaining=1)
    interaction = _click(make_interaction, mod)

    await view.remove_warn.callback(interaction)

    assert len(fake_pool.calls) == 1
    assert len(view.cog.bot.modlog.posts) == 1


# ---------------------------------------------------------------------------
# Reason length: refused at input, clipped in the list
# ---------------------------------------------------------------------------
async def test_warn_refuses_an_over_long_reason_before_recording(fake_pool):
    from tools import modchecks

    guild = _Guild()
    target = _Member(2, top_pos=5)
    ctx = _Ctx(_Member(1, top_pos=20), guild)
    cog = Warns(_Bot(fake_pool))

    await Warns.warn.callback(
        cog, ctx, target, reason="x" * (modchecks.MAX_REASON_LENGTH + 1)
    )

    assert fake_pool.calls == []
    assert "too long" in ctx.sent[-1][0][0]


def _long_warn(case_number, length):
    return Record(
        case_number=case_number,
        reason="w" * length,
        moderator_id=7,
        created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
    )


async def test_warnings_list_clips_long_reasons_to_fit_the_embed(fake_pool):
    """Ten reasons near the input cap, or one long legacy row, would overrun
    the 4096-character description and break the whole page."""
    warns = [_long_warn(i, 1000) for i in range(1, 10)] + [_long_warn(10, 5000)]
    member = _Member(2, top_pos=5)
    view = WarningsView(Warns(_Bot(fake_pool)), _Guild(), member, warns, 1)

    description = view.embed().description

    assert len(description) <= 4096
    assert description.count("w...") == 10
