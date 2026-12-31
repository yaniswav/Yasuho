"""``/music block``: a member kept out of the music until the session ends.

The rule sits at the gates every act on the music goes through, so each test drives
a real gate or the real command on stand-ins: no node, no gateway, no database.
"""

import types
from unittest.mock import AsyncMock

import discord
import pytest
import sonolink

from cogs.music import blocks, fairqueue, lyrics, music, views, voteskip
from cogs.music.links import OpenLinks
from tools.quotas import QuotaRegistry

REFUSED = "blocked you from the music"


class _Player(sonolink.Player):
    def __init__(self, channel):
        # No super().__init__: a real Player wants a live node.
        self.channel = channel
        self.dj = None
        self.absent_dj_id = None
        self.blocked = set()
        self.home = None
        self.home_provisional = False
        self.controller = None
        self._queue = None
        self._current = None

    @property
    def queue(self):
        return self._queue

    @property
    def current(self):
        return self._current


def _member(uid, channel, *, bot=False):
    member = types.SimpleNamespace(
        id=uid,
        bot=bot,
        mention=f"<@{uid}>",
        voice=types.SimpleNamespace(channel=channel),
    )
    channel.members.append(member)
    return member


class _Room:
    """A live session: its DJ (1), a server manager (2) and two listeners (3, 4)."""

    def __init__(self):
        self.guild = types.SimpleNamespace(id=9)
        self.channel = types.SimpleNamespace(id=5, guild=self.guild, members=[])
        self.dj, self.manager, self.listener, self.other = (
            _member(uid, self.channel) for uid in (1, 2, 3, 4)
        )
        self.player = _Player(self.channel)
        self.player.dj = self.dj
        self.player._queue = _Queue()
        self.guild.voice_client = self.player
        self.cog = object.__new__(music.Music)
        self.cog._snapshot = AsyncMock()
        self.cog.quotas, self.cog.open_links = QuotaRegistry(), OpenLinks()
        self.cog.skip_votes = voteskip.SkipVotes()
        self.cog.bot = types.SimpleNamespace(
            db_pool=None, user=types.SimpleNamespace(id=999)
        )
        self.cog._is_247_active = lambda _guild_id: False
        self.cog._nodes_available = lambda: True
        self.cog._guard_query = AsyncMock(return_value=True)

        async def is_manager(_player, actor):
            return actor.id == self.manager.id

        self.cog._is_music_manager = is_manager

    def ctx(self, author):
        answers = []

        async def send(content=None, **kwargs):
            answers.append((content, kwargs))

        return types.SimpleNamespace(
            author=author,
            guild=self.guild,
            channel=types.SimpleNamespace(id=77),
            voice_client=self.player,
            send=send,
            answers=answers,
        )

    async def run(self, command, author, *args):
        ctx = self.ctx(author)
        await getattr(music.Music, command).callback(self.cog, ctx, *args)
        assert ctx.answers and all(kwargs.get("ephemeral") for _, kwargs in ctx.answers)
        return ctx.answers[-1][0]


class _Queue:
    def __init__(self):
        self._items = []

    @property
    def tracks(self):
        return list(self._items)

    def remove_at(self, index):
        return self._items.pop(index)


def _song(requester, **extras):
    extras = types.SimpleNamespace(requester=requester, **extras)
    return types.SimpleNamespace(title=f"by {requester}", extras=extras)


@pytest.fixture
def room():
    return _Room()


async def test_the_dj_and_a_manager_can_block_and_undo_it(room):
    for author in (room.dj, room.manager):
        assert "can no longer add songs" in await room.run("block", author, room.listener)
        assert blocks.is_blocked(room.player, room.listener)
        assert not blocks.is_blocked(room.player, room.other)
        assert "can use the music again" in await room.run(
            "unblock", author, room.listener
        )
        assert not blocks.is_blocked(room.player, room.listener)
    assert "is not blocked" in await room.run("unblock", room.dj, room.listener)


