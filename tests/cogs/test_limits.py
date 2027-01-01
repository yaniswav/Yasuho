"""What one member can ask of the whole bot has a limit."""

import asyncio
import types
from unittest.mock import AsyncMock

import discord
import pytest

import core

from cogs.anilist import AniList
from cogs.anilist.throttle import LOOKUP_LIMIT, AniListThrottle
from cogs.fun import fun
from cogs.music import links, lyrics, music, views, voteskip
from tools import members
from tools.quotas import SEARCH_USER_LIMIT, START_GUILD_LIMIT, QuotaRegistry


# -- links to unknown sites ---------------------------------------------------------
@pytest.mark.parametrize("query, unknown", [
    ("a song", False), ("https://www.youtube.com/watch?v=x", False),
    ("https://open.spotify.com/track/x", False), ("HTTPS://YOUTU.BE/x", False),
    ("https://example.org/a.mp3", True), ("http://youtube.com.example.org/x", True),
    ("https://notyoutube.com/x", True), ("http://[bad", True),
])
def test_which_links_are_counted(query, unknown):
    assert links.is_unknown_site(query) is unknown


async def _answer(value):
    return value


LINK = "https://radio.example.org/live"


async def test_a_link_that_never_answers_keeps_its_place(monkeypatch):
    monkeypatch.setattr(links, "WAIT_SECONDS", 0.01)
    now = [0.0]
    opened = links.OpenLinks(clock=lambda: now[0])
    assert await opened.load(1, LINK, _answer("song")) == "song"
    slow = asyncio.Event()
    with pytest.raises(links.NoAnswer):
        await opened.load(1, LINK, slow.wait())
    with pytest.raises(links.NoAnswer):
        await opened.load(1, LINK, _answer("song"))
    # Nobody else waits for that site, under any of its names; another one still works.
    with pytest.raises(links.NoAnswer):
        await opened.load(2, "http://other.example.org/", _answer("song"))
    assert await opened.load(2, "https://example.net/", _answer("song")) == "song"
    slow.set()
    await asyncio.sleep(0.01)
    assert await opened.load(1, LINK, _answer("song")) == "song"


async def test_links_have_a_limit_for_everybody_and_a_lost_one_is_forgotten(monkeypatch):
    monkeypatch.setattr(links, "WAIT_SECONDS", 0.001)
    now = [0.0]
    opened = links.OpenLinks(clock=lambda: now[0])

    class Timeout(OSError):
        """curl_cffi's, in place of asyncio's: our side stopped waiting, not Lavalink's."""

        code = 28

    async def given_up():
        raise Timeout

    for member in range(links.FOR_ALL):
        with pytest.raises(Timeout):
            await opened.load(member, f"https://site{member}.example/", given_up())
    with pytest.raises(links.NoAnswer):
        await opened.load(99, LINK, _answer("song"))
    now[0] = links.LOST_SECONDS + 1
    assert await opened.load(99, LINK, _answer("song")) == "song"


async def test_a_site_that_did_not_answer_is_left_alone_for_a_while(monkeypatch):
    monkeypatch.setattr(links, "WAIT_SECONDS", 0.001)
    now = [0.0]
    opened = links.OpenLinks(clock=lambda: now[0])
    with pytest.raises(links.NoAnswer):
        await opened.load(1, "https://a.silent.example/", asyncio.sleep(60))
    for _again in range(2):
        now[0] = links.SILENT_SECONDS - 1
        with pytest.raises(links.NoAnswer):
            await opened.load(2, "https://b.silent.example/", _answer("song"))
        assert await opened.load(2, LINK, _answer("song")) == "song"
    now[0] = links.SILENT_SECONDS + 1
    assert await opened.load(2, "https://b.silent.example/", _answer("song")) == "song"


@pytest.mark.parametrize("link, site", [
    ("https://a.b.example.com/x", "example.com"),
    ("http://Radio.Example.co.uk:8000", "example.co.uk"),
    ("http://a.q7z.cc/", "q7z.cc"),
    ("http://music.s3.amazonaws.com/a.mp3", "music.s3.amazonaws.com"),
    ("http://203.0.113.7/a.mp3", "203.0.113.7"),
    ("http://[2001:db8::1]/", "2001:db8::1"),
    ("http://host/", "host"),
    ("http://[bad", ""),
])
def test_the_site_of_a_link(link, site):
    assert links.site_of(link) == site


