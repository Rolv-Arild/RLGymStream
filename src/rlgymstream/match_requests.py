"""Viewer match requests (redeemed with channel points).

The chatbot parses and checks a redemption, then hands it to the main
process (POST /api/match_request), which plays it after the current match.
Requested matches are exhibition matches: nothing about them is recorded.

There is never more than one request waiting, and a requested match is
never followed by another, so the slot only opens again once a normal
match has been picked.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Callable

from rlgymstream.db.models import Bot

MODE_TEAM_SIZE = {"1v1": 1, "2v2": 2, "3v3": 3, "solo_2v2": 2, "solo_3v3": 3}
MODE_DISPLAY = {"1v1": "1v1", "2v2": "2v2", "3v3": "3v3", "solo_2v2": "Solo 2v2", "solo_3v3": "Solo 3v3"}
# Without a mode, the number of names per team decides it
_MODE_BY_NAMES = {1: "1v1", 2: "solo_2v2", 3: "solo_3v3"}
# Uneven teams ("1v2"), up to three bots a side.  Only for requests.
_UNEVEN_RE = re.compile(r"^([1-3])v([1-3])$")

REWARD_TITLE = "Request a match"
REWARD_PROMPT = (
    "Bot vs bot, optionally with a mode: \"Nexto vs Necto 2v2\". Solo queue: \"A, B vs C, D\". "
    "Uneven: \"Ripple vs Nexto 1v2\". Plays after the current match, unrated."
)


def team_sizes(mode: str) -> tuple[int, int] | None:
    """(blue, orange) team sizes of a mode or an uneven "1v2"; None if unknown."""
    if mode in MODE_TEAM_SIZE:
        return MODE_TEAM_SIZE[mode], MODE_TEAM_SIZE[mode]
    m = _UNEVEN_RE.match(mode)
    return (int(m[1]), int(m[2])) if m and m[1] != m[2] else None


def is_uneven(mode: str) -> bool:
    return mode not in MODE_TEAM_SIZE and team_sizes(mode) is not None


def support_tag(mode: str) -> str:
    """The mode tag every bot in the match must have.  In an uneven match
    that is the bigger team's size: the smaller side faces that many cars."""
    if not is_uneven(mode):
        return mode
    k = max(team_sizes(mode))
    return f"{k}v{k}"


def rating_mode(mode: str, blue_ids: list[int], orange_ids: list[int]) -> str:
    """The rotation mode whose ratings the overlay shows for this match."""
    if not is_uneven(mode):
        return mode
    k = max(team_sizes(mode))
    uniform = all(len(set(ids)) == 1 for ids in (blue_ids, orange_ids))
    return f"{k}v{k}" if uniform else f"solo_{k}v{k}"


@dataclass
class MatchRequest:
    redemption_id: str
    reward_id: str
    user: str
    mode: str
    blue_ids: list[int] = field(default_factory=list)
    orange_ids: list[int] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> MatchRequest:
        return cls(
            redemption_id=str(d["redemption_id"]),
            reward_id=str(d.get("reward_id", "")),
            user=str(d.get("user", "")),
            mode=str(d["mode"]),
            blue_ids=[int(i) for i in d["blue_ids"]],
            orange_ids=[int(i) for i in d["orange_ids"]],
        )

    def to_dict(self) -> dict:
        return asdict(self)