async def test_a_listener_blocks_nobody_even_without_a_dj(room):
    """Without a DJ everybody has the controls: not this one."""
    for dj in (room.dj, None):
        room.player.dj = dj
        for command in ("block", "unblock"):
            assert "can control playback" in await room.run(
                command, room.other, room.listener
            )
        assert room.player.blocked == set()


async def test_some_members_cannot_be_blocked(room):
    robot = _member(8, room.channel, bot=True)
    for author, member in (
        (room.dj, room.manager),
        (room.dj, room.dj),
        (room.manager, room.manager),
        (room.dj, robot),
    ):
        assert "You can't block" in await room.run("block", author, member)
    assert room.player.blocked == set()


async def test_blocking_the_dj_hands_the_controls_over(room):
    room.player.absent_dj_id = room.dj.id
    await room.run("block", room.manager, room.dj)
    assert room.player.dj is room.manager
    assert room.player.absent_dj_id is None
    room.cog._snapshot.assert_awaited()


async def test_the_waiting_songs_leave_only_when_asked(room):
    songs = [_song(3), _song(4), _song(3), _song(3, radio=True)]
    room.player.queue._items.extend(songs)
    await room.run("block", room.dj, room.listener)
    assert room.player.queue.tracks == songs
    assert "2 waiting songs were removed" in await room.run(
        "block", room.dj, room.listener, True
    )
    # A station's song is nobody's request.
    assert room.player.queue.tracks == [songs[1], songs[3]]
    assert fairqueue.drop_queued_by(room.player.queue, 3) == 0


async def test_a_blocked_member_is_refused_by_every_command(room):
    room.player.blocked.add(room.listener.id)
    room.player.dj = None  # the controls are open to the room, not to them
    for command in ("pause", "resume", "skip", "stop", "shuffle", "clearqueue"):
        assert REFUSED in await room.run(command, room.listener)
    ctx = room.ctx(room.listener)
    await room.cog._play_query(ctx, "a song")
    assert await room.cog._connect_for_playlist(ctx) is None
    assert [REFUSED in text for text, _ in ctx.answers] == [True, True]
    assert not await room.cog._may_rebind_home(room.player, room.listener)
    assert await room.cog._may_rebind_home(room.player, room.other)


async def test_a_blocked_member_still_reads_the_queue(room):
    room.player.blocked.add(room.listener.id)
    ctx = room.ctx(room.listener)
    assert await room.cog._require_player(ctx, in_channel=False) is room.player
    assert ctx.answers == []


async def test_a_blocked_member_is_refused_by_every_button(room, make_interaction):
    class _Member(discord.Member):
        def __init__(self, member):
            self._member = member

        id = property(lambda self: self._member.id)
        voice = property(lambda self: self._member.voice)

    room.player.blocked.add(room.listener.id)
    for member, allowed in ((room.listener, False), (room.other, True)):
        interaction = make_interaction(user_id=member.id)
        interaction.guild, interaction.user = room.guild, _Member(member)
        assert await views._ensure_in_voice(room.player, interaction) is allowed
        assert bool(interaction.sent) is not allowed
        if not allowed:
            assert REFUSED in interaction.sent[0][0][0]


async def test_a_blocked_member_does_not_vote(room, make_interaction):
    room.player.blocked.add(room.listener.id)
    votes = []
    vote = types.SimpleNamespace(
        player=room.player,
        count=lambda: 1,
        required=lambda: 2,
        record=lambda uid: votes.append(uid) or voteskip.VOTE_ALREADY,
    )
    button = voteskip._VoteButton(vote)
    for member in (room.listener, room.other):
        interaction = make_interaction(user_id=member.id)
        interaction.user = member
        await button.callback(interaction)
        if member is room.listener:
            assert REFUSED in interaction.sent[0][0][0]
    assert votes == [room.other.id]


