"""Odds of a multi-match jackpot card (17 matches, up to 7 doubles) from the bookmaker's prices.

Pure arithmetic, standard library only. Nothing here predicts anything: it turns
the prices on the card into chances, picks where doubles help most, and says how
likely each number of correct matches is. The chances are only as good as the
prices (which were well calibrated in this project's own data).

Rules used (SportPesa Mega Jackpot Pro, as read from the site on 2026-12-21):
17 matches, at most 7 double picks, no triple picks, so a card with d doubles
is 2**d lines of one stake each. Prize amounts for 12 to 16 correct are not
published by the site, so this module takes a payout table from the caller.
"""
from collections.abc import Sequence
from dataclasses import dataclass

MATCHES = 17
MAX_DOUBLES = 7
DEFAULT_STAKE = 99  # KSh per line


def chances(prices: Sequence) -> list[float]:
    """Home, draw, away chances from three decimal prices, with the bookmaker's margin removed."""
    if isinstance(prices, (str, bytes)) or len(prices) != 3:
        raise ValueError("each match needs three prices")
    inverse = []
    for value in prices:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 1 or value == float("inf"):
            raise ValueError("prices must be finite decimal numbers greater than one")
        inverse.append(1.0 / value)
    total = sum(inverse)
    return [x / total for x in inverse]


def _card(card: Sequence, matches: int) -> list[list[float]]:
    if isinstance(card, (str, bytes)) or len(card) != matches:
        raise ValueError(f"the card needs {matches} matches")
    return [chances(row) for row in card]


def count_distribution(hit_chances: Sequence[float]) -> list[float]:
    """Chance of exactly k matches covered, for k = 0..n, when match i is covered with hit_chances[i]."""
    dist = [1.0]
    for p in hit_chances:
        nxt = [0.0] * (len(dist) + 1)
        for k, v in enumerate(dist):
            nxt[k] += v * (1 - p)
            nxt[k + 1] += v * p
        dist = nxt
    return dist


def double_positions(card_chances: Sequence[Sequence[float]], doubles: int) -> list[int]:
    """The matches where a second pick adds the most.

    Picking the two likeliest outcomes lifts that match's hit chance from p1 to p1 + p2,
    a factor of 1 + p2/p1. The chance of getting every match right is the product of those
    chances, so doubling the matches with the biggest factor maximises it. Ties go to the
    earlier match so the answer is the same every time.
    """
    if not 0 <= doubles <= MAX_DOUBLES:
        raise ValueError(f"doubles must be between 0 and {MAX_DOUBLES}")
    ranked = []
    for index, row in enumerate(card_chances):
        p = sorted(row, reverse=True)
        ranked.append((-(p[1] / p[0]), index))
    ranked.sort()
    return sorted(index for _, index in ranked[:doubles])


@dataclass(frozen=True)
class Plan:
    doubles: tuple[int, ...]       # 0-based match numbers that get two picks
    lines: int                     # 2 ** doubles
    cost: int                      # lines * stake
    hit_chances: tuple[float, ...]  # per match, with the doubles applied
    distribution: tuple[float, ...]  # distribution[k] = chance of exactly k matches right on the best line

    def at_least(self, k: int) -> float:
        """Chance that at least one line has k or more matches right."""
        return sum(self.distribution[k:])

    def exactly(self, k: int) -> float:
        return self.distribution[k]


def plan(card: Sequence, doubles: int = MAX_DOUBLES, stake: int = DEFAULT_STAKE, matches: int = MATCHES) -> Plan:
    """Odds for a card of prices (one [home, draw, away] row per match) played with the given number of doubles.

    "Best line" counts matches right on the best of the 2**doubles lines. A line with a double on a
    match is right there if either of its two picks lands, so the best line is right on a match exactly
    when the match is covered.
    """
    rows = _card(card, matches)
    where = double_positions(rows, doubles)
    hits = []
    for index, row in enumerate(rows):
        p = sorted(row, reverse=True)
        hits.append(p[0] + p[1] if index in where else p[0])
    return Plan(tuple(where), 2 ** doubles, stake * 2 ** doubles, tuple(hits), tuple(count_distribution(hits)))


def expected_return(p: Plan, payouts: dict[int, float]) -> float:
    """Expected prize money for one play of the card, given a payout per number of matches right.

    Pay the prize for the exact count only (the best line wins its own tier). Ignores prizes shared
    with other winners, which cut the real figure for any jackpot many people hit.
    """
    return sum(p.exactly(k) * amount for k, amount in payouts.items())


def one_in(chance: float) -> float:
    """'1 in N' for a chance (infinity when the chance is zero)."""
    return float("inf") if chance <= 0 else 1.0 / chance
