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
    "\"Nexto vs Necto 2v2\", solo queue \"A, B vs C, D\" or uneven \"Ripple vs Nexto 1v2\". "
    "Add mutators: \"... with cube, low gravity\" (!mutators). Plays next, unrated."
)

# Mutators viewers can add after "with": (MutatorSettings field, value, label,
# other names).  Left out: other match lengths (matches stay 5 minutes),
# anything that can stall a match or keep it from ending (series, overtime
# rules, goal values, reverse gravity, backwards driving), multiple balls
# (bots expect one), game speed (the overlay's countdown runs in real time),
# rumble (bots never press the item button) and event modes.
MUTATORS: list[tuple[str, str, str, tuple[str, ...]]] = [
    ("max_score", "OneGoal", "First to 1", ("ft1", "max score 1")),
    ("max_score", "ThreeGoals", "First to 3", ("ft3", "max score 3")),
    ("max_score", "FiveGoals", "First to 5", ("ft5", "max score 5")),
    ("max_score", "SevenGoals", "First to 7", ("ft7", "max score 7")),
    ("ball_type", "Cube", "Cube ball", ("cube",)),
    ("ball_type", "Puck", "Puck", ("hockey", "puck ball")),
    ("ball_type", "Basketball", "Basketball", ()),
    ("ball_type", "Beachball", "Beach ball", ()),
    ("ball_size", "Small", "Small ball", ("tiny ball",)),
    ("ball_size", "Medium", "Medium ball", ()),
    ("ball_size", "Large", "Large ball", ("big ball",)),
    ("ball_size", "Gigantic", "Gigantic ball", ("giant ball", "huge ball")),
    ("ball_weight", "SuperLight", "Super light ball", ()),
    ("ball_weight", "Light", "Light ball", ()),
    ("ball_weight", "Heavy", "Heavy ball", ()),
    ("ball_weight", "CurveBall", "Curve ball", ()),
    ("ball_weight", "BeachBallCurve", "Beach ball curve", ()),
    ("ball_weight", "Balloon", "Balloon ball", ("balloon",)),
    ("ball_weight", "MagnusFutBall", "Magnus futball", ("magnus", "futball")),
    ("ball_max_speed", "Slow", "Slow ball", ()),
    ("ball_max_speed", "Fast", "Fast ball", ()),
    ("ball_max_speed", "SuperFast", "Super fast ball", ()),
    ("ball_bounciness", "Low", "Low bounce", ()),
    ("ball_bounciness", "High", "High bounce", ("bouncy ball",)),
    ("ball_bounciness", "SuperHigh", "Super high bounce", ("super bouncy ball",)),
    ("ball_gravity", "Low", "Low ball gravity", ()),
    ("ball_gravity", "High", "High ball gravity", ()),
    ("ball_gravity", "SuperHigh", "Super high ball gravity", ()),
    ("boost_amount", "NoBoost", "No boost", ()),
    ("boost_amount", "UnlimitedBoost", "Unlimited boost", ("infinite boost",)),
    ("boost_amount", "SlowRecharge", "Slow recharge", ("slow boost recharge",)),
    ("boost_amount", "RapidRecharge", "Rapid recharge", ("fast recharge", "rapid boost recharge")),
    ("boost_strength", "OneAndAHalf", "1.5x boost", ("1.5x boost strength",)),
    ("boost_strength", "Two", "2x boost", ("2x boost strength",)),
    ("boost_strength", "Five", "5x boost", ("5x boost strength",)),
    ("boost_strength", "Ten", "10x boost", ("10x boost strength",)),
    ("boost_restriction", "AerialOnly", "Aerial-only boost", ("aerial boost only", "air boost only")),
    ("gravity", "Low", "Low gravity", ("moon gravity",)),
    ("gravity", "High", "High gravity", ()),
    ("gravity", "SuperHigh", "Super high gravity", ()),
    ("jump", "NoJumps", "No jumps", ("no jump",)),
    ("jump", "Two", "2 jumps", ("double jump", "two jumps")),
    ("jump", "Three", "3 jumps", ("triple jump", "three jumps")),
    ("jump", "Four", "4 jumps", ("four jumps",)),
    ("jump", "Unlimited", "Unlimited jumps", ("infinite jumps",)),
    ("dodge_timer", "TwoSeconds", "2s flip timer", ("2s dodge timer",)),
    ("dodge_timer", "ThreeSeconds", "3s flip timer", ("3s dodge timer",)),
    ("dodge_timer", "Unlimited", "Unlimited flip timer", ("unlimited dodge timer", "unlimited flip")),
    ("demolish", "Disabled", "No demos", ("demos off", "no demo")),
    ("demolish", "FriendlyFire", "Friendly fire", ("friendly demos",)),
    ("demolish", "OnContact", "Demo on contact", ("demo on touch",)),
    ("respawn_time", "OneSecond", "1s respawn", ("1 second respawn",)),
    ("respawn_time", "TwoSeconds", "2s respawn", ("2 second respawn",)),
]
MAX_MUTATORS = 4
_MUTATOR_GROUP = {
    "max_score": "max score", "ball_type": "ball type",
    "ball_size": "ball size", "ball_weight": "ball weight", "ball_max_speed": "ball speed",
    "ball_bounciness": "bounce", "ball_gravity": "ball gravity",
    "boost_amount": "boost amount", "boost_strength": "boost strength",
    "boost_restriction": "boost restriction", "gravity": "gravity", "jump": "jumps",
    "dodge_timer": "flip timer", "demolish": "demos", "respawn_time": "respawn time",
}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9.]", "", name.lower())


