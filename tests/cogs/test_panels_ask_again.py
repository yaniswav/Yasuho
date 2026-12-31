"""Admin panels ask for the permission again at each click, and choosing what Yasuho
does by herself takes the permission to do it by hand.
"""

import types

import discord
import pytest

from cogs.anilist import feed_views
from cogs.community.birthdays import panel as birthdays
from cogs.community.leveling import level_admin, level_config_ui, level_rewards, seasons_views
from cogs.community.suggestions import panel as suggestions
from cogs.config import (
    announcements,
    buttonroles,
    config_transfer,
    customcommands,
    event_reminders,
    goodbye,
    milestones,
    reactionroles,
    rolemenus,
    settings,
    starboard,
    twitch,
    welcome,
)
from cogs.config.tickets import panel as tickets
from cogs.moderation import automod_panel, moderation, modlog, warn_config, warns
from tools import embed_creator, modchecks, role_audit

NEEDS = {
    "manage_guild": [
        modlog.ModLogPanel, automod_panel.AutoModPanel,
        warn_config._AddRuleModal, warn_config.WarnConfigPanel,
        welcome.AddGifModal, welcome.CardModal, welcome.ManageGifsView, welcome.WelcomePanel,
        goodbye.GoodbyePanel, settings.ConfigPanel, event_reminders.EventReminderPanel,
        twitch.MessageModal, twitch.TwitchPanel,
        milestones.MilestoneModal, milestones.MilestonePanel,
        customcommands.AddTextModal, customcommands.EditTextModal,
        customcommands.AddEmbedNameModal, customcommands.CustomEmbedPanel,
        customcommands.ButtonsModal, customcommands.CustomCommandsPanel,
        starboard.StarboardSetModal, starboard.StarboardSetView,
        config_transfer.ImportConfirmView,
        announcements.ScheduleModal, announcements.AnnouncePanel, announcements.ScheduledPanel,
        tickets._PanelMessageModal, tickets.TicketConfigPanel,
        suggestions.AddStatusModal, suggestions.SuggestionsPanel,
        birthdays.TimezoneModal, birthdays.MessageModal, birthdays.BirthdayPanel,
        seasons_views.SeasonsPanel,
        level_admin._ResetConfirmView, level_admin._ResetAllModal, level_admin._ResetAllView,
        level_rewards._RemoveRewardView,
        level_config_ui._RankAccentModal, level_config_ui.RankCardPanel,
        level_config_ui._RemoveNoXpView, level_config_ui._RemoveMultiplierView,
        feed_views._SubsConfirmView, feed_views._TrackTitleModal, feed_views._SubsManagerView,
        feed_views._MuteManagerView, feed_views._DeleteConfirmView, feed_views.AddFollowModal,
        feed_views.AniListFeedPanel,
    ],
    "manage_roles": [
        rolemenus.HeaderModal, rolemenus.RoleOptionModal, rolemenus.RoleMenuBuilder,
        reactionroles.AddReactionRoleModal, reactionroles.AddReactionRoleView,
        buttonroles.AddButtonModal, buttonroles.AttachModal, buttonroles.BuilderView,
    ],
    "kick_members": [warns.WarningsView],
    "manage_messages": [moderation.ReasonEditModal],
}


@pytest.mark.parametrize(
    "cls, permission", [(cls, name) for name, all_ in NEEDS.items() for cls in all_]
)
async def test_a_panel_is_closed_to_who_lost_the_permission(cls, permission, make_interaction):
    form = cls.__new__(cls)  # the check comes before anything the panel holds
    form.author_id = 1
    form._deny_message = "no"
    click = make_interaction(user_id=1)
    click.user.guild_permissions = discord.Permissions.none()
    assert not await form.interaction_check(click)
    assert "permission on this server" in click.sent[0][0][0]

    click = make_interaction(user_id=1)
    click.user.guild_permissions = discord.Permissions(**{permission: True})
    assert await form.interaction_check(click)


def test_the_embed_forms_ask_what_their_panel_asks():
    form = embed_creator._EmbedModal.__new__(embed_creator._EmbedModal)
    form.host = types.SimpleNamespace(needs="manage_guild")
    assert form.needs == "manage_guild"
    form.host = object()  # a profile card: personal
    assert form.needs is None


@pytest.mark.parametrize("needs, passes", [("ban_members", False), ("manage_roles", True)])
async def test_the_confirmation_asks_what_the_action_asks(needs, passes, make_interaction):
    view = moderation.ConfirmView(1, needs=needs)
    click = make_interaction(user_id=1)
    click.user.guild_permissions = discord.Permissions(manage_roles=True)
    assert await view.interaction_check(click) is passes


