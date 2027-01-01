"""Moderation and settings: small things that went wrong without saying so."""

import datetime
import types

import discord
import pytest

from cogs.community import announcements_store
from cogs.config import announcements, customcommands, rolemenus
from cogs.config.reactionroles import ReactionRoles
from cogs.config.twitch import Twitch
from cogs.moderation.automod import AutoMod
from cogs.moderation.automod_panel import AutoModPanel
from cogs.moderation.moderation import Moderation
from cogs.system.events import Events
from tools import settings

NOW = discord.utils.utcnow()
AGO = (NOW - datetime.timedelta(days=1)).replace(tzinfo=None)
LATER = (NOW + datetime.timedelta(days=1)).replace(tzinfo=None)


def _texts(view):
    return "\n".join(
        c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)
    )


# -- /clean -------------------------------------------------------------
class _Channel:
    """History newest first, read like discord.py's purge does."""

    def __init__(self, authors):
        self.history = [
            types.SimpleNamespace(author=types.SimpleNamespace(id=a)) for a in authors
        ]

    async def purge(self, *, limit, check, **kwargs):
        self.kwargs = kwargs
        return [m for m in self.history[:limit] if check(m)]


@pytest.mark.parametrize("num, deleted", [(3, 3), (10, 5)])
async def test_clean_counts_the_members_messages_not_the_channels(
    make_context, num, deleted
):
    channel = _Channel([1, 1, 7, 1, 7, 7, 1, 7, 7])
    ctx = make_context()
    ctx.channel, ctx.message = channel, object()

    await Moderation.clean.callback(None, ctx, num, types.SimpleNamespace(id=7))

    ((text,), _kwargs) = ctx.sends[-1]
    assert f"{deleted}/{num}" in text
    assert channel.kwargs["before"] is ctx.message
    assert channel.kwargs["oldest_first"] is False
    age = discord.utils.utcnow() - channel.kwargs["after"]
    assert datetime.timedelta(days=13) < age <= datetime.timedelta(days=14, minutes=1)


async def test_clean_zero_is_refused(make_context):
    ctx = make_context()
    await Moderation.clean.callback(None, ctx, 0, types.SimpleNamespace(id=7))
    assert "Invalid amount" in ctx.sends[0][0][0]


async def test_massban_asks_for_what_discord_asks_for(make_context):
    ctx = make_context(guild=object())
    ctx.bot_permissions = discord.Permissions(ban_members=True)
    ctx.permissions = discord.Permissions(ban_members=True)
    with pytest.raises(discord.ext.commands.BotMissingPermissions) as refused:
        for check in Moderation.massban.checks:
            check(ctx)
    assert refused.value.missing_permissions == ["manage_guild"]


# -- a mute lifted by hand ----------------------------------------------
MUTED = types.SimpleNamespace(id=99)


def _events(fake_pool, *, role=MUTED):
    guild = types.SimpleNamespace(
        id=42, get_role=lambda rid: role if rid == 99 else None
    )
    cog = object.__new__(Events)
    cog.bot = types.SimpleNamespace(db_pool=fake_pool, muteroles={42: 99})
    return cog, guild


def _member(guild, *roles):
    return types.SimpleNamespace(
        id=7, guild=guild, get_role=lambda rid: MUTED if rid in roles else None
    )


@pytest.mark.parametrize(
    "before, after, role, forgotten",
    [
        ((99,), (), MUTED, True),
        ((), (99,), MUTED, False),
        ((99,), (99,), MUTED, False),
        ((99,), (), None, False),  # the role was deleted
    ],
)
async def test_the_mute_role_taken_off_by_hand_ends_the_mute(
    fake_pool, before, after, role, forgotten
):
    cog, guild = _events(fake_pool, role=role)
    await cog.on_member_update(_member(guild, *before), _member(guild, *after))
    assert [args for _m, _q, args in fake_pool.calls] == ([(42, 7)] if forgotten else [])


@pytest.mark.parametrize("change, forgotten", [("before", True), ("after", False)])
async def test_the_audit_log_tells_it_for_an_uncached_member(fake_pool, change, forgotten):
    cog, guild = _events(fake_pool)
    diff = {"before": types.SimpleNamespace(), "after": types.SimpleNamespace()}
    diff[change].roles = [types.SimpleNamespace(id=99)]
    entry = types.SimpleNamespace(
        action=discord.AuditLogAction.member_role_update,
        guild=guild,
        target=types.SimpleNamespace(id=7),
        changes=types.SimpleNamespace(**diff),
    )
    await cog.on_audit_log_entry_create(entry)
    assert bool(fake_pool.calls) is forgotten


