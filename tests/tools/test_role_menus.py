"""Unit tests for tools.role_menus (pure selection + config helpers)."""

import json

from tools import role_menus as rm


def test_add_and_remove_within_menu_only():
    # menu manages 1,2,3; user holds 2 and an outside role 9; picks 1 and 3.
    to_add, to_remove = rm.resolve_selection(
        selected_ids=[1, 3], held_ids=[2, 9], menu_ids=[1, 2, 3], exclusive=False
    )
    assert to_add == {1, 3}
    assert to_remove == {2}  # 9 is outside the menu, never touched


def test_deselecting_removes():
    to_add, to_remove = rm.resolve_selection(
        selected_ids=[], held_ids=[1, 2], menu_ids=[1, 2, 3], exclusive=False
    )
    assert to_add == set()
    assert to_remove == {1, 2}


def test_exclusive_keeps_one():
    # exclusive menu, user somehow selected two -> keep the lowest, drop the rest
    to_add, to_remove = rm.resolve_selection(
        selected_ids=[3, 1], held_ids=[], menu_ids=[1, 2, 3], exclusive=True
    )
    assert to_add == {1}
    assert to_remove == set()


def test_exclusive_swap():
    to_add, to_remove = rm.resolve_selection(
        selected_ids=[2], held_ids=[1], menu_ids=[1, 2, 3], exclusive=True
    )
    assert to_add == {2}
    assert to_remove == {1}


def test_selection_ignores_ids_outside_menu():
    to_add, to_remove = rm.resolve_selection(
        selected_ids=[99], held_ids=[], menu_ids=[1, 2], exclusive=False
    )
    assert to_add == set() and to_remove == set()


def test_normalize_options_cleans_and_caps():
    raw = [
        {"role_id": 1, "label": "Red"},
        {"role_id": 1, "label": "dup"},          # duplicate -> dropped
        {"role_id": "x"},                          # bad id -> dropped
        {"role_id": True},                         # bool -> dropped
        {"role_id": 2, "label": "", "emoji": "🔵", "description": "d" * 200},
        "junk",                                    # not a dict -> dropped
    ]
    out = rm.normalize_options(raw)
    assert [o["role_id"] for o in out] == [1, 2]
    assert out[0]["label"] == "Red"
    assert out[1]["label"] == "2"                  # empty label falls back to id
    assert out[1]["emoji"] == "🔵"
    assert len(out[1]["description"]) == rm.MAX_DESCRIPTION


def test_normalize_options_non_list():
    assert rm.normalize_options(None) == []
    assert rm.normalize_options({"role_id": 1}) == []


def test_parse_duration():
    assert rm.parse_duration("90s") == 90
    assert rm.parse_duration("30m") == 1800
    assert rm.parse_duration("2h") == 7200
    assert rm.parse_duration("1d") == 86400
    assert rm.parse_duration("120") == 120  # bare number = seconds
    assert rm.parse_duration("") == 0
    assert rm.parse_duration("soon") == 0
    assert rm.parse_duration("999d") == rm.MAX_TEMP_SECONDS  # clamped


def test_normalize_options_carries_temp_seconds():
    out = rm.normalize_options([
        {"role_id": 1, "label": "Event", "temp_seconds": 3600},
        {"role_id": 2, "label": "Perm"},                      # no temp -> 0
        {"role_id": 3, "label": "Bad", "temp_seconds": True},  # bool -> 0
        {"role_id": 4, "label": "Huge", "temp_seconds": 10**9},  # clamped
    ])
    assert out[0]["temp_seconds"] == 3600
    assert out[1]["temp_seconds"] == 0
    assert out[2]["temp_seconds"] == 0
    assert out[3]["temp_seconds"] == rm.MAX_TEMP_SECONDS


def test_load_config_reads_a_row_written_by_either_side():
    stored = {"title": "T", "options": [{"role_id": "5", "label": "x"}, {"role_id": "?"}]}
    for raw in (dict(stored), json.dumps(stored)):
        config = rm.load_config(raw)
        assert config["title"] == "T"
        assert [option["role_id"] for option in config["options"]] == [5]
        assert rm.load_config(json.dumps(config)) == config
    assert rm.load_config("null") is None
