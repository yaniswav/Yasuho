"""Yasuho posts only where the person who asks may write themselves.

Manage Server opens these commands, not every channel: without this rule a manager
could speak through her in a channel closed to them.
"""

import types
import typing

import discord
import pytest

from tests.cogs.test_channel_access import PERSON, _bot, _Ctx, _Interaction, _picked, channel, guild

from cogs.anilist import feed, feed_views
from cogs.community import reminders
from cogs.community.birthdays import panel as birthdays
from cogs.community.leveling import level_config_ui, seasons_views
from cogs.community.leveling.leveling import Leveling
from cogs.community.suggestions import panel as suggestions
from cogs.config import (
    announcements,
    buttonroles,
    event_reminders,
    milestones,
    reactionroles,
    rolemenus,
    settings,
    starboard,
    twitch,
    verification,
    welcome,
    youtube,
)
from cogs.config.tickets import panel as tickets
from cogs.moderation import modlog
from cogs.music import requests
from tools import channel_access

READ_ONLY = discord.Permissions(view_channel=True, embed_links=True)
CLOSED = channel(5, person=READ_ONLY)
HIDDEN = channel(5, person=discord.Permissions.none())
OPEN = channel(6)


def _told(sent, name="Send Messages"):
    assert sent == [f"I only post where you can write yourself. In <#5>, you need: {name}."]


def test_the_sentence_names_what_the_person_lacks():
    assert channel_access.actor_refusal(OPEN, PERSON) is None
    _told([channel_access.actor_refusal(CLOSED, PERSON)])
    _told([channel_access.actor_refusal(HIDDEN, PERSON)], "View Channel")


def test_an_unknown_answer_is_a_no():
    def permissions_for(_who):
        raise discord.ClientException("parent not cached")

    thread = types.SimpleNamespace(mention="<#5>", permissions_for=permissions_for)
    _told([channel_access.actor_refusal(thread, PERSON)], "View Channel")


def test_without_a_person_only_yasuho_counts():
    assert channel_access.refusal(guild(), CLOSED) is None
    _told([channel_access.refusal(guild(CLOSED), 5, actor=PERSON)])


def _self(bot, **more):
    async def get_config(_guild_id):
        return {"style": "text"}

    return types.SimpleNamespace(bot=bot, get_config=get_config, **more)


ROLE = types.SimpleNamespace(id=9, mention="<@&9>")
COMMANDS = {
    "modlog": lambda b, c: modlog.ModLog.modlog_set.callback(modlog.ModLog(b), c, CLOSED),
    "welcome": lambda b, c: welcome.Welcome.welcome_set.callback(
        _self(b), c, CLOSED, message="Hi"
    ),
    "twitch": lambda b, c: twitch.Twitch.twitch_watch.callback(_self(b), c, ROLE, CLOSED),
    "starboard": lambda b, c: starboard.Starboard.starboard_set.callback(
        starboard.Starboard(b), c, CLOSED, 3
    ),
    "board": lambda b, c: starboard.Starboard.starboard_add.callback(
        starboard.Starboard(b), c, CLOSED, "\u2764", 3
    ),
    "feed": lambda b, c: feed.AniListFeed.anilistfeed_set.callback(_self(b), c, CLOSED),
    "verify": lambda b, c: verification.Verification.verify_setup.callback(
        _self(b), c, ROLE, CLOSED
    ),
    "tickets": lambda b, c: tickets.Tickets.ticket_setup.callback(_self(b), c, CLOSED),
    "tickets log": lambda b, c: tickets.Tickets.ticket_setup.callback(
        _self(b), c, OPEN, None, CLOSED
    ),
    "youtube": lambda b, c: youtube.YouTubeAlerts.youtube_add.callback(_self(b), c, "@x", CLOSED),
    "levels": lambda b, c: level_config_ui.LevelConfigUI.levelconfig_announce_mode.callback(
        _self(b), c, "fixed", CLOSED
    ),
}


@pytest.mark.parametrize("kind", COMMANDS)
async def test_a_command_refuses_a_channel_closed_to_the_person(kind, monkeypatch):
    monkeypatch.setattr(
        verification.modchecks, "self_assignable_role_error", lambda *_a: None
    )
    bot, ctx = _bot(), _Ctx(CLOSED)
    await COMMANDS[kind](bot, ctx)
    _told(ctx.sent)
    assert bot.db_pool.calls == []


@pytest.mark.parametrize("when", [None, "1m buy this"])
async def test_a_reminder_is_no_way_to_write_in_a_read_only_channel(when):
    bot, ctx = _bot(), _Ctx(CLOSED)
    await reminders.Reminder.remind.callback(_self(bot), ctx, None, when=when)
    _told(ctx.sent)
    assert bot.db_pool.calls == []