_MUTATOR_BY_NAME = {
    _norm(n): (f, v, label) for f, v, label, others in MUTATORS for n in (label, *others)
}
_MUTATOR_LABEL = {(f, v): label for f, v, label, _ in MUTATORS}


def parse_mutators(text: str) -> dict[str, str] | str:
    """"cube, low gravity" → {"ball_type": "Cube", "gravity": "Low"}, or an
    error message for the viewer."""
    names = [n.strip() for n in re.split(r",|\+|&|\s+and\s+", text, flags=re.IGNORECASE)]
    names = [n for n in names if n]
    if not names:
        return 'Name mutators after "with", e.g. "with cube, low gravity".'
    if len(names) > MAX_MUTATORS:
        return f"Pick up to {MAX_MUTATORS} mutators."
    chosen: dict[str, str] = {}
    for name in names:
        found = _MUTATOR_BY_NAME.get(_norm(name))
        if found is None:
            return f'Unknown mutator "{name}". !mutators lists them.'
        f, v, label = found
        if chosen.get(f, v) != v:
            return f"{_MUTATOR_LABEL[(f, chosen[f])]} and {label} both set the {_MUTATOR_GROUP[f]}."
        chosen[f] = v
    return chosen


def valid_mutators(mutators: dict[str, str]) -> bool:
    return len(mutators) <= MAX_MUTATORS and all(
        (f, v) in _MUTATOR_LABEL for f, v in mutators.items())


def mutator_labels(mutators: dict[str, str]) -> list[str]:
    """Display names, in the order of MUTATORS."""
    return [label for f, v, label, _ in MUTATORS if mutators.get(f) == v]


# The !mutators reply (two chat messages: the full list is too long for one)
MUTATOR_HELP = (
    f"🧪 Up to {MAX_MUTATORS} mutators: \"Nexto vs Necto with cube, low gravity\". "
    "Ball: cube, puck, basketball, beach ball · small/medium/large/gigantic ball · "
    "light/super light/heavy/curve/balloon ball, beach ball curve, magnus futball · "
    "slow/fast/super fast ball · low/high/super high bounce · "
    "low/high/super high ball gravity",
    "Cars: no boost, unlimited boost, slow/rapid recharge · 1.5x/2x/5x/10x boost · "
    "aerial-only boost · low/high/super high gravity · no jumps, 2/3/4/unlimited jumps · "
    "2s/3s/unlimited flip timer · no demos, friendly fire, demo on contact · 1s/2s respawn. "
    "Match: first to 1/3/5/7",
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
    mutators: dict[str, str] = field(default_factory=dict)  # MutatorSettings field → value

    @classmethod
    def from_dict(cls, d: dict) -> MatchRequest:
        return cls(
            redemption_id=str(d["redemption_id"]),
            reward_id=str(d.get("reward_id", "")),
            user=str(d.get("user", "")),
            mode=str(d["mode"]),
            blue_ids=[int(i) for i in d["blue_ids"]],
            orange_ids=[int(i) for i in d["orange_ids"]],
            mutators={str(k): str(v) for k, v in (d.get("mutators") or {}).items()},
        )

    def to_dict(self) -> dict:
        return asdict(self)


def parse_match_request(
    text: str,
    find_bot: Callable[[str], tuple[Bot | None, str | None]],
    modes: list[str],
    resolve_mode: Callable[[str], str | None],
) -> tuple[str, list[Bot], list[Bot], dict[str, str]] | str:
    """Parse "A vs B [mode]", "A, B vs C, D [mode]" or "A vs B 1v2", each
    optionally followed by "with <mutator>, <mutator>".

    Returns (mode, blue team, orange team, mutators) with every slot
    filled, or an error message for the viewer.  *find_bot* returns (bot,
    error) for a name; *modes* are the modes the stream plays (uneven
    matches only need bots that support the bigger team's size).
    """
    usage = 'Use "Bot vs Bot [mode]", e.g. "Nexto vs Necto 2v2" or "Ripple vs Nexto 1v2".'
    text = text.strip()
    mutators: dict[str, str] = {}
    parts = re.split(r"\s+with(?:\s+|$)", text, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) == 2:
        parsed = parse_mutators(parts[1])
        if isinstance(parsed, str):
            return parsed
        text, mutators = parts[0].strip(), parsed
    words = text.rsplit(None, 1)
    mode = None
    if len(words) == 2:
        mode = resolve_mode(words[1]) or (words[1].lower() if is_uneven(words[1].lower()) else None)
        if mode is None and re.fullmatch(r"\d+v\d+", words[1], flags=re.IGNORECASE):
            return "Teams can have 1 to 3 bots."
    rest = words[0] if mode else text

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
    blue, orange = (team * size if len(team) == 1 else team for team, size in zip(resolved, sizes))
    return mode, blue, orange, mutators


def describe(mode: str, blue_names: list[str], orange_names: list[str],
             mutators: dict[str, str] | None = None) -> str:
    """"A vs B (1v1)", plus " with Cube ball, Low gravity" — outside solo
    queue, a bot filling a team is shown once."""
    if not mode.startswith("solo_"):
        blue_names, orange_names = list(dict.fromkeys(blue_names)), list(dict.fromkeys(orange_names))
    text = f"{', '.join(blue_names)} vs {', '.join(orange_names)} ({MODE_DISPLAY.get(mode, mode)})"
    labels = mutator_labels(mutators or {})
    return f"{text} with {', '.join(labels)}" if labels else text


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
