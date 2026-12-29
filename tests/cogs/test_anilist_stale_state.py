"""AniList surfaces that used to act on something out of date.

The list panel and the title card compute +1/-1 from what AniList holds now; a
follow, a subscription or an opt-in never receives what happened before it; the
season of December is the winter that is starting.
"""

import datetime
import types

import pytest

from tests.cogs.test_anilist_adult_gate import AUTHOR, _collection_view, _entry
from tests.cogs.test_anilist_feed_cursor import T, _FakeAniList, _harness
from tests.cogs.test_anilist_feed_mutes import _cog, _FakeChannel, _follow_row
from tests.cogs.test_anilist_v4a import SUBS, _tick_cog, _wa

from cogs.anilist import airing, base, chapters, edit_forms, helpers, lookup, media_view
from cogs.anilist import feed as feed_mod
from cogs.anilist import feed_policy as af
from cogs.anilist.helpers import _current_season, _step_season

UTC = datetime.timezone.utc


def _at(unix):
    return datetime.datetime.fromtimestamp(unix, tz=UTC)


class _Response:
    def __init__(self):
        self.sent, self.modal, self.done = [], None, False

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True

    async def send_message(self, content=None, **kwargs):
        self.done = True
        self.sent.append(content)

    async def send_modal(self, modal):
        self.done, self.modal = True, modal


class _Interaction:
    def __init__(self):
        self.response = _Response()
        self.user = types.SimpleNamespace(id=AUTHOR)
        self.edits = []
        self.followup = types.SimpleNamespace(send=self._send)
        self.extras = {}

    async def _send(self, content=None, **kwargs):
        self.response.sent.append(content)

    async def edit_original_response(self, **kwargs):
        self.edits.append(kwargs)


class _Cog:
    """The account side: one remote entry, saved and read for real."""

    _viewer_entry = base.AniListBase._viewer_entry

    def __init__(self, progress, *, answer=True):
        self.remote = None if progress is None else {"status": "CURRENT", "progress": progress}
        self.answer = answer
        self.saves = []

    async def _get_token(self, user_id):
        return "t"

    async def _graphql(self, query, variables, token=None):
        if "SaveMediaListEntry" in query:
            self.remote = {**(self.remote or {}), "progress": variables["progress"]}
            return {"data": {"SaveMediaListEntry": dict(self.remote, score=0)}}
        if not self.answer:
            return None
        return {"data": {"Media": {"mediaListEntry": self.remote}}}

    async def _save_entry(self, token, media, field, value):
        self.saves.append((field, value))
        self.remote = {**(self.remote or {}), {"step": "progress"}.get(field, field): value}
        return dict(self.remote)

    async def _apply_edit(self, interaction, author_id, media, field, value):
        return await self._save_entry("t", media, field, value)


class _Message:
    def __init__(self):
        self.edits = 0

    async def edit(self, **kwargs):
        self.edits += 1


def _panel(cog):
    view = _collection_view([_entry(1)], allow_adult=False)  # the panel holds 3
    view.cog, view.message = cog, _Message()
    return view, view._by_id[1]["media"]


async def test_plus_one_on_the_list_panel_counts_from_what_anilist_holds():
    cog = _Cog(20)
    view, media = _panel(cog)
    await view._step(_Interaction(), dict(media, episodes=None), 1)
    assert cog.saves == [("step", 21)]
    assert view._by_id[1]["progress"] == 21


@pytest.mark.parametrize("cog", [_Cog(20, answer=False), _Cog(None)])
async def test_the_list_panel_saves_nothing_without_the_real_progress(cog):
    view, media = _panel(cog)
    interaction = _Interaction()
    await view._step(interaction, media, 1)
    assert cog.saves == []
    assert interaction.response.sent  # and says so


async def test_the_edit_form_of_the_list_panel_updates_the_panel():
    cog = _Cog(3)
    view, media = _panel(cog)
    opened = _Interaction()
    await view._open_edit(opened, media)
    modal = opened.response.modal
    modal.progress_input._value = "9"
    await modal.on_submit(_Interaction())
    assert cog.remote["progress"] == 9
    assert view._by_id[1]["progress"] == 9
    assert view.message.edits == 1