def parse_match_request(
    text: str,
    find_bot: Callable[[str], tuple[Bot | None, str | None]],
    modes: list[str],
    resolve_mode: Callable[[str], str | None],
) -> tuple[str, list[Bot], list[Bot]] | str:
    """Parse "A vs B [mode]", "A, B vs C, D [mode]" or "A vs B 1v2".

    Returns (mode, blue team, orange team) with every slot filled, or an
    error message for the viewer.  *find_bot* returns (bot, error) for a
    name; *modes* are the modes the stream plays (uneven matches only need
    bots that support the bigger team's size).
    """
    usage = 'Use "Bot vs Bot [mode]", e.g. "Nexto vs Necto 2v2" or "Ripple vs Nexto 1v2".'
    words = text.strip().rsplit(None, 1)
    mode = None
    if len(words) == 2:
        mode = resolve_mode(words[1]) or (words[1].lower() if is_uneven(words[1].lower()) else None)
        if mode is None and re.fullmatch(r"\d+v\d+", words[1], flags=re.IGNORECASE):
            return "Teams can have 1 to 3 bots."
    rest = words[0] if mode else text.strip()

    sides = re.split(r"\s+vs\.?\s+", rest, maxsplit=1, flags=re.IGNORECASE)
    if len(sides) != 2:
        return usage
    teams = [[n.strip() for n in side.split(",") if n.strip()] for side in sides]
    if not teams[0] or not teams[1]:
        return usage

    if mode is None:
        n_blue, n_orange = len(teams[0]), len(teams[1])
        if n_blue == n_orange and n_blue in _MODE_BY_NAMES:
            mode = _MODE_BY_NAMES[n_blue]
        elif is_uneven(f"{n_blue}v{n_orange}"):
            mode = f"{n_blue}v{n_orange}"
        else:
            return usage
    if not is_uneven(mode) and mode not in modes:
        return f"{MODE_DISPLAY.get(mode, mode)} isn't played on stream."

    sizes = team_sizes(mode)
    if mode.startswith("solo_"):
        if len(teams[0]) != sizes[0] or len(teams[1]) != sizes[1]:
            return f"{MODE_DISPLAY[mode]} needs {sizes[0]} bots per team, separated by commas."
    elif not is_uneven(mode):
        if len(teams[0]) != 1 or len(teams[1]) != 1:
            return f"Name one bot per team for {MODE_DISPLAY[mode]} (it fills every slot)."
    elif any(len(names) not in (1, size) for names, size in zip(teams, sizes)):
        return f"For {mode}, name one bot per team (it fills every slot) or every bot, separated by commas."

    tag = support_tag(mode)

    resolved: list[list[Bot]] = []
    for names in teams:
        team = []
        for name in names:
            bot, err = find_bot(name)
            if bot is None:
                return err or f'Bot "{name}" not found.'
            if not bot.enabled:
                return f"{bot.name} is not playing right now."
            if not bot.supports_mode(tag):
                if tag == mode:
                    return f"{bot.name} doesn't play {MODE_DISPLAY[mode]}."
                return f"{bot.name} doesn't play {tag}, so it can't play {mode}."
            team.append(bot)
        resolved.append(team)
    return mode, *(team * size if len(team) == 1 else team for team, size in zip(resolved, sizes))


def describe(mode: str, blue_names: list[str], orange_names: list[str]) -> str:
    """"A vs B (1v1)" — outside solo queue, a bot filling a team is shown once."""
    if not mode.startswith("solo_"):
        blue_names, orange_names = list(dict.fromkeys(blue_names)), list(dict.fromkeys(orange_names))
    return f"{', '.join(blue_names)} vs {', '.join(orange_names)} ({MODE_DISPLAY.get(mode, mode)})"


@dataclass
class MatchRequestSlot:
    """Holds the one waiting request (main process only)."""

    pending: MatchRequest | None = None
    last_was_requested: bool = False

    @property
    def is_open(self) -> bool:
        return self.pending is None and not self.last_was_requested

    def submit(self, request: MatchRequest) -> bool:
        if not self.is_open:
            return False
        self.pending = request
        return True

    def take(self) -> MatchRequest | None:
        """Called when the next match is picked: the request, if any, plays."""
        request, self.pending = self.pending, None
        self.last_was_requested = request is not None
        return request

    def to_dict(self) -> dict:
        return {
            "open": self.is_open,
            "pending_id": self.pending.redemption_id if self.pending else "",
        }