async def test_a_mute_given_back_on_return_is_logged(fake_pool, monkeypatch):
    cog, guild = _events(fake_pool)
    fake_pool.fetchval_return = 7
    posted = []

    async def post_action(_guild, embed):
        posted.append(embed.description)

    async def add_roles(*_args, **_kwargs):
        return None

    async def english(*_args):
        return "en"

    monkeypatch.setattr("cogs.system.events.i18n.resolve_guild_locale", english)
    monkeypatch.setattr(
        "cogs.system.events.role_audit.refuse_dangerous_role", lambda *a, **k: False
    )
    monkeypatch.setattr(
        "cogs.system.events.modchecks.bot_can_assign_role", lambda *_a: True
    )
    cog.bot.get_cog = lambda _name: types.SimpleNamespace(post_action=post_action)
    member = _member(guild)
    member.mention, member.add_roles = "<@7>", add_roles

    await cog._remute(member)

    assert len(posted) == 1 and "<@7>" in posted[0]


# -- /automod panel -----------------------------------------------------
@pytest.mark.parametrize(
    "ok, rules, synced, warned",
    [
        (True, [5], None, False),  # in place: nothing to redo
        (True, [], True, False),  # deleted in Discord: put back
        (False, [], False, True),  # still refused: said
    ],
)
async def test_the_automod_panel_checks_the_rule_before_saying_enabled(
    make_context, monkeypatch, ok, rules, synced, warned
):
    blob = {
        AutoMod.FILTER_RULE_KEY: 5,
        AutoMod.SYNC_STATE_KEY: {"ok": ok},
        "antiinvite": True,
    }
    syncs = []

    async def get_guild(_pool, _gid, key, default=None):
        return blob.get(key, default)

    async def fetch_rules():
        return [types.SimpleNamespace(id=i, name="x", enabled=True) for i in rules]

    async def sync(_guild):
        syncs.append(1)
        return synced

    async def no_row(_gid):
        return None

    monkeypatch.setattr(settings, "get_guild", get_guild)
    cog = AutoMod(types.SimpleNamespace(db_pool=object()))
    cog.sync_native_filters, cog.get_settings = sync, no_row
    guild = types.SimpleNamespace(
        id=1, name="g", fetch_automod_rules=fetch_rules, get_role=None, get_channel=None
    )
    ctx = make_context(guild=guild)

    await cog._open_panel(ctx)

    panel = ctx.sends[0][1]["view"]
    assert isinstance(panel, AutoModPanel)
    assert len(syncs) == (synced is not None)
    assert ("could not be updated" in _texts(panel)) is warned


@pytest.mark.parametrize(
    "before, ok, clicked, draws",
    [
        (True, True, False, 2),
        (False, False, False, 2),
        (False, True, False, 1),
        (True, True, True, 1),  # another click already drew a newer panel
    ],
)
async def test_the_automod_warning_follows_an_exemption_change(
    make_interaction, monkeypatch, before, ok, clicked, draws
):
    shown = []

    async def refresh(_interaction, _message, view):
        shown.append(view)

    async def quiet(*_args):
        return None

    async def sync(_guild):
        if clicked:
            shown[-1].stop()
        return ok

    monkeypatch.setattr("cogs.moderation.automod_panel._refresh_layout", refresh)
    monkeypatch.setattr(settings, "set_guild", quiet)
    cog = AutoMod(types.SimpleNamespace(db_pool=object()))
    cog.sync_native_filters = sync
    state = {
        "link": True, "invite": False, "spam": False, "kw": False, "nspam": False,
        "nmention": False, "action": "warn", "exempt_roles": [], "exempt_channels": [],
        "refused": before,
    }
    guild = types.SimpleNamespace(
        id=1, name="g", get_role=lambda _r: None, get_channel=lambda _c: None
    )
    panel = AutoModPanel(cog, guild, 1, state)
    panel.message = None

    await panel.set_exempt(make_interaction(), "roles", [5])

    assert len(shown) == draws
    if not clicked:
        assert ("could not be updated" in _texts(shown[-1])) is not ok


# -- custom commands ----------------------------------------------------
def test_every_custom_command_can_be_picked():
    names = {f"cmd{i:02}": {"type": "text", "content": "x"} for i in range(50)}
    cog = types.SimpleNamespace(_uses={})
    panel = customcommands.CustomCommandsPanel(
        cog, types.SimpleNamespace(id=1), 1, names, selected="cmd40"
    )
    selects = [c for c in panel.children if isinstance(c, discord.ui.Select)]
    assert {o.value for s in selects for o in s.options} == set(names)
    assert [o.value for s in selects for o in s.options if o.default] == ["cmd40"]
    assert "30 more" in panel.build_embed().fields[0].value


@pytest.mark.parametrize("count", [0, 1, 25])
def test_one_menu_is_enough_up_to_25(count):
    names = {f"c{i}": {"type": "text"} for i in range(count)}
    panel = customcommands.CustomCommandsPanel(
        types.SimpleNamespace(_uses={}), types.SimpleNamespace(id=1), 1, names
    )
    assert sum(isinstance(c, discord.ui.Select) for c in panel.children) == 1