async def test_any_other_failure_frees_the_place():
    class Refusal(OSError):
        code = 7  # curl's: nobody answers at that address

    async def refused():
        raise Refusal

    opened = links.OpenLinks()
    for _again in range(links.FOR_ALL + 1):
        with pytest.raises(Refusal):
            await opened.load(1, LINK, refused())


async def test_saved_songs_do_not_wait_for_each_other(monkeypatch):
    monkeypatch.setattr(links, "WAIT_SECONDS", 0.001)
    opened = links.OpenLinks()
    with pytest.raises(links.NoAnswer):
        await opened.load(None, LINK, asyncio.Event().wait())
    assert await opened.load(None, "https://example.net/", _answer("song")) == "song"


# -- searches and starts --------------------------------------------------------------
async def test_a_link_with_no_room_left_does_not_bring_the_bot():
    cog = object.__new__(music.Music)
    cog.quotas, cog.open_links, cog.bot = QuotaRegistry(), links.OpenLinks(), None
    cog._nodes_available = lambda: True
    cog._guard_query = AsyncMock(return_value=True)
    cog.open_links._open = {object(): (5, float("inf"))}
    ctx = types.SimpleNamespace(
        author=types.SimpleNamespace(id=5), send=AsyncMock(), voice_client=None
    )
    await cog._play_query(ctx, "https://example.org/a.mp3")
    assert "I can't open links" in ctx.send.await_args.args[0]


async def test_play_stops_searching_for_a_member_who_asks_too_often():
    cog = object.__new__(music.Music)
    cog.quotas, cog.bot = QuotaRegistry(), None
    cog._nodes_available = lambda: True
    cog._guard_query = AsyncMock(return_value=True)
    for _again in range(SEARCH_USER_LIMIT):
        assert cog.quotas.search_user.hit(5)
    ctx = types.SimpleNamespace(
        author=types.SimpleNamespace(id=5), send=AsyncMock(), voice_client=None
    )
    await cog._play_query(ctx, "words")
    assert "Slow down" in ctx.send.await_args.args[0]


def test_songs_started_by_hand_are_counted_for_the_server():
    cog = types.SimpleNamespace(quotas=QuotaRegistry())
    guild = types.SimpleNamespace(id=9)
    player = types.SimpleNamespace(channel=types.SimpleNamespace(guild=guild))
    said = [music.may_start(cog, player) for _again in range(START_GUILD_LIMIT + 1)]
    assert said == [True] * START_GUILD_LIMIT + [False]


# -- lyrics -----------------------------------------------------------------------------
class _Refused(Exception):
    def __init__(self, status):
        self.status = status


def _lyrics_player(send):
    guild = types.SimpleNamespace(id=9)
    return types.SimpleNamespace(
        node=types.SimpleNamespace(send=send, session_id="s"),
        channel=types.SimpleNamespace(guild=guild),
        current=types.SimpleNamespace(identifier="v", title="Song", author="Singer"),
    )


async def test_a_lost_connection_is_not_remembered_as_no_lyrics():
    lyrics._known.clear()
    player = _lyrics_player(AsyncMock(return_value=None))  # what sonolink answers then
    assert not (await lyrics.fetch_lyrics(player)).has_lyrics
    assert lyrics.known(player.current) is None


@pytest.mark.parametrize("status, kept", [(404, True), (500, False), (None, False)])
async def test_no_lyrics_is_remembered_only_when_that_was_the_answer(status, kept):
    lyrics._known.clear()
    player = _lyrics_player(AsyncMock(side_effect=_Refused(status)))
    assert not (await lyrics.fetch_lyrics(player)).has_lyrics
    assert (lyrics.known(player.current) is not None) is kept


