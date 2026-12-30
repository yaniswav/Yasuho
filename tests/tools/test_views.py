"""Unit tests for the shared View bases (tools.views).

Focused on the one behaviour every Components V2 surface inherits and none of
them restates: the TIMEOUT edit. A LayoutView carries its text INSIDE the view,
so re-sending the view re-sends every TextDisplay - and several layouts hold raw
``<@id>`` / ``<@&id>`` tokens (the hall-of-fame podium, the seasons panel's
champion role, the reminders card). discord.py folds the CLIENT default
(core.Yasuho: users=True) into any edit that does not pass allowed_mentions, so
an unsuppressed timeout edit would PING those members three minutes after the
fact for a message nobody touched. The base must therefore always pass
``AllowedMentions.none()``.

No network, no Discord, no DB: a recording fake message is all the timeout path
needs.
"""

import types

import discord

from tools.views import AuthorLayoutView, AuthorView, PrivateView


class _FakeMessage:
    def __init__(self):
        self.edits = []
        self.raises = None

    async def edit(self, **kwargs):
        if self.raises is not None:
            raise self.raises
        self.edits.append(kwargs)


class _Card(AuthorLayoutView):
    """A minimal layout with one button, the shape every panel shares."""

    def __init__(self, author_id=1):
        super().__init__(author_id)
        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay("<@42> won the season"))
        container.add_item(
            discord.ui.ActionRow(discord.ui.Button(label="Prev"))
        )
        self.add_item(container)


def _http_exc():
    return discord.HTTPException(
        type("R", (), {"status": 500, "reason": "err"})(), "boom"
    )


async def test_layout_timeout_edit_suppresses_every_mention():
    view = _Card()
    view.message = _FakeMessage()

    await view.on_timeout()

    assert len(view.message.edits) == 1
    kwargs = view.message.edits[0]
    assert kwargs["view"] is view
    mentions = kwargs["allowed_mentions"]
    # none(): no @everyone, no roles, no users, no replied-user - a greyed-out
    # panel notifies nobody.
    assert mentions.everyone is False
    assert mentions.roles is False
    assert mentions.users is False
    assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()


async def test_layout_timeout_still_disables_every_control():
    view = _Card()
    view.message = _FakeMessage()

    await view.on_timeout()

    buttons = [
        child
        for child in view.walk_children()
        if isinstance(child, discord.ui.Button)
    ]
    assert buttons and all(button.disabled for button in buttons)


async def test_layout_timeout_without_a_message_is_a_quiet_noop():
    view = _Card()  # never sent, so self.message is None
    await view.on_timeout()  # must not raise


async def test_layout_timeout_swallows_an_http_failure():
    view = _Card()
    view.message = _FakeMessage()
    view.message.raises = _http_exc()

    await view.on_timeout()  # a dead message must not crash the timeout task

    assert view.message.edits == []


async def test_plain_authorview_timeout_still_edits_the_message():
    """The non-layout base is untouched by the mention fix: a plain View's
    content lives on the MESSAGE, not in the view, so its timeout edit does not
    resend any text and has nothing to re-parse."""
    view = AuthorView(1)
    view.add_item(discord.ui.Button(label="ok"))
    view.message = _FakeMessage()

    await view.on_timeout()

    assert len(view.message.edits) == 1
    assert view.message.edits[0]["view"] is view
    assert all(child.disabled for child in view.children)


# ---------------------------------------------------------------------------
# PrivateView: a menu only its reader sees.
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self):
        self.sent = []

    async def send_message(self, content=None, **kwargs):
        self.sent.append((content, kwargs))


class _PrivateInteraction:
    def __init__(self, failure=None):
        self.response, self.edits, self.failure = _Response(), [], failure

    async def edit_original_response(self, **kwargs):
        if self.failure is not None:
            raise self.failure
        self.edits.append(kwargs)


async def test_an_expired_private_menu_is_greyed_out():
    view = PrivateView(timeout=60)
    view.add_item(discord.ui.Button(label="x"))
    interaction = _PrivateInteraction()
    await view.send(interaction, "Pick one")
    [(content, kwargs)] = interaction.response.sent
    assert (content, kwargs["view"], kwargs["ephemeral"]) == ("Pick one", view, True)

    await view.on_timeout()
    assert [edit["view"] for edit in interaction.edits] == [view]
    assert view.children[0].disabled


async def test_a_private_menu_that_is_gone_expires_quietly():
    view = PrivateView(timeout=60)
    response = types.SimpleNamespace(status=404, reason="Not Found")
    await view.send(_PrivateInteraction(discord.NotFound(response, "gone")))
    await view.on_timeout()
    await PrivateView(timeout=60).on_timeout()  # never opened
