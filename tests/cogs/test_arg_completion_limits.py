"""Every completion form the bot can build stays inside Discord's modal limits.

The form is only ever checked by Discord when a member opens it: a label, a
description or a placeholder one character too long makes Discord reject the
whole modal. So build every page of the form for every visible command with a
required argument, in every shipped locale, with and without a flagged error,
and check the payload against the documented limits.
"""

import datetime
import importlib
import inspect
import pkgutil
import types

import pytest
from discord.ext import commands

import cogs
from cogs.system import arg_completion as ac
from tools import i18n

LOCALES = ("en", "fr", "es", "el", "ja")
TITLE_MAX = 45
LABEL_MAX = 45
DESCRIPTION_MAX = 100
PLACEHOLDER_MAX = 100
COMPONENTS_MAX = 5
OPTIONS_MAX = 25
OPTION_TEXT_MAX = 100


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
    return [
        c for c in found.values()
        if not c.hidden and any(p.required for p in c.clean_params.values())
    ]


COMMANDS = _commands()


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
