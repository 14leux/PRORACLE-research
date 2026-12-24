"""Chances from the bookmaker's prices for a 17-match jackpot card. Pure arithmetic, standard library only.

Nothing here predicts anything: it removes the margin from three prices and counts how many matches are likely to be
covered. proracle/jackpot_tickets.py builds the tickets.
"""
from collections.abc import Sequence

MATCHES = 17
DEFAULT_STAKE = 99  # KSh per row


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


def one_in(chance: float) -> float:
    """'1 in N' for a chance (infinity when the chance is zero)."""
    return float("inf") if chance <= 0 else 1.0 / chance