async def test_blocked_members_do_not_weigh_on_a_vote(room, monkeypatch):
    """Neither the vote they cast nor their place in the room."""
    vote = voteskip.SkipVote(
        cog=room.cog, player=room.player, channel=None, track=None,
        initiator=room.listener, registry=room.cog.skip_votes, guild_id=9,
    )
    room.cog.skip_votes._votes[9] = vote
    assert (vote.count(), vote.required()) == (1, 2)
    _member(5, room.channel)
    assert vote.required() == 3
    room.player.blocked.add(5)
    await room.run("block", room.dj, room.listener)
    assert (vote.count(), vote.required()) == (0, 2)
    await room.run("block", room.dj, room.other)
    assert vote.required() == 1  # the DJ and the manager are left


async def test_a_block_can_make_a_vote_pass(room):
    """Two of five have voted, three were needed: with one blocked, two are enough."""
    _member(5, room.channel)
    vote = voteskip.SkipVote(
        cog=room.cog, player=room.player, channel=None, track=None,
        initiator=room.listener, registry=room.cog.skip_votes, guild_id=9,
    )
    room.cog.skip_votes._votes[9] = vote
    room.cog._execute_skip = AsyncMock(return_value=(voteskip.SKIP_RESULT_ENDED, None))
    assert vote.record(4) == voteskip.VOTE_COUNTED
    await room.run("block", room.dj, _guest(room, 5))
    room.cog._execute_skip.assert_awaited_once_with(room.player)
    assert vote.resolved and room.cog.skip_votes.get(9) is None


def _guest(room, uid):
    return next(member for member in room.channel.members if member.id == uid)


async def test_a_dj_who_drops_out_can_still_undo_their_blocks(room):
    """Alone with someone blocked, a room without a DJ has nobody to unblock them."""
    room.channel.members[:] = [room.dj, room.listener]
    room.player.blocked.add(room.listener.id)
    room.dj.guild = room.guild
    room.cog._pending_watches = types.SimpleNamespace(pop=lambda *_: None)
    here, away = (types.SimpleNamespace(channel=c) for c in (room.channel, None))
    room.channel.members.remove(room.dj)
    await room.cog.on_voice_state_update(room.dj, here, away)
    assert room.player.dj is None and room.player.absent_dj_id == room.dj.id
    room.channel.members.append(room.dj)
    await room.cog.on_voice_state_update(room.dj, away, here)
    assert room.player.dj is room.dj


async def test_a_block_during_the_search_counts(room):
    async def search(*_args, **_kwargs):
        room.player.blocked.add(room.listener.id)
        return types.SimpleNamespace(
            is_error=lambda: False, is_empty=lambda: False, result=[_song(3)]
        )

    room.cog.bot.sl_client = types.SimpleNamespace(search_track=search)
    ctx = room.ctx(room.listener)
    ctx.channel = room.player.home = types.SimpleNamespace(id=77)
    await room.cog._play_query(ctx, "a song")
    assert [REFUSED in text for text, _ in ctx.answers] == [True]
    assert room.player.queue.tracks == []


async def test_play_turns_a_blocked_member_away_before_it_answers_in_public(room):
    room.player.blocked.add(room.listener.id)
    ctx = room.ctx(room.listener)  # has no defer: one would fail here
    await music.Music.play.callback(room.cog, ctx, query="a song")
    [(text, kwargs)] = ctx.answers
    assert REFUSED in text and kwargs["ephemeral"]


async def test_a_refusal_never_pings_the_dj(room):
    ctx = room.ctx(room.other)
    await music.Music.block.callback(room.cog, ctx, room.listener)
    [(text, kwargs)] = ctx.answers
    assert "<@1>" in text and kwargs["allowed_mentions"].users is False


async def test_a_blocked_member_does_not_drive_the_lyrics(room, make_interaction):
    room.player.blocked.add(room.listener.id)
    for member, allowed in ((room.listener, False), (room.other, True)):
        interaction = make_interaction(user_id=member.id)
        interaction.user = member
        assert await lyrics._may_drive(room.player, interaction) is allowed
        assert bool(interaction.sent) is not allowed
