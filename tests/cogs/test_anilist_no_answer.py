"""AniList not answering is not "that title does not exist"; an archived thread is
not a deleted channel."""

import types

import discord
import pytest

from tests.cogs.test_anilist_v4a import Guild, Thread

from cogs.anilist import AniList, collection, helpers, media_view
from cogs.anilist.feed import AniListFeed

DOWN = "AniList isn't answering right now. Try again in a few minutes."
SILENCES = [
    None,
    {"data": None, "errors": [{"status": 403}]},
    {"errors": [{"status": 500}]},
    {"data": {"Page": None}, "errors": [{"status": 500}]},
]
RELINK = "Your AniList link seems invalid now - re-link it with `/anilist login`."
REVOKED = {"data": None, "errors": [{"message": "Invalid token", "status": 400}]}
NOT_FOUND = {"data": {"User": None, "Media": None}, "errors": [{"status": 404}]}
EMPTY = {"data": {"Page": {"media": []}, "MediaListCollection": {"lists": []}}}


def _cog(*answers):
    cog, left = AniList.__new__(AniList), list(answers)
    cog._throttle = types.SimpleNamespace(allow_lookup=lambda _user: True)

    async def graphql(_query, _variables, token=None):
        return left.pop(0) if len(left) > 1 else left[0]

    async def token(_user_id):
        return "t"

    async def score_format(_user_id):
        return "POINT_100"

    cog._graphql, cog._get_token, cog._get_score_format = graphql, token, score_format
    return cog


