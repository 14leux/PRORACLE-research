"""Plain Telegram text for the research portfolio tickets.

Pure: no clock, no network, no storage. The wording is fixed by the message spec Mailu approved on 2026-12-21, and
tests/test_ticket_messages.py checks it character for character. Names are used the same way everywhere:
Original (the model's own picks, arm A), Market favourites (the plain favourite on each match, the base line),
Control, Best line, N-4 and matches.

Outcome strings use H, D, A for a settled match and ? for one still waiting for its result.
"""
from __future__ import annotations

from typing import Mapping, Optional

MISS_ALLOWANCE = 4  # N-4: at most four wrong still qualifies
EXPERIMENT_SIZE = 30
MARKET = "Market"
UNSETTLED = "?"
_OUTCOMES = frozenset("HDA")


def need(n: int) -> int:
    """Correct matches needed to reach N-4."""
    return n - MISS_ALLOWANCE


def tally(portfolio: Mapping, outcomes: str, original: Optional[str] = None) -> dict:
    """Count each line's hits on the settled matches. `outcomes` may contain ? for pending matches."""
    entries, control = portfolio.get("entries"), portfolio.get("control")
    if not isinstance(entries, Mapping) or not isinstance(control, Mapping) or MARKET not in entries:
        raise ValueError("portfolio needs entries and control with a Market line")
    if set(entries) != set(control):
        raise ValueError("entries and control must have matching names")
    if not isinstance(outcomes, str) or not outcomes or any(c not in _OUTCOMES | {UNSETTLED} for c in outcomes):
        raise ValueError("outcomes must be H, D, A or ? per match")
    n = len(outcomes)
    settled = sum(c != UNSETTLED for c in outcomes)

    def hits(line: str) -> int:
        if not isinstance(line, str) or len(line) != n or any(c not in _OUTCOMES for c in line):
            raise ValueError("invalid line")
        return sum(a == b for a, b in zip(line, outcomes) if b != UNSETTLED)

    result = {
        "n": n, "settled": settled, "pending": n - settled,
        "entries": {name: hits(line) for name, line in entries.items()},
        "control": {name: hits(line) for name, line in control.items()},
        "original": None,
    }
    if original is not None:
        result["original"] = hits(original)
    return result


def best_line(t: dict) -> str:
    """The line with the most hits. A tie goes to the earlier line in the stored order (Market comes first)."""
    top = max(t["entries"].values())
    return next(name for name, value in t["entries"].items() if value == top)


def wrong(t: dict, hits: int) -> int:
    return t["settled"] - hits


def lines_reached(t: dict) -> int:
    """Lines at N-4 or better. Only counted once every result is in; a line can still fall back until then."""
    if t["pending"]:
        return 0
    return sum(wrong(t, h) <= MISS_ALLOWANCE for h in t["entries"].values())


def reached(t: dict) -> bool:
    return t["pending"] == 0 and lines_reached(t) > 0


def missed(t: dict) -> bool:
    """True once no line can still reach N-4: every line already has more than four wrong."""
    return all(wrong(t, h) > MISS_ALLOWANCE for h in t["entries"].values())


def decided(t: dict) -> bool:
    return missed(t) or reached(t)


def _signed(value: int) -> str:
    return "0" if value == 0 else f"{value:+d}"


def review_message(t: dict, *, original_count: Optional[int] = None, experiment_settled: Optional[int] = None,
                   details: str = "/market details") -> str:
    """The ticket review. `original_count` marks a partial-card ticket (uploaded cards bigger than what was processed)."""
    if not decided(t):
        raise ValueError("a review is only sent once the result is certain")
    n, settled, pending = t["n"], t["settled"], t["pending"]
    best = best_line(t)
    market = t["entries"][MARKET]
    partial = original_count is not None
    head = (f"Ticket review · {original_count} uploaded, {n} processed ({settled} settled, {pending} pending)"
            if partial else f"Ticket review · {n} matches ({settled} settled, {pending} pending)")
    cutoff = (f"N-4 (on the {n} processed): need {need(n)}+ of {n} (max {MISS_ALLOWANCE} wrong)"
              if partial else f"N-4: need {need(n)}+ of {n} (max {MISS_ALLOWANCE} wrong)")
    result = "Result: Reached N-4" if reached(t) else "Result: Missed N-4 (no line can reach it)"
    lines = [head, cutoff, result,
             f"Best line: {best} {t['entries'][best]}/{settled}",
             f"Market favourites: {market}/{settled}"]
    if t["original"] is not None:
        lines.append(f"Original: {t['original']}/{settled}")
    lines.append(f"Control: {t['control'][best]}/{settled}")
    lines.append(f"Lines that reached N-4: {lines_reached(t)} of {len(t['entries'])}")
    lines.append(f"Best line vs Market favourites: {_signed(t['entries'][best] - market)}"
                 f" · vs Control: {_signed(t['entries'][best] - t['control'][best])}")
    if partial:
        lines.append(f"Subset only. Not a result for the {original_count}-match card.")
    elif experiment_settled is not None:
        lines.append(f"Experiment: {experiment_settled}/{EXPERIMENT_SIZE} tickets settled")
    lines.append(f"Details: {details}")
    return "\n".join(lines)


def freeze_message(original_count: int, analysed: int, details: str) -> str:
    """Sent when a partial card is frozen, before any match is played: no scores."""
    unmatched = original_count - analysed
    lines = ["Ticket processed · frozen",
             f"Original card: {original_count} matches",
             f"Analysed: {analysed} · Unmatched: {unmatched}"]
    if unmatched > 0:
        lines.append(f"The {unmatched} unmatched matches are not included.")
    lines.append("Results come after the games. Full-ticket result: not known.")
    lines.append(f"Details: {details}")
    return "\n".join(lines)
