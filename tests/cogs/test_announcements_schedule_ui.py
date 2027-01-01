"""The /announce builder schedules through the scheduled-announcement engine,
and /announcements manages what is scheduled."""

import datetime
import types

import discord

from cogs.community.announcements_store import render
from cogs.config import announcements
from cogs.config.announcements import AnnouncePanel, ScheduledPanel


class _Store:
    def __init__(self, rows=()):
        self.created = []
        self.rows = [dict(r) for r in rows]
        self.enabled_calls = []
        self.deleted = []

    async def create(self, guild_id, channel_id, author_id, **kwargs):
        self.created.append((guild_id, channel_id, author_id, kwargs))

    async def list_for_guild(self, guild_id):
        return list(self.rows)

    async def set_enabled(self, guild_id, announcement_id, enabled):
        self.enabled_calls.append((announcement_id, enabled))
        for row in self.rows:
            if row["id"] == announcement_id:
                row["enabled"] = enabled

    async def delete(self, guild_id, announcement_id):
        self.deleted.append(announcement_id)
        self.rows = [r for r in self.rows if r["id"] != announcement_id]


class _Response:
    def __init__(self):
        self.sent = []
        self.edits = []
        self._done = False

    def is_done(self):
        return self._done

    async def send_message(self, *args, **kwargs):
        self._done = True
        self.sent.append((args, kwargs))

    async def edit_message(self, **kwargs):
        self._done = True
        self.edits.append(kwargs)

    async def defer(self, **kwargs):
        self._done = True


class _Followup:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _setup(store):
    perms = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
    channel = types.SimpleNamespace(
        id=9, mention="<#9>", permissions_for=lambda _m: perms
    )
    guild = types.SimpleNamespace(
        id=3, name="G", member_count=5, me=object(),
        get_channel=lambda cid: channel if cid == 9 else None,
        get_role=lambda rid: None,
    )
    engine = types.SimpleNamespace(store=store)
    bot = types.SimpleNamespace(get_cog=lambda name: engine)
    cog = types.SimpleNamespace(bot=bot)
    return cog, guild, channel


async def test_schedule_hands_the_draft_to_the_engine_in_its_time_zone():
    store = _Store()
    cog, guild, _channel = _setup(store)
    draft = {"embed": {"title": "Movie night"}, "channel_id": None, "role_id": None}
    panel = AnnouncePanel(cog, guild, 1, draft)
    draft["channel_id"] = 9  # picked in the channel select
    interaction = types.SimpleNamespace(
        user=types.SimpleNamespace(id=42), response=_Response(), followup=_Followup()
    )
    zone = datetime.timezone(datetime.timedelta(hours=1))
    when = datetime.datetime(2030, 1, 6, 21, 0, tzinfo=zone)

    await panel.schedule(interaction, when, "weekly", "Europe/Paris")

    ((guild_id, channel_id, author_id, kwargs),) = store.created
    assert (guild_id, channel_id, author_id) == (3, 9, 42)
    assert kwargs["local_time"] == datetime.datetime(2030, 1, 6, 21, 0)
    assert kwargs["timezone"] == "Europe/Paris"
    assert kwargs["recurrence"] == "weekly"
    assert kwargs["embed"] == {"title": "Movie night"}
    # Acknowledged before the database write, answered by a followup.
    assert interaction.response.is_done()
    assert interaction.followup.sent[0][1]["ephemeral"] is True


def test_the_engine_renders_builder_placeholders_at_fire_time():
    row = {"embed": {"description": "{members} members in {server}"},
           "role_id": None, "content": None}
    guild = types.SimpleNamespace(name="Cafe", member_count=1234)
    _content, embed, _mentions = render(row, guild, None)
    assert embed.description == "1,234 members in Cafe"


def _row(rid, *, enabled=True):
    return {
        "id": rid, "channel_id": 9, "recurrence": "daily", "enabled": enabled,
        "next_run_at": discord.utils.utcnow(), "failures": 0,
        "embed": {"title": "Hello"},
    }


async def test_manager_lists_pauses_and_deletes():
    store = _Store([_row(1), _row(2)])
    cog, guild, _channel = _setup(store)
    panel = ScheduledPanel(cog, guild, 1, store.rows, selected=2)
    assert "`#1`" in panel.build_embed().description

    message_edits = []

    async def _edit(**kwargs):
        message_edits.append(kwargs)

    panel.message = types.SimpleNamespace(edit=_edit)
    interaction = types.SimpleNamespace(response=_Response())
    await panel._toggle(interaction)
    assert store.enabled_calls == [(2, False)]

    panel2 = ScheduledPanel(cog, guild, 1, store.rows, selected=2)
    panel2.message = panel.message
    await panel2._delete(types.SimpleNamespace(response=_Response()))
    assert store.deleted == [2]