async def test_a_failing_panel_refresh_does_not_hide_the_saved_edit():
    async def broken(entry):
        raise RuntimeError("gone")

    modal = edit_forms.EditEntryModal(_Cog(3), _entry(1)["media"], on_saved=broken)
    modal.progress_input._value = "9"
    interaction = _Interaction()
    await modal.on_submit(interaction)
    assert len(interaction.response.sent) == 1


async def test_the_edit_form_only_saves_what_the_member_changed():
    """AniList moved on to 20 since the panel read 3: a new score keeps the 20."""
    cog = _Cog(20)
    entry = dict(_entry(1), status="CURRENT", progress=3, score=5)
    sent = []

    async def graphql(query, variables, token=None):
        sent.append(variables)
        return {"data": {"SaveMediaListEntry": {"progress": 20, "score": 8}}}

    cog._graphql = graphql
    modal = edit_forms.EditEntryModal(cog, entry["media"], entry=entry)
    modal.status_select._values = ["CURRENT"]
    modal.progress_input._value, modal.score_input._value = "3", "8"
    await modal.on_submit(_Interaction())
    assert sent == [{"mediaId": entry["media"]["id"], "score": 8}]

    modal.score_input._value = modal.score_input.default
    untouched = _Interaction()
    await modal.on_submit(untouched)
    assert len(sent) == 1 and "Nothing to update" in untouched.response.sent[0]


async def test_a_form_sent_after_the_panel_ended_leaves_its_buttons_off():
    view, media = _panel(_Cog(3))
    view.stop()
    await view._show_saved(1, {"progress": 9})
    buttons = [c for c in view.walk_children() if hasattr(c, "disabled")]
    assert view.message.edits == 1 and buttons
    assert all(button.disabled for button in buttons)


async def test_the_stats_stay_readable_when_the_members_entry_is_not(monkeypatch):
    async def fine(*args):
        return False

    monkeypatch.setattr(media_view, "_deny_if_throttled", fine)
    media = dict(_entry(1)["media"], meanScore=80)
    card = media_view.MediaView(_Cog(3, answer=False), media, AUTHOR)
    interaction, edits = _Interaction(), []

    async def edit_message(**kwargs):
        edits.append(kwargs)

    interaction.response.edit_message = edit_message
    await card.stats_button.callback(interaction)
    values = [field.value for field in edits[0]["embed"].fields]
    assert "80/100" in values
    assert any("Could not reach" in value for value in values)


async def test_plus_one_on_the_title_card_refuses_when_the_read_failed(monkeypatch):
    async def fine(*args):
        return False

    monkeypatch.setattr(media_view, "_deny_if_throttled", fine)
    cog = _Cog(900, answer=False)
    card = types.SimpleNamespace(cog=cog, author_id=AUTHOR, media=_entry(1)["media"])
    interaction = _Interaction()
    await media_view.MediaView._step_progress(card, interaction, 1)
    assert cog.saves == []
    assert interaction.response.sent


# --- the feed cursor ----------------------------------------------------------


def _feed_with(monkeypatch, activities, follows, marks):
    cog = _cog({100: _FakeChannel(100)})
    clock = {"now": T}
    anilist = _FakeAniList(activities)
    state, delivered = _harness(cog, monkeypatch, anilist, clock)
    state["marks"] = marks

    async def _load_follows():
        return follows

    async def _dispatch(feeds, follows_by_channel, fresh, **kwargs):
        for key, ids in follows_by_channel.items():
            routed = af.route_activities(
                fresh,
                [
                    {
                        "channel_id": key[1],
                        "types": {"TEXT"},
                        "followed_ids": ids,
                        "followed_since": kwargs["followed_since"][key],
                    }
                ],
            )
            delivered.extend(a["id"] for a in routed.get(key[1], ()))

    cog._load_follows, cog._dispatch = _load_follows, _dispatch
    return cog, state, delivered, clock


async def test_the_cursor_follows_the_clock_while_nobody_is_followed(monkeypatch):
    cog, state, delivered, _clock = _feed_with(monkeypatch, [], [], (1_000, T - 2_592_000))
    await cog._tick()
    assert state["marks"] == (1_000, T)
    assert delivered == []


async def test_the_cursor_follows_the_clock_when_the_followed_are_quiet(monkeypatch):
    cog, state, _delivered, _clock = _feed_with(
        monkeypatch, [], [_follow_row(100, user_id=1)], (1_000, T - 2_592_000)
    )
    await cog._tick()
    assert state["marks"] == (1_000, T - feed_mod.CURSOR_MAX_LAG)


