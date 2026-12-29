"""The sentences a member reads when a command refuses what they typed."""

import types

import pytest
from discord.ext import commands

from cogs.system import error_text
from tools import i18n
from tools.time import bad_duration


def _refused(converter, text, kind=commands.BadArgument):
    return kind(f'Converting to "{converter}" failed for parameter "count".')


@pytest.mark.parametrize(
    "error, english, french",
    [
        (_refused("int", "x"), "Give me a whole number, like `10`.",
         "Donne-moi un nombre entier, comme `10`."),
        (_refused("float", "x"), "Give me a number, like `1.5`.",
         "Donne-moi un nombre, comme `1.5`."),
        (commands.MemberNotFound("bob"), "I can't find the member `bob` in this server.",
         "Je ne trouve pas le membre `bob` sur ce serveur."),
        (commands.RoleNotFound("`x`"), "I can't find the role `'x'`.",
         "Je ne trouve pas le rôle `'x'`."),
        (commands.RangeError(50, 1, 31), "Give me a number from 1 to 31.",
         "Donne-moi un nombre entre 1 et 31."),
        (commands.RangeError(0, 1, None), "Give me a number, 1 at least.",
         "Donne-moi un nombre, 1 au minimum."),
        (commands.RangeError("x" * 50, None, 10),
         "That text is too long: 10 characters at most.",
         "Ce texte est trop long : 10 caractères au maximum."),
        (commands.BadArgument("Déjà traduit."), "Déjà traduit.", "Déjà traduit."),
        (commands.BadArgument(""), "That value isn't valid.",
         "Cette valeur n'est pas valide."),
        (commands.BadInviteArgument("zzz"), "That value isn't valid.",
         "Cette valeur n'est pas valide."),
    ],
)  # fmt: skip
def test_a_refused_value(error, english, french):
    assert error_text.refused_value(error) == english
    with i18n.locale("fr"):
        assert error_text.refused_value(error) == french


def test_choices_and_unions():
    param = types.SimpleNamespace(name="mode", displayed_name="mode")
    literal = commands.BadLiteralArgument(param, ("on", "off"), [], "maybe")
    assert error_text.refused_value(literal) == "Choose one of these: `on`, `off`."
    union = commands.BadUnionArgument(
        param, (int, str), [commands.MemberNotFound("bob"), commands.RoleNotFound("bob")]
    )
    assert error_text.refused_value(union).startswith("I can't find the member")
    # It also takes people who left: they need not be in the server.
    union.errors.append(commands.UserNotFound("bob"))
    assert error_text.refused_value(union) == "I can't find the user `bob`."


@pytest.mark.parametrize("locale", ["en", "fr", "es", "el", "ja", "zh_CN", "zh_TW"])
def test_a_bad_duration_fits_in_the_form(locale):
    with i18n.locale(locale):
        flag = i18n._("Not accepted: {error}").format(error=bad_duration())
    assert len(flag) <= 100


def test_missing_permissions():
    one = commands.MissingPermissions(["ban_members"])
    two = commands.BotMissingPermissions(["ban_members", "manage_roles"])
    with i18n.locale("fr"):
        assert error_text.missing_permissions(one, "ban") == (
            "Il te faut la permission **Bannir des membres** pour utiliser `ban`."
        )
        assert "**Bannir des membres, Gérer les rôles**" in (
            error_text.missing_permissions(two, "ban")
        )


@pytest.mark.parametrize(
    "seconds, words",
    [(0.2, "1 second"), (2.1, "3 seconds"), (60, "1 minute"), (3725, "1 hour and 2 minutes")],
)
def test_a_cooldown_is_said_in_words(seconds, words):
    assert error_text.wait(seconds) == words
