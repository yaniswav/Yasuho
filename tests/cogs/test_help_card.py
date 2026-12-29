"""What ``?help <anything>`` answers, and the text of the cards."""

import gettext
import pathlib
import types
import typing

import discord
import pytest
from discord.ext import commands

from tests.test_command_tree_capacity import _tree

from cogs.system import help as help_mod
from cogs.system import help_card
from tools import i18n, permission_names

_LOCALES = pathlib.Path(__file__).resolve().parents[2] / "locales"


# -- the texts -----------------------------------------------------------------


@pytest.mark.parametrize("code", ["fr", "es", "el", "ja", "zh_CN", "zh_TW"])
def test_every_line_of_the_help_is_translated(code):
    """A new command must have its sentence translated: text-only commands are listed
    in cogs/system/help_card.py, the others come from the slash tree."""
    lines = _tree()["help"]
    assert len(lines) > 300
    with open(_LOCALES / code / "LC_MESSAGES" / "yasuho.mo", "rb") as fp:
        known = gettext.GNUTranslations(fp)._catalog
    assert not {name: text for name, text in lines.items() if text not in known}


def test_every_permission_a_command_asks_for_has_a_name():
    asked = _tree()["permissions"]
    assert "manage_guild" in asked
    assert not set(asked) - set(permission_names._NAMES)
    # One nobody listed still reads as words.
    assert permission_names.name("use_soundboard") == "Use Soundboard"


def test_every_cog_that_shares_a_page_has_a_heading():
    for _emoji, _name, _description, cogs in help_mod.CATEGORIES:
        if len(cogs) > 1:
            assert not set(cogs) - set(help_mod.GROUP_LABELS)
    names = {name for _emoji, name, _description, _cogs in help_mod.CATEGORIES}
    assert help_mod.STAFF_CATEGORIES <= names


# -- the card ------------------------------------------------------------------