async def test_an_activity_published_late_is_still_delivered(monkeypatch):
    late = (1_001, 1, T - 200, 1)  # AniList only shows it from the second request
    cog, state, delivered, clock = _feed_with(
        monkeypatch, [late], [_follow_row(100, user_id=1)], (1_000, T - 300)
    )
    await cog._tick()
    clock["now"] = T + feed_mod.POLL_SECONDS
    await cog._tick()
    assert delivered == [1_001]


async def test_an_error_answer_never_moves_the_cursor(monkeypatch):
    """``Page: null`` used to read as "nothing new": the waiting activity was lost."""
    waiting = (1_001, 1, T - 20_000, 0)
    cog, state, delivered, clock = _feed_with(
        monkeypatch, [waiting], [_follow_row(100, user_id=1)], (1_000, T - 30_000)
    )
    good = cog._poller_graphql

    async def broken(query, variables):
        return {"errors": [{"status": 500}], "data": {"Page": None}}

    cog._poller_graphql = broken
    await cog._tick()
    assert state["marks"] == (1_000, T - 30_000)
    cog._poller_graphql, clock["now"] = good, T + feed_mod.POLL_SECONDS
    await cog._tick()
    assert delivered == [1_001]


async def test_a_new_follow_only_receives_what_comes_after_it(monkeypatch):
    follow = dict(_follow_row(100, user_id=1), added_at=_at(T - 100))
    cog, state, delivered, _clock = _feed_with(
        monkeypatch,
        [(1_001, 1, T - 500_000, 0), (1_002, 1, T - 50, 0)],
        [follow],
        (1_000, T - 2_592_000),
    )
    await cog._tick()
    assert delivered == [1_002]
    assert state["marks"][0] == 1_002


# --- the episode cursor -------------------------------------------------------

AIRED = 1_700_000_100  # the airing _tick_cog's AniList answers


@pytest.mark.parametrize("age,posts", [(60, 1), (-60, 0)])
async def test_a_subscription_never_gets_an_episode_older_than_itself(age, posts):
    since = _at(AIRED - age)
    cog, _calls, channel, thread = _tick_cog(
        subs=[dict(SUBS[0], created_at=since)],
        watchalongs=[dict(_wa(), created_at=since)],
        roles=[],
    )
    await cog._tick()
    assert len(channel.sent) == posts
    assert len(thread.events) == posts


def test_an_optin_never_gets_an_episode_older_than_itself():
    aired = [{"media_id": 7, "episode": 3, "airing_at": AIRED}]
    lists = {1: {7: 0}, 2: {7: 0}, 3: {7: 0}}
    since = {1: _at(AIRED - 60), 2: _at(AIRED + 60), 3: None}
    assert af.plan_airing_notifications(aired, lists, since) == [(1, 7, 3), (3, 7, 3)]


async def test_the_episode_cursor_follows_the_clock_while_nothing_is_tracked(monkeypatch):
    cog, calls, _channel, _thread = _tick_cog(subs=[], watchalongs=[], roles=[])
    saved = []

    async def _save(value):
        saved.append(value)

    cog._save_cursor = _save
    monkeypatch.setattr(airing.time, "time", lambda: T)
    await cog._tick()
    assert saved == [T] and calls == []


@pytest.mark.parametrize(
    "tracked,page,saved_at",
    [
        (False, {"airingSchedules": []}, T - 86_400),  # opt-ins, nothing in progress
        (True, {"airingSchedules": []}, T - 86_400),  # only finished titles
        (True, None, None),  # an error is not a quiet day
    ],
)
async def test_the_episode_cursor_does_not_freeze_between_seasons(
    monkeypatch, tracked, page, saved_at
):
    cog, _calls, _channel, _thread = _tick_cog(
        subs=SUBS if tracked else [], watchalongs=[], roles=[]
    )
    saved = []

    async def _save(value):
        saved.append(value)

    async def _answer(query, variables):
        return {"data": {"Page": page}}

    async def _optins():
        return [{"user_id": 1, "anilist_user_id": 5, "created_at": None}]

    async def _refresh(_users, _now):
        cog._list_cache[5] = (0, {})

    async def _cursor():
        return T - 7_776_000

    cog._save_cursor, cog._graphql = _save, _answer
    cog._load_optins, cog._refresh_lists, cog._load_cursor = _optins, _refresh, _cursor
    monkeypatch.setattr(airing.time, "time", lambda: T)
    await cog._tick()
    assert saved == ([saved_at] if saved_at else [])


