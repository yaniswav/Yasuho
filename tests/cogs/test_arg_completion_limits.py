"""Every completion form the bot can build stays inside Discord's modal limits.

The form is only ever checked by Discord when a member opens it: a label, a
description or a placeholder one character too long makes Discord reject the
whole modal. So build every page of the form for every visible command with a
required argument, in every shipped locale, with and without a flagged error,
and check the payload against the documented limits. Then do the same for the
form an invalid argument opens, failing every parameter of every command in
turn, and check its prompt embed too.
"""

import datetime
import importlib
import inspect
import itertools
import pkgutil
import types

import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

import cogs
from cogs.system import arg_completion as ac
from tools import i18n

LOCALES = ("en", "fr", "es", "el", "ja", "zh_CN", "zh_TW")
TITLE_MAX = 45
LABEL_MAX = 45
DESCRIPTION_MAX = 100
PLACEHOLDER_MAX = 100
COMPONENTS_MAX = 5
OPTIONS_MAX = 25
OPTION_TEXT_MAX = 100
EMBED_FIELDS_MAX = 25
EMBED_VALUE_MAX = 1024
EMBED_TOTAL_MAX = 6000


def _commands():
    found = {}
    for info in pkgutil.walk_packages(cogs.__path__, "cogs."):
        try:
            module = importlib.import_module(info.name)
        except Exception:
            continue
        for _name, obj in inspect.getmembers(module, inspect.isclass):
            if not (issubclass(obj, commands.Cog) and obj.__module__ == module.__name__):
                continue
            stack = list(getattr(obj, "__cog_commands__", []))
            while stack:
                command = stack.pop()
                found[command.qualified_name] = command
                if isinstance(command, commands.Group):
                    stack.extend(command.commands)
    return [c for c in found.values() if not c.hidden and c.clean_params]


# Any argument can be invalid, only a required one can be missing.
WITH_ARGUMENTS = _commands()
COMMANDS = [
    c for c in WITH_ARGUMENTS if any(p.required for p in c.clean_params.values())
]
_MESSAGE_IDS = itertools.count(700_000)


def _ctx(command):
    return types.SimpleNamespace(
        command=command,
        prefix="?",
        author=types.SimpleNamespace(id=1),
        guild=object(),
        message=types.SimpleNamespace(
            id=1,
            content="?" + command.qualified_name,
            created_at=datetime.datetime.now(datetime.timezone.utc),
            mentions=[],
        ),
        bot=types.SimpleNamespace(),
        args=[],
        kwargs={},
    )


def _walk(component):
    yield component
    for key in ("components", "component"):
        child = component.get(key)
        if isinstance(child, dict):
            yield from _walk(child)
        elif isinstance(child, list):
            for item in child:
                yield from _walk(item)


def _problems(payload):
    out = []
    if len(payload.get("title", "")) > TITLE_MAX:
        out.append(f"title {payload['title']!r}")
    top = payload.get("components", [])
    if len(top) > COMPONENTS_MAX:
        out.append(f"{len(top)} components")
    for root in top:
        for c in _walk(root):
            if len(c.get("label") or "") > LABEL_MAX and c.get("type") == 18:
                out.append(f"label {c['label']!r}")
            if len(c.get("description") or "") > DESCRIPTION_MAX:
                out.append(f"description {c['description']!r}")
            if len(c.get("placeholder") or "") > PLACEHOLDER_MAX:
                out.append(f"placeholder {c['placeholder']!r}")
            options = c.get("options") or []
            if len(options) > OPTIONS_MAX:
                out.append(f"{len(options)} options")
            for option in options:
                for key in ("label", "value", "description"):
                    if len(option.get(key) or "") > OPTION_TEXT_MAX:
                        out.append(f"option {key} {option.get(key)!r}")
            max_length = c.get("max_length")
            if max_length is not None and len(c.get("value") or "") > max_length:
                out.append("default longer than max_length")
    return out


def test_the_census_found_commands():
    assert len(COMMANDS) > 50