class Moderation(commands.Cog):
    @commands.hybrid_command(aliases=["b"])
    @commands.has_permissions(ban_members=True)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.cooldown(1, 5)
    async def ban(self, ctx, member: str, *, reason: str = None):
        """Ban a member from the server.

        Notes for developers.
        """

    @commands.group(name="case", aliases=["c"], invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def case(self, ctx):
        """Show a single moderation case by its number."""

    @case.command(name="edit", aliases=["e"])
    async def case_edit(self, ctx, number: int):
        pass

    @case.command(name="secret", hidden=True)
    async def case_secret(self, ctx):
        pass


class Music(commands.Cog):
    @commands.command()
    async def play(self, ctx):
        """Play a track or playlist, or add it to the queue."""

    @commands.command()
    async def music(self, ctx):
        """x"""


@pytest.fixture
async def bot():
    bot = commands.Bot("?", intents=discord.Intents.none(), help_command=None)
    await bot.add_cog(Moderation())
    await bot.add_cog(Music())
    return bot


async def test_a_card_reads_as_sentences(bot):
    ban = bot.get_command("ban")
    ban.app_command.get_parameter("member")._Parameter__parent.description = (
        "The member to ban."
    )
    assert help_card.blocks(ban, "?") == [
        "### `?ban`",
        "Ban a member from the server.",
        "**How to type it**\n`?ban <member> [reason]`\n`member` - The member to ban.",
        "Also: `?b`\nNeeds: Manage Roles, Ban Members",
    ]
    with i18n.locale("fr"):
        text = "\n".join(help_card.blocks(ban, "?"))
    assert "Bannit un membre du serveur." in text
    assert "Il faut : Gérer les rôles, Bannir des membres" in text
    assert "Le membre à bannir." in text


async def test_a_group_shows_its_subcommands_and_only_the_needs_that_apply(bot):
    case = bot.get_command("case")
    assert help_card.blocks(case, "?")[-1] == (
        "**Subcommands**\n`?case edit` - No description provided."
    )
    assert help_card.line(case, "?").endswith(" (1 subcommand)")
    edit = help_card.blocks(bot.get_command("case edit"), "?")
    # The group runs its own checks only when it is invoked itself.
    assert edit[-1] == "Also: `?case e`"
    bot.get_command("case").invoke_without_command = False
    edit = help_card.blocks(bot.get_command("case edit"), "?")
    assert edit[-1] == "Also: `?case e`\nNeeds: Manage Messages"


async def test_how_to_type_it_shows_what_the_text_command_reads():
    @commands.command()
    async def many(
        ctx,
        users: commands.Greedy[discord.User],
        mode: typing.Optional[typing.Literal["one", "all"]] = None,
        *,
        reason: str = None,
        repeat: str = None,
    ):
        pass

    assert help_card.blocks(many, "?")[2] == (
        "**How to type it**\n`?many <users>... [mode] [reason]`\n"
        "`mode` (`one`, `all`) (optional)"
    )


async def test_the_options_of_a_group_that_runs_by_itself_are_described():
    @commands.hybrid_group(fallback="view")
    @discord.app_commands.describe(member="Whose list to show.")
    async def notes(ctx, member: str = None):
        """Show the notes."""

    assert "`member` - Whose list to show. (optional)" in help_card.blocks(notes, "?")[2]


# -- what was typed --------------------------------------------------------------


@pytest.fixture
def ask(bot, monkeypatch):
    """``await ask("ban")``: which answer ``?help ban`` gives."""

    async def ask(text, prefix="?", owner=False):
        said = []
        help_command = help_mod.YasuhoHelp()
        help_command.context = types.SimpleNamespace(
            clean_prefix=prefix, bot=bot, interaction=None, author=None
        )

        async def is_owner(_user):
            return owner

        monkeypatch.setattr(bot, "is_owner", is_owner)

        async def home(_mapping, position=None):
            said.append(("page", position))

        async def card(command):
            said.append(("card", command.qualified_name))

        def unknown(typed, close, _prefix):
            said.append(("unknown", typed, [c.qualified_name for c in close]))
            return ["x"]

        async def nothing(view):
            pass

        monkeypatch.setattr(help_command, "send_bot_help", home)
        monkeypatch.setattr(help_command, "send_command_help", card)
        monkeypatch.setattr(help_command, "_send", nothing)
        monkeypatch.setattr(help_mod, "unknown_blocks", unknown)
        await help_command.command_callback(help_command.context, command=text)
        (answer,) = said
        return answer

    return ask


@pytest.mark.parametrize(
    "typed, answer",
    [
        (None, ("page", None)),
        ("?", ("page", None)),
        ("ban", ("card", "ban")),
        ("BAN", ("card", "ban")),
        ("?ban", ("card", "ban")),
        ("/ban", ("card", "ban")),
        ("b", ("card", "ban")),
        ("ban @bob", ("card", "ban")),
        ("case  edit", ("card", "case edit")),
        ("case edit 4", ("card", "case edit")),
        # A command wins over the category of the same name.
        ("music", ("card", "music")),
        ("Moderation", ("page", 1)),
        ("modération", ("page", 1)),
        ("members and messages", ("page", 1)),
        ("bna", ("unknown", "bna", ["ban"])),
        ("case edti", ("unknown", "case edti", ["case edit"])),
        # Nothing close: the group's own card lists what it has.
        ("case zzzzzz", ("card", "case")),
        ("zzzzzzzz", ("unknown", "zzzzzzzz", [])),
    ],
)
async def test_help_always_leads_somewhere(ask, typed, answer):
    assert await ask(typed) == answer


async def test_a_hidden_command_is_only_shown_to_the_owner(ask):
    assert await ask("case secret") == ("unknown", "case secret", ["case"])
    assert await ask("case secret", owner=True) == ("card", "case secret")


async def test_a_letter_prefix_does_not_eat_the_first_letter(ask):
    assert await ask("music", prefix="m") == ("card", "music")
    assert await ask("mban", prefix="m") == ("card", "ban")
    assert await ask("m ban", prefix="m ") == ("card", "ban")
    assert await ask("moderation", prefix="m") == ("page", 1)
    assert await ask("bna", prefix="b") == ("unknown", "bna", ["ban"])


async def test_the_whole_name_of_a_category_wins_over_its_first_word(ask, monkeypatch):
    category = {"name": "Ban & Kick", "groups": []}
    monkeypatch.setattr(help_mod, "build_categories", lambda _bot: [category])
    assert await ask("ban & kick") == ("page", 0)
    assert await ask("ban") == ("card", "ban")


async def test_a_category_answers_to_its_translated_name(ask):
    with i18n.locale("fr"):
        assert await ask("musique") == ("page", 0)
        assert await ask("Modération") == ("page", 1)


async def test_an_unknown_name_is_quoted_harmlessly(bot):
    sent = []

    async def send(**kwargs):
        sent.append(kwargs)

    help_command = help_mod.YasuhoHelp()
    help_command.context = types.SimpleNamespace(
        clean_prefix="?", bot=bot, interaction=None,
        channel=types.SimpleNamespace(send=send),
    )  # fmt: skip
    blocks = help_mod.unknown_blocks("`<@1>` " + "x" * 300, [bot.get_command("ban")], "?")
    await help_command._send(view=help_mod._HelpCard(blocks))
    (kwargs,) = sent
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}
    texts = [
        item.content for item in kwargs["view"].walk_children() if hasattr(item, "content")
    ]
    first, *_rest = texts[1].split("\n")
    assert first.count("`") == 2 and len(first) < 90
    assert "`?ban` - Ban a member from the server." in texts[1]