# --- the chapter alerts --------------------------------------------------------


async def test_a_manga_subscription_never_gets_a_chapter_older_than_itself():
    cog = object.__new__(chapters.AniListChapters)
    posts = []

    async def _post(_guild_id, channel_id, _media, _chapter):
        posts.append(channel_id)

    cog._deliver_channel = _post
    chapter = {"id": "a", "chapter": "1", "readableAt": "2026-07-01T00:00:00+00:00"}
    july = datetime.datetime(2026, 7, 1, tzinfo=UTC)
    day = datetime.timedelta(days=1)
    await cog._deliver_alert(
        {},
        chapter,
        chapters.md.index_variants([chapter]),
        [],
        [((1, 10, None, july - day), "en"), ((1, 11, None, july + day), "en")],
    )
    assert posts == [10]


# --- texts and season ---------------------------------------------------------


def _text(view):
    return "\n".join(getattr(i, "content", "") for i in view.walk_children())


def test_a_character_card_keeps_spoilers_hidden():
    card = lookup.CharacterCard(
        {"name": {"full": "X"}, "description": "Hero. ~!He dies.!~ __Age:__ 15"}
    )
    text = _text(card)
    assert "||He dies.||" in text and "~!" not in text


@pytest.mark.parametrize("number", [None, ""])
def test_a_chapter_without_a_number_is_announced_without_one(number):
    text = _text(chapters.ChapterCard(_entry(1)["media"], {"chapter": number}))
    assert "None" not in text and "A new chapter of **" in text


def test_december_belongs_to_the_winter_that_is_starting():
    now = datetime.datetime(2026, 12, 28, tzinfo=UTC)
    assert _current_season(now) == ("WINTER", 2027) == _step_season("FALL", 2026)


@pytest.mark.parametrize(
    "status, progress, delta, sent",
    [
        (None, 0, 1, {"progress": 1, "status": "CURRENT"}),
        ("PLANNING", 0, 1, {"progress": 1, "status": "CURRENT"}),
        ("PAUSED", 4, 1, {"progress": 5, "status": "CURRENT"}),
        ("DROPPED", 4, 1, {"progress": 5, "status": "CURRENT"}),
        ("CURRENT", 4, 1, {"progress": 5}),
        ("REPEATING", 4, 1, {"progress": 5}),
        ("DROPPED", 4, -1, {"progress": 3}),
        ("COMPLETED", 12, -1, {"progress": 11}),
        ("COMPLETED", 12, 1, None),
        ("PLANNING", 0, -1, None),
    ],
)
def test_a_step_only_starts_a_title_that_was_not_being_watched(
    status, progress, delta, sent
):
    entry = None if status is None else {"status": status, "progress": progress}
    step = helpers.step_progress(entry, delta, 12)
    if step is not None:
        step = base.AniListBase._save_variables(None, {"id": 1}, *step)
        step.pop("mediaId")
    assert step == sent


async def test_a_step_that_changes_nothing_says_so_and_saves_nothing():
    cog = _Cog(12)
    view, media = _panel(cog)
    interaction = _Interaction()
    await view._step(interaction, dict(media, episodes=12), 1)
    assert cog.saves == []
    assert "already 12" in interaction.response.sent[-1]


@pytest.mark.parametrize("season", [False, True])
async def test_back_opens_a_menu_that_answers(season):
    results = [{"id": 1, "title": {"romaji": "A"}, "format": "TV"}]
    menu = (
        media_view.SeasonView(None, results, AUTHOR, "WINTER", 2024)
        if season
        else media_view.ResultView(None, results, AUTHOR, "ANIME")
    )
    card = media_view.MediaView(None, results[0], AUTHOR, parent_view=menu)
    menu.stop()  # what opening the card does
    shown = {}

    async def edit_message(**kwargs):
        shown.update(kwargs)

    message = object()
    await card.back_button.callback(
        types.SimpleNamespace(
            message=message, response=types.SimpleNamespace(edit_message=edit_message)
        )
    )

    back = shown["view"]
    assert type(back) is type(menu) and not back.is_finished()
    assert back.message is message and card.is_finished()
    picker = next(c for c in back.children if isinstance(c, media_view.ResultSelect))
    assert picker.options[0].label == "A"