async def test_lyrics_found_are_asked_once(monkeypatch):
    lyrics._known.clear()
    answers = [[{"videoId": "v", "title": "Song"}], {"text": "la la", "source": "x"}]
    player = _lyrics_player(AsyncMock(side_effect=answers))
    assert lyrics.known(player.current) is None
    found = await lyrics.fetch_lyrics(player)
    assert found.text == "la la" and lyrics.known(player.current) is found
    now = lyrics.time.monotonic()
    later = types.SimpleNamespace(monotonic=lambda: now + lyrics.FOUND_SECONDS + 9)
    monkeypatch.setattr(lyrics, "time", later)
    assert lyrics.known(player.current) is None


def test_lyrics_are_shown_as_words_only():
    trap = "[click](https://example.org)"
    for words in (trap, "# BIG", "a **b"):
        shown = lyrics._fmt_line(words, bold=False)
        assert "\\" in shown and "](h" not in shown
    result = lyrics.LyricsResult(lyrics.KIND_PLAIN, None, (), f"one\n{trap}\n\nfour")
    player = types.SimpleNamespace(current=None)
    card = lyrics.StaticLyricsCard(None, player, result, None)
    assert "](h" not in card.pages[0] and card.pages[0].count("\n") == 3


async def test_two_clicks_on_follow_start_one_session(monkeypatch):
    monkeypatch.setattr(lyrics, "_may_drive", AsyncMock(return_value=True))
    song = types.SimpleNamespace(identifier="a", title="Song", author="Singer")
    timed = lyrics.LyricsResult(lyrics.KIND_TIMED, None, (), "")
    started, go = [], asyncio.Event()

    async def start(*_args):
        started.append(1)
        await go.wait()
        return lyrics.START_OK

    card = lyrics.StaticLyricsCard(
        types.SimpleNamespace(_start_lyrics_follow=start),
        types.SimpleNamespace(current=song, home=None), timed, song,
    )
    card._rerender = AsyncMock()
    clicks = [
        asyncio.create_task(card._follow(types.SimpleNamespace(
            response=types.SimpleNamespace(defer=AsyncMock())
        )))
        for _click in range(2)
    ]
    await asyncio.sleep(0)
    go.set()
    await asyncio.gather(*clicks)
    assert started == [1] and card._followed


# -- the panel ----------------------------------------------------------------------------
async def test_many_redraws_at_once_make_two_edits():
    panel = object.__new__(views.MusicController)
    panel._edits, panel._redraw_waits, panel._redraw_keeps = asyncio.Lock(), False, False
    panel.player, panel.message = types.SimpleNamespace(current=object()), object()
    drawn, discord_answers = [], asyncio.Event()
    panel._build = lambda *, keep_rendered_id: drawn.append(keep_rendered_id)
    panel._edit_message = discord_answers.wait
    asked = [asyncio.create_task(panel._rerender(keep_rendered_id=True)) for _ in range(9)]
    asked.append(asyncio.create_task(panel._rerender()))
    await asyncio.sleep(0)
    discord_answers.set()
    await asyncio.gather(*asked)
    # The last one asked for more than a new time: the one that waited does it for all.
    assert len(drawn) == 2 and drawn[1] is False and not panel._edits.locked()


# -- votes ----------------------------------------------------------------------------------
def test_the_vote_of_somebody_who_left_does_not_count():
    here = [types.SimpleNamespace(id=uid, bot=False) for uid in range(1, 6)]
    channel = types.SimpleNamespace(members=here, guild=types.SimpleNamespace(id=7))
    song = types.SimpleNamespace(identifier="a", title="[x](https://example.org) @everyone")
    player = types.SimpleNamespace(current=song, channel=channel, dj=None)
    vote = voteskip.SkipVote(
        cog=None, player=player, channel=channel, track=song, initiator=here[0],
        registry=voteskip.SkipVotes(), guild_id=7,
    )
    vote.record(2)
    assert vote.count() == 2
    here.pop(0)
    assert vote.count() == 1
    assert "](https" not in vote._track_title