class _Ctx:
    author = types.SimpleNamespace(id=1)
    channel = None

    def __init__(self):
        self.sent = []

    def typing(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def send(self, content=None, **_kwargs):
        self.sent.append(content)


@pytest.mark.parametrize("answer", SILENCES)
def test_silence(answer):
    assert helpers.no_answer(answer)


@pytest.mark.parametrize("answer", [EMPTY, NOT_FOUND, {"data": None, "errors": [{"status": 404}]}])
def test_an_empty_or_not_found_answer_is_an_answer(answer):
    assert not helpers.no_answer(answer)


@pytest.mark.parametrize("answer, down", [*((s, True) for s in SILENCES), (EMPTY, False)])
async def test_every_lookup_says_which_it_is(answer, down):
    cog = _cog(answer)
    texts = [
        (await cog._lookup_payload(1, "x", "ANIME"))[0]["content"],
        (await cog._browse_payload(1, {}, "ANIME", "x"))[0]["content"],
        (await cog._seasonal_payload(1, "FALL", 2026))[0]["content"],
        (await cog._profile_view("x"))[0],
    ]
    for run in (cog._edit_flow, None):
        ctx = _Ctx()
        if run:
            await run(ctx, "x", "progress", 1)
        else:
            await cog._update_wizard(ctx, "x")
        texts += ctx.sent
    for command in (cog.anilist_character, cog.anilist_studio):
        ctx = _Ctx()
        await command.callback(cog, ctx, search="x")
        texts += ctx.sent
    assert len(texts) == 8
    assert all((text == DOWN) is down for text in texts), texts


async def test_the_single_match_whose_page_does_not_load():
    hit = {"data": {"Page": {"media": [{"id": 5, "isAdult": False}]}}}
    kwargs, view = await _cog(hit, None)._lookup_payload(1, "x", "ANIME")
    assert kwargs == {"content": DOWN} and view is None


async def test_a_list_that_does_not_load_is_not_an_empty_list():
    viewer = {"data": {"Viewer": {"id": 3}}}
    assert await _cog(viewer, None)._collection_payload(1, "anime", "CURRENT") == (DOWN, None)
    error, view = await _cog(viewer, EMPTY)._collection_payload(1, "anime", "CURRENT")
    assert error is None and view.entries == []


async def test_the_list_panel_keeps_the_list_it_shows(monkeypatch):
    replies = []

    async def reply(_interaction, text, **_kwargs):
        replies.append(text)

    async def quiet(*_args, **_kwargs):
        return None

    monkeypatch.setattr(collection.interactions, "reply", reply)
    monkeypatch.setattr(collection.interactions, "defer", quiet)
    cog = _cog(None)
    entry = {"media": {"id": 5, "title": {"romaji": "A"}}, "progress": 1}
    view = collection.CollectionView(cog, 1, 3, "anime", "CURRENT", [entry])
    view._rerender = quiet
    await view._change_status(object(), "PLANNING")
    await view._toggle_type(object())
    assert (view.media_type, view.status) == ("anime", "CURRENT")
    assert view.entries == [entry] and replies == [DOWN, DOWN]


async def test_a_refused_link_says_to_link_again():
    ctx, cog = _Ctx(), _cog(REVOKED)
    await cog._update_wizard(ctx, "x")
    assert ctx.sent == [RELINK]
    assert await cog._fetch_collection("t", 3, "anime", "CURRENT") == (RELINK, None)
    assert await cog._collection_payload(1, "anime", "CURRENT") == (RELINK, None)


async def test_the_season_menu_stays_when_the_next_one_does_not_load(monkeypatch):
    async def allowed(*_args):
        return False

    monkeypatch.setattr(media_view, "_deny_if_throttled", allowed)
    sent = []

    async def send(text, **_kwargs):
        sent.append(text)

    async def defer():
        return None

    view = media_view.SeasonView(_cog(None), [{"id": 5}], 1, "FALL", 2026)
    await view._change_season(
        types.SimpleNamespace(
            response=types.SimpleNamespace(defer=defer),
            followup=types.SimpleNamespace(send=send), channel=None,
        ),
        forward=True,
    )
    assert sent == [DOWN] and not view.is_finished()


# -- archived threads -----------------------------------------------------------
def _refusal(status):
    response = types.SimpleNamespace(status=status, reason="")
    return (discord.NotFound if status == 404 else discord.HTTPException)(response, "")


def _bot(found):
    asked = []

    async def fetch_channel(channel_id):
        asked.append(channel_id)
        if isinstance(found, Exception):
            raise found
        return found

    return types.SimpleNamespace(
        get_channel=lambda _cid: None, fetch_channel=fetch_channel, asked=asked
    )


async def test_an_archived_thread_is_reopened():
    thread = Thread(Guild(), archived=True)
    assert await helpers.open_channel(_bot(thread), 1, thread.guild.id) is thread
    assert thread.events == [("edit", {"archived": False})]


async def test_a_locked_thread_is_left_to_the_send_to_refuse():
    thread = Thread(Guild(), archived=True, locked=True)
    assert await helpers.open_channel(_bot(thread), 1, thread.guild.id) is thread
    assert thread.events == []


@pytest.mark.parametrize("error", [_refusal(404), _refusal(500), TimeoutError(), OSError()])
async def test_a_channel_that_cannot_be_found_is_none(error):
    """Raising here would stop the round before its cursor is saved, and the next
    one would post everything again."""
    assert await helpers.open_channel(_bot(error), 1, 1) is None


async def test_a_thread_that_cannot_be_reopened_does_not_stop_the_round():
    thread = Thread(Guild(), archived=True)

    async def edit(**_kwargs):
        raise TimeoutError

    thread.edit = edit
    assert await helpers.open_channel(_bot(thread), 1, thread.guild.id) is thread


@pytest.mark.parametrize("adult", [True, False])
async def test_the_feed_asks_for_an_archived_thread_only_when_it_matters(adult):
    thread = Thread(Guild(), archived=True)
    thread.is_nsfw = lambda: True
    cog = AniListFeed.__new__(AniListFeed)
    cog.bot = _bot(thread)
    cog._guild_limits = lambda _gid: types.SimpleNamespace(anilist_feed_filters=False)
    delivered = []

    async def deliver(_feed, _channel_id, items, pacer=None):
        delivered.extend(items)

    cog._deliver_channel = deliver
    feed = {"guild_id": 1, "channel_id": 9, "types": ["TEXT"], "filters": [], "fail_count": 0}
    activity = {
        "id": 1, "type": "TEXT", "user_id": 7, "is_adult": adult, "created_at": 10,
    }
    await cog._dispatch([feed], {(1, 9): {7}}, [activity])
    assert delivered == [activity]
    assert len(cog.bot.asked) == int(adult)


async def test_a_thread_of_another_server_is_not_even_reopened():
    thread = Thread(Guild(), archived=True)
    assert await helpers.open_channel(_bot(thread), 1, thread.guild.id + 1) is None
    assert thread.events == []