def test_an_empty_manager_points_at_the_builder():
    cog, guild, _channel = _setup(_Store())
    panel = ScheduledPanel(cog, guild, 1, [])
    assert "/announce" in panel.build_embed().description
    assert panel.children == []


def test_repeat_choices_match_the_engine():
    from cogs.community.announcements_schedule import RECURRENCES

    assert {value for value, _label in announcements.REPEAT_CHOICES} == RECURRENCES


def test_fifty_schedules_are_all_reachable_through_two_selects():
    rows = [_row(i) for i in range(1, 51)]
    cog, guild, _channel = _setup(_Store(rows))
    panel = ScheduledPanel(cog, guild, 1, rows)
    selects = [c for c in panel.children if isinstance(c, discord.ui.Select)]
    values = [o.value for s in selects for o in s.options]
    assert len(selects) == 2 and len(values) == 50
    assert len(panel.build_embed().description) <= 4096


async def test_the_manager_rechecks_manage_server_on_every_click():
    cog, guild, _channel = _setup(_Store([_row(1)]))
    panel = ScheduledPanel(cog, guild, 1, [_row(1)])
    demoted = types.SimpleNamespace(
        user=types.SimpleNamespace(id=1, guild_permissions=discord.Permissions.none()),
        response=_Response(), locale=None, guild_locale=None, guild=guild, client=None,
    )
    assert await panel.interaction_check(demoted) is False
    assert demoted.response.sent[0][1]["ephemeral"] is True


def test_a_malformed_stored_embed_is_a_value_error_not_a_crash():
    import pytest

    from cogs.community.announcements_store import render_embed

    for bad in ({"title": "x", "author": "not an object"},
                {"description": "x" * 4096, "footer": {"text": "y" * 2048}}):
        with pytest.raises(ValueError):
            render_embed(bad)


async def test_schedule_over_the_limit_is_refused_ephemerally_with_the_limit():
    from cogs.community.announcements_store import AnnouncementLimitReached

    store = _Store()

    async def _full(*args, **kwargs):
        raise AnnouncementLimitReached("Announcement limit reached")

    store.create = _full
    cog, guild, _channel = _setup(store)
    draft = {"embed": {"title": "x"}, "channel_id": None, "role_id": None}
    panel = AnnouncePanel(cog, guild, 1, draft)
    draft["channel_id"] = 9
    interaction = types.SimpleNamespace(
        user=types.SimpleNamespace(id=42), response=_Response(), followup=_Followup()
    )
    when = datetime.datetime(2030, 1, 6, 21, 0, tzinfo=datetime.timezone.utc)

    await panel.schedule(interaction, when, "none", "UTC")

    ((args, kwargs),) = interaction.followup.sent
    assert "limit of 3" in args[0]
    assert kwargs["ephemeral"] is True


async def test_manager_marks_rows_past_the_limit_archived_and_refuses_resume():
    from cogs.community.announcements_store import AnnouncementArchived

    rows = [_row(i) for i in range(1, 6)]
    store = _Store(rows)
    cog, guild, _channel = _setup(store)
    panel = ScheduledPanel(cog, guild, 1, store.rows, selected=5)
    lines = panel.build_embed().description.splitlines()
    assert "archived" not in lines[2] and "archived" in lines[3] and "archived" in lines[4]

    async def _refuse(*args):
        raise AnnouncementArchived("Announcement archived over the limit")

    store.set_enabled = _refuse
    interaction = types.SimpleNamespace(
        user=types.SimpleNamespace(id=42), response=_Response()
    )
    await panel._toggle(interaction)
    ((args, kwargs),) = interaction.response.sent
    assert "over its limit of 3" in args[0] and kwargs["ephemeral"] is True


# -- /announce acts on the invoker's behalf: their channel and ping rights ----


class _Role:
    def __init__(self, rid, *, mentionable=False, default=False):
        self.id = rid
        self.mention = "@everyone" if default else f"<@&{rid}>"
        self.mentionable = mentionable
        self._default = default

    def is_default(self):
        return self._default


def _member(mid, *, mention_everyone=False):
    return types.SimpleNamespace(
        id=mid,
        guild_permissions=discord.Permissions(mention_everyone=mention_everyone),
    )


def _invoker_setup(*, user_perms, roles=(), bot_mention_everyone=True):
    """A guild where the bot may post (and ping) everywhere and the invoker's
    channel permissions are ``user_perms``."""
    store = _Store()
    cog, guild, channel = _setup(store)
    bot_perms = discord.Permissions(
        view_channel=True, send_messages=True, embed_links=True,
        mention_everyone=bot_mention_everyone,
    )
    guild.me = _member(0, mention_everyone=bot_mention_everyone)
    channel.permissions_for = lambda m: bot_perms if m is guild.me else user_perms
    channel.sent = []

    async def _send(**kwargs):
        channel.sent.append(kwargs)

    channel.send = _send
    by_id = {r.id: r for r in roles}
    guild.get_role = by_id.get
    return store, cog, guild, channel