@pytest.mark.parametrize("locale", LOCALES)
def test_every_form_page_fits_discord_limits(locale):
    token = i18n.current_locale.set(locale)
    failures = []
    try:
        for command in COMMANDS:
            try:
                fields = ac._build_fields(command)
            except Exception as exc:  # pragma: no cover - reported below
                failures.append(f"{command.qualified_name}: build failed {exc!r}")
                continue
            if not fields or len(fields) > ac._MAX_FIELDS:
                continue
            if any(f.kind == "attachment" for f in fields):
                continue
            view = ac._CompletionView(_ctx(command), fields)
            for flagged in (False, True):
                if flagged:
                    view.errors = {f.name: "x" * 300 for f in fields}
                for page in range(len(view.pages)):
                    payload = ac._CompletionModal(view, page).to_dict()
                    for problem in _problems(payload):
                        failures.append(
                            f"{command.qualified_name} p{page} flagged={flagged}: {problem}"
                        )
    finally:
        i18n.current_locale.reset(token)
    assert failures == []


def _parsed(field):
    """A long but valid value for an argument typed before the bad one."""
    if field.kind == "choice":
        return max((value for _label, value in field.choices), key=len)
    if field.kind == "bool":
        return True
    if field.kind in ac._GUILD_SELECT_KINDS:
        return types.SimpleNamespace(id=10**18, mention="<@1000000000000000000>")
    return "v" * 600


async def _fail_at(command, index, param):
    """Open the form for a line whose ``index``-th argument did not convert."""
    ctx = _ctx(command)
    ctx.message.id = next(_MESSAGE_IDS)
    ctx.interaction = None
    ctx.args = [ctx, *map(_parsed, ac._build_fields(command)[:index])]
    ctx.current_parameter = param
    ctx.current_argument = "w" * 600
    ctx.view = StringView("")
    sent = {}

    async def send(**kwargs):
        sent.update(kwargs)
        return object()

    ctx.send = send
    opened = await ac.start(ctx, commands.BadArgument("*_`" * 100))
    assert opened is bool(sent)
    return sent


def _embed_problems(embed):
    out = []
    if len(embed) > EMBED_TOTAL_MAX:
        out.append(f"embed of {len(embed)} characters")
    if len(embed.fields) > EMBED_FIELDS_MAX:
        out.append(f"{len(embed.fields)} embed fields")
    out += [f"embed field {f.name}" for f in embed.fields if len(f.value) > EMBED_VALUE_MAX]
    return out


@pytest.mark.parametrize("locale", LOCALES)
async def test_a_failure_on_any_argument_fits_discord_limits(locale):
    token = i18n.current_locale.set(locale)
    failures, declined, demanding, opened = [], set(), set(), set()
    try:
        for command in WITH_ARGUMENTS:
            fields = ac._build_fields(command)
            for index, (field, param) in enumerate(
                zip(fields, command.clean_params.values())
            ):
                if isinstance(param.converter, commands.Greedy):
                    continue  # never fails: it stops at the first bad value
                sent = await _fail_at(command, index, param)
                if not sent:
                    # An option left out after the bad argument that the form
                    # would have to demand is a reason of its own to decline.
                    if any(f.forced for f in fields[index + 1:]):
                        demanding.add(command.qualified_name)
                    else:
                        declined.add(command.qualified_name)
                    continue
                opened.add(command.qualified_name)
                view = sent["view"]
                problems = _embed_problems(sent["embed"])
                assert field.name in [f.name for f in view.pages[view.page]]
                for page in range(len(view.pages)):
                    problems += _problems(ac._CompletionModal(view, page).to_dict())
                failures += [
                    f"{command.qualified_name} {field.name}: {p}" for p in problems
                ]
    finally:
        i18n.current_locale.reset(token)
    assert failures == []
    # Only a command that takes a file is left to the embed.
    assert declined == {
        c.qualified_name
        for c in WITH_ARGUMENTS
        if any(f.kind == "attachment" for f in ac._build_fields(c))
    }
    # ("reactionrole add" only here: its leading texts never fail to convert.)
    assert demanding == {"reactionrole add", "verify setup", "youtube settings"}
    assert len(opened) > 150