# -- Roles ---------------------------------------------------------------------


class _Role:
    def __init__(self, role_id, position, **permissions):
        self.id, self.position, self.managed = role_id, position, False
        self.name = f"role-{role_id}"
        self.permissions = discord.Permissions(**permissions)

    def is_default(self):
        return False

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position


def _guild(*roles):
    me = types.SimpleNamespace(
        top_role=_Role(1, 90), guild_permissions=discord.Permissions.all()
    )
    return types.SimpleNamespace(
        id=3, owner_id=9, me=me, get_role={role.id: role for role in roles}.get
    )


def _member(position=50, **permissions):
    return types.SimpleNamespace(
        id=1, top_role=_Role(2, position), guild_permissions=discord.Permissions(**permissions)
    )


@pytest.mark.parametrize(
    "member, role, word",
    [
        (_member(manage_guild=True), _Role(5, 10), "Manage Roles"),
        (_member(5, manage_roles=True), _Role(5, 10), ""),
        (_member(manage_roles=True), _Role(5, 10, ban_members=True), "powerful"),
        (_member(manage_roles=True), _Role(5, 10), None),
    ],
)
def test_a_role_given_automatically(member, role, word):
    problem = role_audit.automatic_role_error(member, _guild(role), role, surface="test")
    assert problem is None if word is None else word in problem


@pytest.mark.parametrize("mode, stored", [("replace", False), ("stack", True)])
async def test_only_replace_takes_roles_away(mode, stored, fake_pool):
    sent = []

    async def send(*args, **_kwargs):
        sent.append(args)

    ctx = types.SimpleNamespace(author=_member(manage_guild=True), guild=_guild(), send=send)
    cog = types.SimpleNamespace(bot=types.SimpleNamespace(db_pool=fake_pool))
    await level_rewards.LevelRewards.cmd_mode(cog, ctx, mode)
    assert bool(fake_pool.calls) is stored and len(sent) == 1


def test_a_role_above_the_person_is_named_and_not_published():
    low, high = _Role(5, 10), _Role(6, 60)
    guild, member = _guild(low, high), _member(manage_roles=True)
    assert modchecks.published_roles_error(member, guild, [5, 404]) is None
    assert modchecks.published_roles_error(member, guild, [5, 6]).startswith("<@&6>")


# -- Sanctions -----------------------------------------------------------------


@pytest.mark.parametrize(
    "action, permission",
    [("ban", "ban_members"), ("kick", "kick_members"), ("timeout", "moderate_members")],
)
@pytest.mark.parametrize("held", [True, False])
async def test_a_warning_rule_takes_the_permission_of_its_action(
    action, permission, held, make_interaction
):
    saved = []

    async def persist(policy):
        saved.append(policy)

    async def rerender(_interaction):
        pass

    panel = types.SimpleNamespace(
        state={"policy": []}, _persist=persist, _rerender=rerender,
        guild=types.SimpleNamespace(id=3),
    )
    click = make_interaction()
    click.user.guild_permissions = discord.Permissions(
        manage_guild=True, **({permission: True} if held else {})
    )
    await warn_config.WarnConfigPanel.add_rule(panel, click, 4, action, 600)
    assert bool(saved) is held
    assert bool(click.sent) is not held


@pytest.mark.parametrize(
    "action, permission", [("kick", "kick_members"), ("mute", "moderate_members"), ("warn", None)]
)
@pytest.mark.parametrize("held", [True, False])
async def test_an_automatic_action_takes_its_permission(
    action, permission, held, make_interaction, fake_pool
):
    drawn = []

    async def rerender(_interaction):
        drawn.append(True)

    panel = types.SimpleNamespace(
        state={"action": "delete"}, _rerender=rerender, guild=types.SimpleNamespace(id=33),
        cog=types.SimpleNamespace(bot=types.SimpleNamespace(db_pool=fake_pool)),
    )
    click = make_interaction()
    click.user.guild_permissions = discord.Permissions(
        manage_guild=True, **({permission: True} if held and permission else {})
    )
    await automod_panel.AutoModPanel.set_action(panel, click, action)
    allowed = held or permission is None
    assert panel.state["action"] == (action if allowed else "delete")
    assert drawn == [True] and bool(click.sent) is not allowed


# -- Adding role buttons to a message ------------------------------------------


def _row(*ids):
    return types.SimpleNamespace(children=[types.SimpleNamespace(custom_id=i) for i in ids])