# -- scheduled announcements --------------------------------------------
def _announcement(rid=1, **changes):
    return {
        "id": rid, "channel_id": 9, "recurrence": "none", "enabled": False,
        "next_run_at": None, "failures": 0, "last_error": None, "timezone": "UTC",
        "local_time": AGO, "embed": {"title": "Hello"}, **changes,
    }


@pytest.mark.parametrize(
    "changes, finished",
    [
        ({}, True),
        ({"local_time": LATER}, False),  # paused before its time
        ({"recurrence": "daily"}, False),
        ({"enabled": True}, False),
        ({"timezone": "Not/AZone"}, False),
    ],
)
def test_only_a_one_time_announcement_already_past_is_finished(changes, finished):
    assert announcements_store.is_finished(_announcement(**changes)) is finished


def test_the_manager_says_finished_and_never_archives_it(monkeypatch):
    monkeypatch.setattr(announcements, "max_for_guild", lambda *_args: 1)
    rows = [
        _announcement(1),
        _announcement(2, last_error="forbidden", failures=1),
        _announcement(3, recurrence="daily", enabled=True, next_run_at=NOW),
        _announcement(4, recurrence="daily"),
    ]
    panel = announcements.ScheduledPanel(
        types.SimpleNamespace(bot=None), types.SimpleNamespace(id=3), 1, rows
    )
    lines = panel.build_embed().description.split("\n")
    assert [line[2] for line in lines] == ["3", "4", "2", "1"]
    assert "archived" not in lines[0]
    assert "paused" in lines[1]
    assert "not sent" in lines[2] and "already past" in lines[3]


def test_a_long_greek_embed_is_measured_in_bytes():
    row = _announcement(
        channel_id=9, author_id=5, guild_id=3, content=None, role_id=None,
        embed={"description": "\u03b1" * 4000},
    )
    announcements_store.validate(row)
    row["embed"] = {"description": "\u3042" * 6000}
    with pytest.raises(announcements_store.AnnouncementEmbedError):
        announcements_store.validate(row)


# -- /twitch ------------------------------------------------------------
async def test_a_stream_that_reconnects_is_announced_once(fake_pool, monkeypatch):
    cog = Twitch(types.SimpleNamespace(db_pool=fake_pool))
    fake_pool.fetchrow_return = {"channel_id": 0}
    sent, roles = [], []

    async def send(**kwargs):
        sent.append(kwargs)
        if len(sent) == 1:
            raise RuntimeError("missing permission")

    async def config(_gid):
        return {"enabled": True, "channel_id": 9}

    async def assign(member, _config):
        roles.append(member.id)

    async def english(*_args):
        return "en"

    monkeypatch.setattr("cogs.config.twitch.i18n.resolve_guild_locale", english)
    cog.get_config, cog._assign_role = config, assign
    cog._compose = lambda *_args: ("live", None)
    channel = types.SimpleNamespace(send=send)
    guild = types.SimpleNamespace(id=1, get_channel=lambda _cid: channel)

    for member_id in (7, 7, 7, 8):
        member = types.SimpleNamespace(id=member_id, guild=guild)
        await cog._on_go_live(member, None)

    assert len(sent) == 3  # the failed one again, then one per member
    assert roles == [7, 7, 7, 8]  # the role is always given back


# -- /rolemenu ----------------------------------------------------------
async def test_changing_the_roles_keeps_what_was_set_on_the_others(
    make_interaction, monkeypatch
):
    monkeypatch.setattr(
        rolemenus.modchecks, "self_assignable_role_error", lambda *_args: None
    )
    kept = {"role_id": 1, "label": "Red", "emoji": "X", "description": "d", "temp_seconds": 60}
    draft = {"options": [kept, {"role_id": 2, "label": "Old"}]}

    async def rerender(_interaction):
        return None

    owner = types.SimpleNamespace(draft=draft, guild=None, _rerender=rerender)
    values = [types.SimpleNamespace(id=1, name="Red"), types.SimpleNamespace(id=3, name="New")]
    picker = types.SimpleNamespace(_owner=owner, values=values)

    await rolemenus._RolePicker.callback(picker, make_interaction())

    assert draft["options"][0] == kept
    assert [o["role_id"] for o in draft["options"]] == [1, 3]


# -- /reactionrole ------------------------------------------------------
async def test_a_renamed_custom_emoji_still_gives_the_role(fake_pool, make_context):
    old, new = "<:old:123456789012345678>", "<:new:123456789012345678>"
    fake_pool.fetch_return = [{"message_id": 5, "emoji": old, "role_id": 8}]
    cog = ReactionRoles(types.SimpleNamespace(db_pool=fake_pool))
    await cog.cog_load()
    assert cog.cache == {(5, "123456789012345678"): 8}
    guild = types.SimpleNamespace(id=1)

    fake_pool.execute_return = "DELETE 1"
    ctx = make_context(guild=guild)
    await ReactionRoles.reactionrole_remove.callback(cog, ctx, "5", new)

    assert fake_pool.calls[-1][2] == (5, [old], 1)
    assert cog.cache == {}