async def test_the_starboard_form_asks_about_the_person(monkeypatch):
    bot = _bot()
    modal = starboard.StarboardSetModal(starboard.Starboard(bot), threshold=3)
    modal.threshold_input._value = "3"
    monkeypatch.setattr(type(modal.channel_select), "values", [types.SimpleNamespace(id=5)])
    interaction = _Interaction(CLOSED)
    await modal.on_submit(interaction)
    _told(interaction.sent)
    assert bot.db_pool.calls == []


async def test_a_request_panel_is_refused_too(monkeypatch):
    monkeypatch.setattr(requests.discord, "TextChannel", types.SimpleNamespace)
    ctx = _Ctx(CLOSED)
    await requests.RequestPanelMixin.requests_post(_self(_bot()), ctx, CLOSED)
    _told(ctx.sent)


@pytest.mark.parametrize(
    "panel_class",
    [
        event_reminders.EventReminderPanel,
        milestones.MilestonePanel,
        suggestions.SuggestionsPanel,
        birthdays.BirthdayPanel,
    ],
)
async def test_a_panel_keeps_its_old_channel(panel_class):
    interaction = _Interaction(CLOSED)
    panel = types.SimpleNamespace(guild=guild(CLOSED), config={"channel_id": 6})
    await panel_class.pick_channel(panel, interaction, 5)
    _told(interaction.sent)
    assert panel.config == {"channel_id": 6}


@pytest.mark.parametrize(
    "select",
    [
        modlog.LogChannelSelect,
        welcome.WelcomeChannelSelect,
        twitch.TwitchChannelSelect,
        feed_views._FeedChannelSelect,
    ],
)
async def test_a_channel_menu_keeps_its_old_channel(select, monkeypatch):
    panel = types.SimpleNamespace(
        guild=guild(CLOSED), config={"channel_id": None}, channel_id=None,
        selected_channel_id=None, cog=types.SimpleNamespace(), channel_needs=tuple,
    )
    interaction = _Interaction(CLOSED)
    await _picked(select, panel, monkeypatch).callback(interaction)
    _told(interaction.sent)
    assert panel.config["channel_id"] is None and panel.channel_id is None


def _switch(kind, enabled, where, done):
    """The on/off button of each feature, on a panel that notes what goes through."""

    async def note(*_args, **_kwargs):
        done.append(kind)

    panel = types.SimpleNamespace(
        guild=guild(where), config={"enabled": enabled, "channel_id": 5},
        save_and_rerender=note, save=note, _rerender=note, reload_and_refresh=note,
        _build=lambda: None, selected_feed={"enabled": enabled}, selected_channel_id=5,
        state={"season_announce": enabled, "announce_mode": "fixed", "announce_channel_id": 5},
        cog=types.SimpleNamespace(
            save=note, set_season_announce=note, _set_enabled=nothing, bot=_answering([]),
        ),
    )
    panel.cog.enable_refusal = types.MethodType(twitch.Twitch.enable_refusal, panel.cog)
    if kind in ("welcome", "twitch", "feed"):
        module = {"welcome": welcome, "twitch": twitch, "feed": feed_views}[kind]
        return module._EnableButton(panel).callback
    if kind == "season":
        return types.MethodType(seasons_views.SeasonsPanel.toggle_announce, panel)
    cls = {
        "events": event_reminders.EventReminderPanel,
        "milestones": milestones.MilestonePanel,
        "suggestions": suggestions.SuggestionsPanel,
        "birthdays": birthdays.BirthdayPanel,
    }[kind]
    return types.MethodType(cls._toggle, panel)


async def nothing(*_args, **_kwargs):
    return None


def _answering(rows):
    """A bot whose database gives ``rows``."""

    async def fetch(_sql, _guild_id):
        return rows

    async def fetchrow(_sql, _guild_id):
        return rows[0] if rows else None

    return types.SimpleNamespace(db_pool=types.SimpleNamespace(fetch=fetch, fetchrow=fetchrow))


SWITCHES = [
    "welcome", "twitch", "feed", "season", "events", "milestones", "suggestions", "birthdays",
]


@pytest.mark.parametrize("kind", SWITCHES)
@pytest.mark.parametrize(
    "enabled, where, refused",
    [(False, CLOSED, True), (False, channel(5), False), (True, CLOSED, False)],
)
async def test_turning_back_on_asks_and_turning_off_does_not(kind, enabled, where, refused):
    done = []
    interaction = _Interaction(where)
    await _switch(kind, enabled, where, done)(interaction)
    assert bool(done) is not refused
    if refused:
        _told(interaction.sent)
    else:
        assert interaction.sent == []


