"""Chat command behaviour, driven without a Twitch connection."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from rlgymstream.chat.chatbot import ChatCommands
from rlgymstream.config import AnchoredRating, AppConfig
from rlgymstream.overlay.state import OverlayLeaderboardEntry, OverlayState


class _Ctx:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, msg: str) -> None:
        self.sent.append(msg)


@pytest.fixture
def chat(db):
    overlay = OverlayState()
    overlay.update_leaderboards({
        "1v1": [OverlayLeaderboardEntry(rank=1, bot_name="A", mmr=700)],
    })
    bot = SimpleNamespace(_db=db, _overlay=overlay, _config=AppConfig())
    commands = ChatCommands(bot)

    def run(name: str, *args, **kwargs) -> str:
        ctx = _Ctx()
        callback = getattr(ChatCommands, name).callback
        asyncio.run(callback(commands, ctx, *args, **kwargs))
        assert len(ctx.sent) == 1
        return ctx.sent[0]

    return run


def _mmr_reply(db, name: str, config: AppConfig | None = None) -> str:
    commands = ChatCommands(SimpleNamespace(_db=db, _overlay=OverlayState(), _config=config or AppConfig()))
    ctx = _Ctx()
    asyncio.run(ChatCommands.cmd_mmr.callback(commands, ctx, name=name))
    return ctx.sent[0]


def _set_1v1(db, bot, sigma: float) -> None:
    r = db.get_rating(bot.id, "1v1")
    r.sigma, r.matches_played = sigma, 10
    db.save_rating(r)


def test_mmr_marks_settling_ratings(db, make_bots):
    a, b = make_bots("A", "B")
    _set_1v1(db, a, 2.5)
    _set_1v1(db, b, 4.0)
    assert "(settling)" not in _mmr_reply(db, "A")
    assert "1v1: 600 (settling)" in _mmr_reply(db, "B")


def test_mmr_never_marks_anchored_ratings(db, make_bots):
    (c,) = make_bots("C")
    _set_1v1(db, c, 4.0)
    config = AppConfig(anchored_ratings=[AnchoredRating(bot_name="C", sigma=4.0, modes=["1v1"])])
    assert "(settling)" not in _mmr_reply(db, "C", config)


def _last_reply(db, args: str) -> str:
    commands = ChatCommands(SimpleNamespace(_db=db, _overlay=OverlayState(), _config=AppConfig()))
    ctx = _Ctx()
    asyncio.run(ChatCommands.cmd_last.callback(commands, ctx, args=args))
    return ctx.sent[0]


def test_last_shows_mode_and_age_not_map(db, make_bots, add_match):
    a, b, c = make_bots("A", "B", "C")
    add_match("1v1", [a], [b], "blue", score=(3, 1))
    add_match("solo_3v3", [a, b, b], [c, c, a], "orange", score=(0, 2))
    msg = _last_reply(db, "2")
    assert msg == "A, B, B 0-2 C, C, A (Solo 3v3, just now) | A 3-1 B (1v1, just now)"
    # With a mode filter the mode is given once, up front.
    assert _last_reply(db, "5 1v1") == "1v1: A 3-1 B (just now)"


def test_last_caps_at_five_and_fits_a_chat_message(db, make_bots, add_match):
    a, b = make_bots("A" * 60, "B" * 60)
    for _ in range(8):
        add_match("3v3", [a, a, a], [b, b, b], "blue")
    msg = _last_reply(db, "9")
    assert len(msg) <= 500
    assert msg.count(" 1-0 ") == 3   # 4 entries would overflow; never more than 5
    (short_a, short_b) = make_bots("X", "Y")
    for _ in range(8):
        add_match("2v2", [short_a, short_a], [short_b, short_b], "blue")
    assert _last_reply(db, "9 2v2").count(" 1-0 ") == 5


def test_streak_ignores_matches_on_both_teams(db, make_bots, add_match):
    a, b, c = make_bots("A", "B", "C")
    add_match("solo_2v2", [a, b], [c, c], "blue")    # A wins
    add_match("solo_2v2", [a, b], [c, c], "blue")    # A wins
    add_match("solo_2v2", [a, b], [a, c], "orange")  # A on both teams: skipped
    commands = ChatCommands(SimpleNamespace(_db=db, _overlay=OverlayState(), _config=AppConfig()))
    ctx = _Ctx()
    asyncio.run(ChatCommands.cmd_streak.callback(commands, ctx, args="A"))
    assert ctx.sent == ["🔥 A: 2 game win streak"]


def _reply(db, command: str, **kwargs) -> str:
    commands = ChatCommands(SimpleNamespace(_db=db, _overlay=OverlayState(), _config=AppConfig()))
    ctx = _Ctx()
    asyncio.run(getattr(ChatCommands, command).callback(commands, ctx, **kwargs))
    return ctx.sent[0]


def test_h2h_names_both_bots_for_one_mode(db, make_bots, add_match):
    a, b = make_bots("A", "B")
    add_match("1v1", [a], [b], "blue")
    add_match("1v1", [b], [a], "blue")
    add_match("1v1", [a], [b], "blue")
    add_match("2v2", [a, a], [b, b], "orange", score=(0, 1))
    assert _reply(db, "cmd_h2h", args="A vs B 1v1") == "⚔️ 1v1: A 2-1 B (⚽2-1)"
    assert _reply(db, "cmd_h2h", args="A vs B overall") == "⚔️ Overall: A 2-2 B (⚽2-2)"
    assert _reply(db, "cmd_h2h", args="A vs B") == "⚔️ A vs B — 1v1: 2W-1L (⚽2-1) | 2v2: 0W-1L (⚽0-1)"


def test_lb_without_mode_shows_number_one_per_mode(chat):
    assert chat("cmd_lb") == "👑 #1 — 1v1: A (700)"
    assert chat("cmd_lb", "help").startswith("Usage: !lb [mode]")
    assert "Unknown mode" in chat("cmd_lb", "4v4")
    assert "#1 A (700)" in chat("cmd_lb", "1s")


def test_mmr_shows_leaderboard_rank(db, make_bots):
    (a,) = make_bots("A")
    r = db.get_rating(a.id, "1v1")
    r.sigma, r.matches_played = 4.0, 10
    db.save_rating(r)
    overlay = OverlayState()
    overlay.update_leaderboards({"1v1": [OverlayLeaderboardEntry(rank=1, bot_name="X", mmr=900),
                                         OverlayLeaderboardEntry(rank=2, bot_name="A", mmr=600)]})
    commands = ChatCommands(SimpleNamespace(_db=db, _overlay=overlay, _config=AppConfig()))
    ctx = _Ctx()
    asyncio.run(ChatCommands.cmd_mmr.callback(commands, ctx, name="A"))
    assert ctx.sent == ["📊 A — 1v1: 600 (#2, settling)"]


def test_bot_description_uses_the_room_left(db, make_bots):
    (a,) = make_bots("A")
    a.description = "word " * 200
    db.upsert_bot(a)
    msg = _reply(db, "cmd_bot", args="A")
    assert len(msg) <= 500 and msg.endswith("Record: 0W-0L") and "…" in msg


def test_info_includes_modes_and_uptime(db, make_bots):
    import time as _time
    make_bots("A", "B")
    commands = ChatCommands(SimpleNamespace(_db=db, _overlay=OverlayState(), _config=AppConfig(),
                                            _start_time=_time.monotonic() - 3720))
    ctx = _Ctx()
    asyncio.run(ChatCommands.cmd_info.callback(commands, ctx))
    assert ctx.sent[0].startswith("📈 0 matches · 2 bots · modes: ")
    assert ctx.sent[0].endswith("· up 1h 2m (0 this session)")


def test_stats_top_requires_mode(chat, make_bots):
    assert "Please add a mode" in chat("cmd_stats", args="top goals")
    assert "Please add a mode" in chat("cmd_stats", args="demos")
    assert "Unknown stat" in chat("cmd_stats", args="top nonsense 1v1")
    assert "No data yet" in chat("cmd_stats", args="top goals 1v1")


def test_stats_top_reports_mode(chat, make_bots, add_match, add_player_stats):
    a, b = make_bots("A", "B")
    for _ in range(5):
        m = add_match("2v2", [a, a], [b, b], "blue")
        add_player_stats(m, a, slots=2, goals=1)
    msg = chat("cmd_stats", args="top goals 2s")
    assert msg == "🏆 Top Goals (2v2): 1. A (1.0)"


def test_stats_bot_requires_mode(chat, make_bots, add_match, add_player_stats):
    a, b = make_bots("A", "B")
    m = add_match("3v3", [a, a, a], [b, b, b], "blue")
    add_player_stats(m, a, slots=3, goals=1)
    assert "Please add a mode" in chat("cmd_stats", args="bot A")
    assert "No stats recorded for A in 1v1" in chat("cmd_stats", args="bot A 1v1")
    assert "A (3v3) avg over 1 matches" in chat("cmd_stats", args="bot A 3v3")


def test_predict_requires_mode_for_bot_names(chat, make_bots):
    make_bots("A", "B")
    assert "Please add a mode" in chat("cmd_predict", args="A vs B")
    assert chat("cmd_predict", args="A vs B 1v1") == "🔮 [1v1] A 50% — 50% B"
    # Raw MMR is mode-independent, so no mode needed.
    assert chat("cmd_predict", args="1000 vs 1000").startswith("🔮 MMR 1000 50%")


def test_h2h_accepts_any_vs_capitalisation(chat, make_bots, add_match):
    a, b = make_bots("A", "B")
    add_match("1v1", [a], [b], "blue")
    assert chat("cmd_h2h", args="A Vs B 1v1") == "⚔️ 1v1: A 1-0 B (⚽1-0)"
