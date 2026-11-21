"""Tests for small parsing/naming helpers."""

from __future__ import annotations

import pytest

from datetime import datetime, timezone

from rlgymstream.chat.chatbot import split_vs, team_label, time_ago
from rlgymstream.config import MatchMode
from rlgymstream.db.models import Bot
from rlgymstream.main import _stats_api_name_to_bot_id, _stats_api_player_names
from rlgymstream.matchmaking.matchmaker import MatchSetup
from rlgymstream.stats_api.client import StatsApiClient


@pytest.mark.parametrize("text, expected", [
    ("Nexto vs Necto", ("Nexto", "Necto")),
    ("Nexto VS Necto", ("Nexto", "Necto")),
    ("Nexto Vs Necto", ("Nexto", "Necto")),
    ("A, B vs. C, D", ("A, B", "C, D")),
    ("Versus vs Bot", ("Versus", "Bot")),
    ("Nexto", None),
    ("Nexto vsNecto", None),
])
def test_split_vs(text, expected):
    assert split_vs(text) == expected


@pytest.mark.parametrize("names, mode, expected", [
    (["A", "A", "A"], "3v3", "A"),
    (["A", "B", "B"], "solo_3v3", "A, B, B"),
    (["A", "A"], "solo_2v2", "A, A"),
])
def test_team_label(names, mode, expected):
    assert team_label(names, mode) == expected


@pytest.mark.parametrize("timestamp, expected", [
    ("2026-11-21T11:59:30+00:00", "just now"),
    ("2026-11-21T11:47:00+00:00", "13m ago"),
    ("2026-11-21T07:00:00+00:00", "5h ago"),
    ("2026-11-19T13:00:00+00:00", "47h ago"),
    ("2026-11-18T12:00:00+00:00", "3d ago"),
    ("2026-11-21T11:47:00", "13m ago"),       # naive timestamps are UTC
    ("garbage", "?"),
])
def test_time_ago(timestamp, expected):
    assert time_ago(timestamp, now=datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)) == expected


def test_stats_api_names_number_duplicates_across_teams():
    a = Bot(id=1, name="A")
    b = Bot(id=2, name="B")
    setup = MatchSetup(mode=MatchMode.SOLO_THREES,
                       team_blue=[a, a, b], team_orange=[a, b, b])
    assert _stats_api_name_to_bot_id(setup) == {
        "0:A": 1, "0:A (2)": 1, "0:B": 2,
        "1:A (3)": 1, "1:B (2)": 2, "1:B (3)": 2,
    }
    assert _stats_api_player_names(setup) == set(_stats_api_name_to_bot_id(setup))


@pytest.mark.parametrize("buf, expected", [
    (b'{"a": 1}{"b": 2}', 8),
    (b'{"a": {"b": "}"}} trailing', 17),
    (b'{"a": "\\"}"}', 12),
    (b'{"a": {', -1),
])
def test_find_json_end(buf, expected):
    assert StatsApiClient._find_json_end(buf) == expected


def test_stored_tokens_treats_an_empty_file_as_unauthorized(tmp_path):
    from rlgymstream.chat.chatbot import stored_tokens
    path = tmp_path / ".tio.tokens.json"
    assert stored_tokens(str(path)) == {}             # missing
    path.write_text("{}")                             # what twitchio leaves behind
    assert stored_tokens(str(path)) == {}
    path.write_text("not json")
    assert stored_tokens(str(path)) == {}
    path.write_text('{"123": {"token": "t", "refresh": "r"}}')
    assert list(stored_tokens(str(path))) == ["123"]