@pytest.mark.parametrize(
    "main, own, refused",
    [
        (6, [5], True),
        (None, [6, 5], True),
        (6, [6], False),
        (6, [404], False),  # deleted: nothing is posted there
    ],
)
async def test_twitch_asks_about_the_channel_of_each_watched_member(main, own, refused):
    cog = types.SimpleNamespace(bot=_answering([{"channel_id": each} for each in own]))
    problem = await twitch.Twitch.enable_refusal(
        cog, guild(CLOSED, OPEN), {"channel_id": main}, PERSON
    )
    if refused:
        _told([problem])
    else:
        assert problem is None


@pytest.mark.parametrize("main, refused", [(5, True), (6, False), (None, False)])
async def test_watching_somebody_in_the_main_channel_asks_too(main, refused):
    async def get_config(_guild_id):
        return {"style": "text", "channel_id": main}

    bot, ctx = _bot(), _Ctx(CLOSED)
    ctx.guild = guild(CLOSED, OPEN)
    cog = types.SimpleNamespace(bot=bot, get_config=get_config)
    await twitch.Twitch.twitch_watch.callback(cog, ctx, ROLE, None)
    if refused:
        _told(ctx.sent)
        assert bot.db_pool.calls == []
    else:  # it goes on to the table, which this stand-in does not have
        assert bot.db_pool.calls[-1] == "acquire"


def test_somebody_who_left_can_be_taken_off_the_twitch_list():
    """Their channel still counts above, so there must be a way to remove it."""
    wanted = twitch.Twitch.twitch_unwatch.clean_params["member"].converter
    assert set(typing.get_args(wanted)) == {discord.Member, discord.User}
    (option,) = twitch.Twitch.twitch_unwatch.app_command.parameters
    assert option.type is discord.AppCommandOptionType.user


def _levels(row, done):
    """The Leveling cog, with ``row`` stored and a note of each switch."""

    async def set_enabled(_guild_id, enabled):
        done.append(enabled)

    cog = types.SimpleNamespace(
        bot=_answering([row] if row else []), set_enabled=set_enabled
    )
    cog.enable_refusal = types.MethodType(Leveling.enable_refusal, cog)
    return cog


LEVELS = [
    ({"announce_mode": "fixed", "announce_channel_id": 5}, True, True),
    ({"announce_mode": "fixed", "announce_channel_id": 5}, False, False),
    ({"announce_mode": "fixed", "announce_channel_id": 6}, True, False),
    ({"announce_mode": "fixed", "announce_channel_id": 404}, True, False),
    ({"announce_mode": "channel", "announce_channel_id": 5}, True, False),
    (None, True, False),
]


@pytest.mark.parametrize("row, turn_on, refused", LEVELS)
async def test_the_levels_command_asks_about_the_fixed_channel(row, turn_on, refused):
    done, ctx = [], _Ctx(CLOSED)
    ctx.guild = guild(CLOSED, OPEN)

    async def require(_ctx, _name):
        return _levels(row, done)

    await level_config_ui.LevelConfigUI.levelconfig_enable.callback(
        types.SimpleNamespace(_require=require), ctx, turn_on
    )
    assert done == ([] if refused else [turn_on])
    if refused:
        _told(ctx.sent)


@pytest.mark.parametrize("row, turn_on, refused", LEVELS)
async def test_the_levels_button_asks_about_the_fixed_channel(row, turn_on, refused):
    done, interaction = [], _Interaction(CLOSED)
    cog = settings.Settings(types.SimpleNamespace(get_cog=lambda _name: _levels(row, done)))
    panel = types.SimpleNamespace(
        guild=guild(CLOSED, OPEN), cog=cog, state={"leveling": not turn_on}, _rerender=nothing
    )
    await settings.ConfigPanel._toggle_leveling(panel, interaction)
    assert done == ([] if refused else [turn_on])
    assert panel.state["leveling"] is (turn_on if not refused else False)
    if refused:
        _told(interaction.sent)


def test_a_deleted_channel_stops_nobody():
    assert channel_access.stored_refusal(guild(), 5, PERSON) is None
    assert channel_access.stored_refusal(guild(), None, PERSON) is None