def _invoker_interaction(user):
    return types.SimpleNamespace(user=user, response=_Response(), followup=_Followup())


def _panel(cog, guild, embed, role_id=None):
    # Picked after construction, as in the selects: the fakes are not real
    # channels / roles, so they can't be the selects' default values.
    draft = {"embed": embed, "channel_id": None, "role_id": None}
    panel = AnnouncePanel(cog, guild, 1, draft)
    draft["channel_id"], draft["role_id"] = 9, role_id
    return panel


_POSTER = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)


async def test_send_refuses_a_channel_the_invoker_cannot_post_embeds_in():
    for perms in (
        discord.Permissions(view_channel=True, embed_links=True),
        discord.Permissions(view_channel=True, send_messages=True),
        discord.Permissions(send_messages=True, embed_links=True),
    ):
        _store, cog, guild, channel = _invoker_setup(user_perms=perms)
        panel = _panel(cog, guild, {"title": "Rules"})
        interaction = _invoker_interaction(_member(1))

        await panel.send(interaction)

        assert channel.sent == []
        ((args, kwargs),) = interaction.response.sent
        assert "<#9>" in args[0] and kwargs["ephemeral"] is True


async def test_schedule_refuses_a_channel_the_invoker_cannot_post_in():
    store, cog, guild, _channel = _invoker_setup(
        user_perms=discord.Permissions(view_channel=True, embed_links=True)
    )
    panel = _panel(cog, guild, {"title": "Rules"})
    interaction = _invoker_interaction(_member(1))
    when = datetime.datetime(2030, 1, 6, 21, 0, tzinfo=datetime.timezone.utc)

    await panel.schedule(interaction, when, "daily", "UTC")

    assert store.created == []
    assert interaction.response.sent[0][1]["ephemeral"] is True


class _PingSelectUnderTest(announcements._PingRoleSelect):
    """The real callback with ``values`` fed by the test (a subclass, so the
    read-only property is not patched onto the shared class)."""

    def __init__(self, panel, chosen):
        self._owner = panel
        self._chosen = chosen

    @property
    def values(self):
        return self._chosen


def _ping_panel(roles):
    _store, cog, guild, _channel = _invoker_setup(user_perms=_POSTER, roles=roles)
    panel = _panel(cog, guild, {"title": "x"})
    panel.rerendered = 0

    async def _rerender(interaction):
        panel.rerendered += 1

    panel._rerender = _rerender
    return panel


async def test_ping_select_refuses_a_role_the_invoker_could_not_ping():
    hidden = _Role(77, mentionable=False)
    everyone = _Role(3, mentionable=True, default=True)
    for role, user in (
        (hidden, _member(1)),
        (everyone, _member(1, mention_everyone=True)),
    ):
        panel = _ping_panel([role])
        interaction = _invoker_interaction(user)

        await _PingSelectUnderTest(panel, [role]).callback(interaction)

        assert panel.draft["role_id"] is None and panel.rerendered == 0
        ((args, kwargs),) = interaction.response.sent
        assert args[0] == "You can't ping that role." and kwargs["ephemeral"] is True


async def test_ping_select_accepts_a_mentionable_role_or_mention_everyone_on_both_sides():
    for role, user in (
        (_Role(77, mentionable=True), _member(1)),
        (_Role(78, mentionable=False), _member(1, mention_everyone=True)),
    ):
        panel = _ping_panel([role])
        await _PingSelectUnderTest(panel, [role]).callback(_invoker_interaction(user))
        assert panel.draft["role_id"] == role.id and panel.rerendered == 1


async def test_send_rechecks_the_stored_role_against_the_invoker():
    hidden = _Role(77, mentionable=False)
    _store, cog, guild, channel = _invoker_setup(user_perms=_POSTER, roles=[hidden])
    panel = _panel(cog, guild, {"title": "x"}, role_id=77)
    interaction = _invoker_interaction(_member(1))

    await panel.send(interaction)

    assert channel.sent == []
    assert interaction.response.sent[0][0][0] == "You can't ping that role."


async def test_send_pings_only_the_role_never_everyone():
    role = _Role(77, mentionable=True)
    _store, cog, guild, channel = _invoker_setup(user_perms=_POSTER, roles=[role])
    panel = _panel(cog, guild, {"title": "x"}, role_id=77)

    async def _finish(interaction, message):
        pass

    panel._finish = _finish
    await panel.send(_invoker_interaction(_member(1)))

    (kwargs,) = channel.sent
    allowed = kwargs["allowed_mentions"]
    assert kwargs["content"] == "<@&77>"
    assert allowed.everyone is False and allowed.users is False
    assert [r.id for r in allowed.roles] == [77]
