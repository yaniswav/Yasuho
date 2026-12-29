"""No button, menu or form may carry a text that can never be translated.

A decorator argument and a class keyword are evaluated once, at import, where no
member's language is known. ``label=N_("Confirm")`` in a decorator is translated by
``tools.views.LocaleView`` when the view is built; everywhere else the text goes
through ``_()`` directly. This scan refuses the bare literals.
"""

import ast
import pathlib
import re

import discord
import pytest

from tools import i18n
from tools.i18n import N_
from tools.views import LocaleView

ROOT = pathlib.Path(__file__).resolve().parent.parent
COMPONENTS = {
    "button", "select", "Button", "Select", "ChannelSelect", "RoleSelect", "UserSelect",
    "MentionableSelect", "SelectOption", "TextInput", "Label", "Modal", "__init__",
}  # fmt: skip
TEXTS = {"label", "placeholder", "title", "description", "text"}

# The bot owner's own tools: never shown to a member.
OWNER_ONLY = {"cogs/system/admin.py"}

# Examples to imitate, the same in every language.
EXAMPLES = {
    "#5865F2, blurple, random...",
    "#FFFFFF",
    "#RRGGBB",
    "123456789012345678 or https://discord.com/channels/...",
    "Europe/Paris",
    "Rules | https://example.com/rules",
    "https://...",
    "primary / secondary / success / danger",
}


def _bare(node):
    """The plain texts ``node`` can give: a literal, or one inside ``x or "text"``,
    ``"a" if x else "b"`` or an f-string."""
    if isinstance(node, ast.BoolOp):
        return [text for value in node.values for text in _bare(value)]
    if isinstance(node, ast.IfExp):
        return _bare(node.body) + _bare(node.orelse)
    if isinstance(node, ast.JoinedStr):
        return [text for value in node.values for text in _bare(value)]
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.search(r"[^\W\d_]{3}", node.value)
        and node.value not in EXAMPLES
    ):
        return [node.value]
    return []


def _component_texts(source):
    """``(component, argument, value)`` of every text given to a component."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef):
            name = "Modal"
        elif isinstance(node, ast.Call):
            name = ast.unparse(node.func).rsplit(".", 1)[-1]
            if name not in COMPONENTS:
                continue
        else:
            continue
        for keyword in node.keywords:
            if keyword.arg in TEXTS:
                yield name, keyword.arg, keyword.value


def bare_texts(source):
    """``(line, text)`` of every component text written as a plain literal."""
    for _component, _argument, value in _component_texts(source):
        for text in _bare(value):
            yield value.lineno, text


def _limit(component, argument):
    """How many characters Discord takes there. It refuses the whole form beyond."""
    if argument == "title" or component in ("TextInput", "Label") and argument in (
        "label", "text",
    ):  # fmt: skip
        return 45
    if component.lower() == "button":
        return 80
    if argument == "placeholder" and component != "TextInput":
        return 150
    return 100


def _marked(node):
    """The texts of the ``_("...")`` and ``N_("...")`` calls in ``node``."""
    for call in ast.walk(node):
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id in ("_", "N_")
            and isinstance(call.args[0], ast.Constant)
        ):
            yield call.args[0].value


@pytest.mark.parametrize("code", ["fr", "es", "el", "ja", "zh_CN", "zh_TW"])
def test_no_translation_is_too_long_for_its_component(code):
    seen, found = 0, []
    with i18n.locale(code):
        for folder in ("cogs", "tools"):
            for path in sorted((ROOT / folder).rglob("*.py")):
                source = path.read_text(encoding="utf-8")
                for component, argument, value in _component_texts(source):
                    for text in _marked(value):
                        seen += 1
                        translated = i18n._(text)
                        # What replaces "{name}" is cut by the code itself.
                        if len(re.sub(r"{\w+}", "", translated)) > _limit(
                            component, argument
                        ):
                            found.append(f"{path.name}: {translated!r}")
    assert seen > 300
    assert not found


@pytest.mark.parametrize("code", ["fr", "es", "el", "ja", "zh_CN", "zh_TW"])
def test_no_translation_holds_html(code):
    catalog = ROOT / "locales" / code / "LC_MESSAGES" / "yasuho.po"
    assert not re.findall(r"&(?:lt|gt|amp|quot);", catalog.read_text(encoding="utf-8"))


def test_every_component_text_can_be_translated():
    found = [
        f"{path.relative_to(ROOT)}:{line} {text!r}"
        for folder in ("cogs", "tools")
        for path in sorted((ROOT / folder).rglob("*.py"))
        if str(path.relative_to(ROOT)) not in OWNER_ONLY
        for line, text in bare_texts(path.read_text(encoding="utf-8"))
    ]
    assert not found, "write N_() in a decorator, _() anywhere else:\n" + "\n".join(found)


@pytest.mark.parametrize(
    "source",
    [
        "@discord.ui.button(label='Confirm')\nasync def f(): ...",
        "class M(LocaleModal, title='Add a song'): ...",
        "discord.ui.TextInput(label='Song or URL')",
        "super().__init__(placeholder='Choose your language...')",
        "super().__init__(placeholder=hint or 'Pick your roles...')",
        "discord.ui.Button(label='Unlock' if locked else 'Lock')",
        "discord.SelectOption(label=f'Case {number}')",
    ],
)
def test_the_scan_sees_a_bare_text(source):
    assert list(bare_texts(source))


class _View(LocaleView):
    @discord.ui.button(label=N_("Cancel"))
    async def stop_it(self, interaction, button): ...

    @discord.ui.button(emoji="\N{BLACK RIGHT-POINTING TRIANGLE}")
    async def bare_emoji(self, interaction, button): ...


async def test_a_decorator_label_is_translated_when_the_view_is_built():
    with i18n.locale("fr"):
        view = _View()
    assert view.stop_it.label == "Annuler"
    assert not view.bare_emoji.label
    assert _View().stop_it.label == "Cancel"
