"""User-facing texts only name slash commands a member can run.

A slash GROUP cannot be run by itself: ``/config`` does nothing, ``/config
panel`` does. The bot told members to use such a bare group (``/automod``,
``/modlog``, ``/anilistfeed``). Every backticked ``/command`` in a translatable
string is checked here against the real tree, built by the child process of
tests/test_command_tree_capacity.py.
"""

import ast
import pathlib
import re

from tests.test_command_tree_capacity import _tree

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_MARKERS = {"_", "N_", "ngettext"}
# The name must end at a space or the closing backtick: `/c/name` is a URL path.
_MENTION = re.compile(r"`/([a-z0-9_-]+(?: [^`]*)?)`")
# Discord nests at most group > subgroup > command.
_MAX_DEPTH = 3


def mentions(source):
    """Yield ``(line, command text)`` for each `/command` in a marked string."""
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call):
            continue
        name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
        if name not in _MARKERS:
            continue
        for argument in call.args:
            for node in ast.walk(argument):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    for text in _MENTION.findall(node.value):
                        yield node.lineno, text


def is_runnable(text, runnable):
    """Whether ``text`` starts with a runnable command; the rest is arguments."""
    words = text.split()
    return any(
        " ".join(words[:depth]) in runnable for depth in range(1, _MAX_DEPTH + 1)
    )


def test_detector_reads_marked_strings_and_refuses_a_bare_group():
    source = (
        "_('Use `/config` or ' '`/config panel`.')\n"
        "ngettext('`/play <query>`', 'see `/c/name`', n)\n"
        "log.info('`/nothing`')\n"
    )
    found = [text for _line, text in mentions(source)]
    assert found == ["config", "config panel", "play <query>"]
    runnable = {"config panel", "play"}
    assert [is_runnable(text, runnable) for text in found] == [False, True, True]


def test_every_slash_command_in_the_readme_can_be_run():
    runnable = set(_tree()["runnable"])
    found = _MENTION.findall((_REPO_ROOT / "README.md").read_text(encoding="utf-8"))
    assert "config panel" in found, "the scan missed a known command"
    assert [text for text in found if not is_runnable(text, runnable)] == []


def test_every_named_slash_command_can_be_run():
    runnable = set(_tree()["runnable"])
    paths = [*(_REPO_ROOT / "cogs").rglob("*.py"), *(_REPO_ROOT / "tools").rglob("*.py")]
    found = [
        (f"{path.relative_to(_REPO_ROOT)}:{line}", text)
        for path in sorted(paths)
        for line, text in mentions(path.read_text(encoding="utf-8"))
    ]
    assert len(found) > 50, "the scan found almost nothing"
    wrong = [f"{where}: /{text}" for where, text in found if not is_runnable(text, runnable)]
    assert not wrong, (
        "These texts name a slash command nobody can run (a bare group, a typo "
        "or a prefix-only command):\n  " + "\n  ".join(wrong)
    )