# -- /help command ---------------------------------------------------------------


async def test_the_command_option_is_found_by_name_then_by_meaning(bot):
    def names(typed):
        return [c.value for c in help_mod.suggest_commands(bot, typed)]

    assert names("ban") == ["ban"]
    assert names("/case e") == ["case edit"]
    assert [c.value for c in help_mod.suggest_commands(bot, "?ban", "?")] == ["ban"]
    # By an alias, and by what it does.
    assert names("b")[0] == "ban"
    assert names("queue") == ["play"]
    # Subcommands wait for something to be typed; hidden ones never show.
    assert "case" in names("") and "case edit" not in names("")
    assert "case secret" not in names("case")
    with i18n.locale("fr"):
        (choice,) = help_mod.suggest_commands(bot, "bannit")
        assert choice.name == "ban - Bannit un membre du serveur."
        assert names("ajoute a la file") == names("Ajoute à la FILE") == ["play"]


@pytest.mark.parametrize(
    "typed, expected", [("case edit", "### `?case edit`"), ("zzzzzzzz", "### Help")]
)
async def test_slash_help_shows_one_card_privately(
    bot, make_interaction, monkeypatch, typed, expected
):
    async def is_owner(_user):
        return False

    monkeypatch.setattr(bot, "is_owner", is_owner)
    bot.prefixes, bot.default_prefix = {}, "?"
    inter = make_interaction(user_id=7)
    inter.client, inter.guild = bot, None
    await help_mod.Help.slash_help.callback(object(), inter, command=typed)
    ((_args, kwargs),) = inter.sent
    assert kwargs["ephemeral"] is True
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}
    texts = [c.content for c in kwargs["view"].walk_children() if hasattr(c, "content")]
    assert texts[0] == expected


async def test_the_home_arrow_works_and_the_page_is_translated(bot):
    context = types.SimpleNamespace(
        author=types.SimpleNamespace(id=1), bot=bot, clean_prefix="?", guild=None
    )
    view = help_mod.HelpView(
        types.SimpleNamespace(context=context), help_mod.build_categories(bot)
    )

    async def no_home(_container):
        return None

    view._build_home = no_home

    def buttons():
        return [
            item for item in view.walk_children() if isinstance(item, help_mod._NavButton)
        ]

    with i18n.locale("fr"):
        await view.rebuild()
        assert [b.disabled for b in buttons()] == [True, True, False]
        assert buttons()[1].label == "Accueil"
        assert view._select_options()[0].label == "Musique"
        view.index = 1
        await view.rebuild()
        assert [b.disabled for b in buttons()] == [False, False, True]
        page = "\n".join(
            item.content for item in view.walk_children() if hasattr(item, "content")
        )
    assert "🛡️ Modération" in page
    # One heading only: it would repeat the title.
    assert "Membres et messages" not in page


def test_the_first_word_of_a_category_is_enough():
    categories = [
        {"name": "Fun & Games", "groups": [("Games", [])]},
        {"name": "Roles & Access", "groups": [("ReactionRoles", [])]},
    ]
    assert help_mod.find_category(categories, "roles") == 1
    assert help_mod.find_category(categories, "games") == 0
    assert help_mod.find_category(categories, "rol") is None
    with i18n.locale("fr"):
        assert help_mod.find_category(categories, "Rôles") == 1