async def test_role_buttons_on_a_hidden_channel_answer_like_a_missing_one():
    interaction = _Interaction(HIDDEN)
    panel = types.SimpleNamespace(
        guild=guild(HIDDEN), target_channel_id=5, _assignable_buttons=lambda: [1]
    )
    await buttonroles.BuilderView._do_attach(panel, interaction, "123456789012345678")
    assert interaction.sent == ["I can't find that channel in this server."]


@pytest.mark.parametrize("setter", ["set_panel_channel", "set_log_channel"])
@pytest.mark.parametrize("where, written", [(CLOSED, 0), (channel(5), 1), (None, 1)])
async def test_the_ticket_panel_redraws_its_menu(setter, where, written):
    drawn, saved = [], []

    async def rerender(interaction):
        drawn.append(interaction)

    async def write(_interaction, key, value):
        saved.append(value)

    cls = tickets.TicketConfigPanel
    panel = types.SimpleNamespace(
        guild=guild(where or OPEN), _rerender=rerender, _write=write,
    )
    panel._refused_to = types.MethodType(cls._refused_to, panel)
    interaction = _Interaction(where or OPEN)
    await getattr(cls, setter)(panel, interaction, where)
    assert len(saved) == written and len(drawn) == 1 - written
    if not written:
        _told(interaction.sent)


async def test_a_role_menu_is_not_posted(monkeypatch):
    monkeypatch.setattr(rolemenus.role_menus, "normalize_options", lambda _o: [1])
    interaction = _Interaction(CLOSED)
    panel = types.SimpleNamespace(guild=guild(CLOSED), draft={"channel_id": 5})
    await rolemenus.RoleMenuBuilder.post(panel, interaction)
    _told(interaction.sent)


@pytest.mark.parametrize("attach", [False, True])
async def test_role_buttons_are_neither_posted_nor_attached(attach):
    interaction = _Interaction(CLOSED)
    panel = types.SimpleNamespace(
        guild=guild(CLOSED), config={"buttons": [1]}, target_channel_id=5,
        _assignable_buttons=lambda: [1],
    )
    if attach:
        await buttonroles.BuilderView._do_attach(panel, interaction, "123456789012345678")
    else:
        await buttonroles.BuilderView._do_post(panel, interaction)
    _told(interaction.sent)


@pytest.mark.parametrize("where, found", [(HIDDEN, False), (CLOSED, True)])
async def test_a_reaction_role_only_needs_to_see_the_message(where, found, monkeypatch):
    """A hidden channel answers like one that does not exist."""
    monkeypatch.setattr(reactionroles.modchecks, "self_assignable_role_error", lambda *_a: None)
    asked = []

    async def persist(*args):
        asked.append(args)
        raise reactionroles.ReactionRoleRefused("stop")

    form = types.SimpleNamespace(
        guild=guild(where), default_channel_id=5,
        role_select=types.SimpleNamespace(values=[ROLE]),
        emoji_field=types.SimpleNamespace(value="\u2764"),
        ref_field=types.SimpleNamespace(value="123456789012345678"),
        cog=types.SimpleNamespace(_persist_reaction_role=persist),
    )
    interaction = _Interaction(where)
    await reactionroles.AddReactionRoleModal.on_submit(form, interaction)
    assert bool(asked) is found
    if not found:
        assert interaction.sent == ["I can't find that channel in this server."]


@pytest.mark.parametrize(
    "enabled, where, pingable, answer",
    [
        (False, CLOSED, True, "You need View Channel"),
        (False, channel(5), False, "You can't ping that role."),
        (False, channel(5), True, None),
        (True, CLOSED, False, None),  # pausing asks nothing
    ],
)
async def test_resuming_an_announcement_follows_the_rules_of_sending(
    enabled, where, pingable, answer, monkeypatch
):
    monkeypatch.setattr(announcements.modchecks, "role_pingable", lambda *_a: pingable)
    toggled = []

    async def set_enabled(_guild_id, _row_id, value):
        toggled.append(value)

    async def rerender(_interaction):
        pass

    here = guild(where)
    here.get_role = lambda _id: ROLE
    row = {"id": 1, "enabled": enabled, "channel_id": 5, "role_id": 9}
    panel = types.SimpleNamespace(
        guild=here, _selected_row=lambda: row, rerender=rerender,
        store=types.SimpleNamespace(set_enabled=set_enabled),
    )
    panel._resume_problem = types.MethodType(
        announcements.ScheduledPanel._resume_problem, panel
    )
    interaction = _Interaction(where)
    await announcements.ScheduledPanel._toggle(panel, interaction)
    if answer is None:
        assert toggled == [not enabled] and interaction.sent == []
    else:
        assert toggled == [] and interaction.sent[0].startswith(answer)