# -- other commands ---------------------------------------------------------------------------
async def test_a_few_signs_that_make_a_long_drawing_are_refused(monkeypatch):
    draw = AsyncMock()
    monkeypatch.setattr(fun.rendering, "run_image_job", draw)
    ctx = types.SimpleNamespace(invoked_subcommand=None, send=AsyncMock())
    command = next(
        cog for cog in vars(fun).values()
        if isinstance(cog, type) and "ascii" in vars(cog)
    ).ascii
    await command.callback(types.SimpleNamespace(bot=None), ctx, msg="\ufdfa" * 20)
    draw.assert_not_awaited()
    assert "too long" in ctx.send.await_args.args[0]


async def test_one_member_does_not_take_every_anilist_request():
    cog = AniList.__new__(AniList)
    cog._throttle = AniListThrottle()
    ctx = types.SimpleNamespace(author=types.SimpleNamespace(id=5), send=AsyncMock())
    said = [await cog._turned_away(ctx) for _again in range(LOOKUP_LIMIT + 1)]
    assert said == [False] * LOOKUP_LIMIT + [True]
    ctx.send.assert_awaited_once()


@pytest.mark.parametrize("module, writes, slash, silent", [
    ("cogs.fun.fun", False, False, True),
    ("cogs.fun.fun", True, False, False),
    ("cogs.fun.fun", False, True, False),
    ("cogs.moderation.moderation", False, False, False),
    ("cogs.music.music", False, False, False),
])
def test_a_text_command_where_the_bot_cannot_write_says_nothing(module, writes, slash, silent):
    allowed = discord.Permissions(send_messages=writes)
    ctx = types.SimpleNamespace(
        guild=types.SimpleNamespace(me=None), interaction=object() if slash else None,
        command=types.SimpleNamespace(module=module),
        channel=types.SimpleNamespace(permissions_for=lambda _me: allowed),
    )
    assert core.Yasuho._must_stay_silent(ctx) is silent


async def test_that_command_is_not_run(monkeypatch):
    ran = AsyncMock()
    monkeypatch.setattr(core.commands.Bot, "invoke", ran)
    monkeypatch.setattr(core.suggestions, "mistyped_subcommand", lambda _ctx: None)
    for silent in (True, False):
        said = staticmethod(lambda _ctx, answer=silent: answer)
        monkeypatch.setattr(core.Yasuho, "_must_stay_silent", said)
        monkeypatch.setattr(core.Yasuho, "_refused_too_often", lambda *_a: False)
        bot = object.__new__(core.Yasuho)
        bot.blacklist = ()
        ctx = types.SimpleNamespace(author=discord.Object(1), command=None)
        await core.Yasuho.invoke(bot, ctx)
        assert ran.await_count == (not silent)


async def test_a_panel_asked_for_an_older_song_is_not_drawn():
    cog = object.__new__(music.Music)
    lock = asyncio.Lock()
    cog._controller_locks, cog._controller_turns = {9: lock}, {}
    cog._controllers = None  # reading it means drawing
    cog._read_panel_settings = AsyncMock()
    guild = types.SimpleNamespace(id=9)
    player = types.SimpleNamespace(
        home=object(), channel=types.SimpleNamespace(guild=guild), current=None
    )
    await lock.acquire()
    old = asyncio.create_task(cog._send_controller(player, object(), dedupe=True))
    await asyncio.sleep(0.01)
    new = asyncio.create_task(cog._send_controller(player, object(), dedupe=True))
    await asyncio.sleep(0.01)
    lock.release()
    done = await asyncio.gather(old, new, return_exceptions=True)
    assert done[0] is None and isinstance(done[1], AttributeError)


async def test_the_members_of_a_huge_server_are_not_loaded(monkeypatch):
    guild = types.SimpleNamespace(
        chunked=False, member_count=members.MAX_LOADED + 1, chunk=AsyncMock()
    )
    assert not await members.load_all(guild)
    guild.chunk.assert_not_awaited()
    guild.member_count = 10
    assert await members.load_all(guild)
    monkeypatch.setattr(members, "LOAD_SECONDS", 0.01)
    guild.chunk = asyncio.Event().wait
    assert not await members.load_all(guild)