@pytest.mark.parametrize(
    "components, in_log, edited, manager, word",
    [
        ([], False, False, False, None),
        ([_row("br:1", "br:2")], False, False, False, None),
        ([_row("br:1", "ticket:open")], False, False, True, "another of my features"),
        ([_row(None)], False, False, True, "another of my features"),
        ([types.SimpleNamespace(type=17)], False, False, True, "another of my features"),
        ([], True, False, True, "moderation log"),
        ([], False, True, False, "Manage Server"),
        ([], False, True, True, None),
    ],
)
async def test_what_role_buttons_may_be_added_to(components, in_log, edited, manager, word):
    where = object()

    async def get_log_channel(_guild):
        return where if in_log else None

    log = types.SimpleNamespace(get_log_channel=get_log_channel)
    view = types.SimpleNamespace(
        guild=object(), config={"embed_edited": edited},
        cog=types.SimpleNamespace(bot=types.SimpleNamespace(get_cog=lambda _name: log)),
    )
    problem = await buttonroles.BuilderView._attach_problem(
        view, _member(manage_roles=True, manage_guild=manager), where,
        types.SimpleNamespace(components=components),
    )
    assert problem is None if word is None else word in problem


async def test_the_default_warning_rule_takes_kick_members(make_interaction):
    saved = []

    async def persist(policy):
        saved.append(policy)

    async def rerender(_interaction):
        pass

    panel = types.SimpleNamespace(_persist=persist, _rerender=rerender)
    click = make_interaction()
    click.user.guild_permissions = discord.Permissions(manage_guild=True)
    await warn_config.WarnConfigPanel.reset_default(panel, click)
    assert saved == [] and "Kick" in click.sent[0][0][0]


# -- The whole path: publish and attach -----------------------------------------


def _channel(target=None):
    sent = []

    async def fetch_message(_mid):
        return target

    async def send(**kwargs):
        sent.append(kwargs)

    return types.SimpleNamespace(
        id=4, mention="#c", sent=sent, send=send, fetch_message=fetch_message,
        permissions_for=lambda _who: discord.Permissions.all(),
    )


def _place(role, channel):
    guild = _guild(role)
    role.guild = guild
    guild.get_channel = guild.get_channel_or_thread = lambda cid: cid and channel
    return guild


async def _attach(make_interaction, *, edited, role_position=10, components=()):
    edits = []

    async def edit(**kwargs):
        edits.append(kwargs)

    target = types.SimpleNamespace(
        id=1, author=types.SimpleNamespace(id=77), components=list(components),
        jump_url="x", edit=edit,
    )
    guild = _place(_Role(5, role_position), _channel(target))
    bot = types.SimpleNamespace(
        user=types.SimpleNamespace(id=77), get_cog=lambda _name: None
    )
    config = {
        "embed": {**embed_creator.default_embed(), "title": "Roles"},
        "buttons": [{"role_id": 5, "label": "A", "emoji": None, "style": 2}],
    }
    view = buttonroles.BuilderView(types.SimpleNamespace(bot=bot), guild, 1, None, config)

    async def nothing(*_args, **_kwargs):
        pass

    view.target_channel_id = 4
    view._persist = view._finish = view._rerender = nothing
    click = make_interaction()
    click.user = _member(manage_roles=True, manage_guild=True)
    if edited:
        await view.on_embed_changed(click)
    await view._do_attach(click, "123456789012345678")
    return edits, click


@pytest.mark.parametrize("edited", [True, False])
async def test_attaching_keeps_the_text_unless_the_embed_was_edited(edited, make_interaction):
    (edit,), click = await _attach(make_interaction, edited=edited)
    assert ("embed" in edit) is edited and "view" in edit and click.sent == []


@pytest.mark.parametrize("wrong", [{"components": [_row("ticket:open")]}, {"role_position": 60}])
async def test_a_refused_attach_edits_nothing(wrong, make_interaction):
    edits, click = await _attach(make_interaction, edited=False, **wrong)
    assert edits == [] and len(click.sent) == 1


@pytest.mark.parametrize("kind", ["buttons", "menu"])
async def test_a_role_that_went_above_the_person_is_not_posted(kind, make_interaction):
    channel = _channel()
    guild = _place(_Role(5, 60), channel)
    click = make_interaction()
    click.user = _member(manage_roles=True)
    if kind == "buttons":
        config = {"embed": {}, "buttons": [{"role_id": 5, "label": "A", "style": 2}]}
        builder = buttonroles.BuilderView(None, guild, 1, None, config)
        builder.target_channel_id = 4
        await builder._do_post(click)
    else:
        draft = {"channel_id": 4, "options": [{"role_id": 5}]}
        builder = types.SimpleNamespace(guild=guild, draft=draft)
        await rolemenus.RoleMenuBuilder.post(builder, click)
    assert channel.sent == [] and click.sent[0][0][0].startswith("<@&5>")
