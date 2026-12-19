"""Independent synthetic/research paper portfolio, with no model integration.

Control: take the K fixtures with the smallest top-two gaps. If needed,
replace the least-tight draw favourites with the next-tightest team favourites
to make room for D and U. Shuffle with random.Random(seed).shuffle; assign D
then U from shuffled team favourites and R from the shuffled remainder.
R swaps to the second-ranked outcome.
"""
from fractions import Fraction
import re
import random
from collections.abc import Mapping, Sequence

OUTCOMES = "HDA"
GROUPS = "DUR"


def _prices(prices: Sequence) -> list[tuple[Fraction, ...]]:
    if isinstance(prices, (str, bytes)) or not isinstance(prices, Sequence) or not 11 <= len(prices) <= 100:
        raise ValueError("prices must contain 11 to 100 fixtures")
    result = []
    for row in prices:
        if isinstance(row, (str, bytes)) or not isinstance(row, Sequence) or len(row) != 3:
            raise ValueError("each fixture needs three prices")
        values = []
        for value in row:
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ValueError("prices must be finite decimal numbers greater than one")
            try:
                text = str(value)
                if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", text):
                    raise ValueError("invalid decimal")
                number = Fraction(text)
            except (ValueError, ZeroDivisionError, OverflowError) as exc:
                raise ValueError("prices must be finite decimal numbers greater than one") from exc
            if number <= 1:
                raise ValueError("prices must be greater than one")
            values.append(number)
        inverse = [1 / number for number in values]
        total = sum(inverse)
        result.append(tuple(number / total for number in inverse))
    return result


def _entries(base: list[str], blocks: dict[str, list[int]], ranks: list[list[int]]) -> dict[str, str]:
    entries = {}
    # Binary mask gives Market, D, U, D+U, R, D+R, U+R, D+U+R.
    groups = [group for group in GROUPS if group in blocks]
    for mask in range(1 << len(groups)):
        active = [g for bit, g in enumerate(groups) if mask & (1 << bit)]
        name = "+".join(active) if active else "Market"
        picks = base.copy()
        for group in active:
            for index in blocks[group]:
                if group == "D":
                    picks[index] = "D"
                elif group == "U":
                    picks[index] = "A" if base[index] == "H" else "H"
                else:
                    picks[index] = OUTCOMES[ranks[index][1]]
        entries[name] = "".join(picks)
    return entries


def build_portfolio(prices: Sequence, rules: Mapping, seed: str) -> dict:
    """Create strategy and matched-random paper entries in upload order."""
    probabilities = _prices(prices)
    if not isinstance(seed, str):
        raise ValueError("seed must be a string")
    if not isinstance(rules, Mapping) or any(not isinstance(g, str) or g not in GROUPS or len(g) != 1 for g in rules):
        raise ValueError("rules must map D, U and/or R to counts")
    if any(isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 5 for v in rules.values()):
        raise ValueError("rule counts must be integers from 1 to 5")
    ranks = [sorted(range(3), key=lambda x: (-p[x], x)) for p in probabilities]
    base = [OUTCOMES[rank[0]] for rank in ranks]
    eligible = [i for i, pick in enumerate(base) if pick != "D"]
    count = sum(rules.values())
    if rules.get("D", 0) + rules.get("U", 0) > len(eligible) or count > len(base):
        raise ValueError("not enough eligible fixtures for disjoint changes")
    gap = lambda i: probabilities[i][ranks[i][0]] - probabilities[i][ranks[i][1]]
    remaining = set(range(len(base)))
    blocks = {}
    for group in GROUPS:
        if group not in rules:
            continue
        if group == "D":
            key = lambda i: (-probabilities[i][1] / probabilities[i][ranks[i][0]], i)
        elif group == "U":
            key = lambda i: (abs(probabilities[i][0] - probabilities[i][2]), i)
        else:
            key = lambda i: (gap(i), i)
        candidates = remaining if group == "R" else remaining.intersection(eligible)
        selected = sorted(candidates, key=key)[:rules[group]]
        blocks[group] = selected
        remaining.difference_update(selected)
    ordered = sorted(range(len(base)), key=lambda i: (gap(i), i))
    pool = ordered[:count]
    required_teams = rules.get("D", 0) + rules.get("U", 0)
    missing = required_teams - sum(base[i] != "D" for i in pool)
    if missing > 0:
        remove = [i for i in reversed(pool) if base[i] == "D"][:missing]
        replacements = [i for i in ordered[count:] if base[i] != "D"][:missing]
        pool = [i for i in pool if i not in remove] + replacements
        pool.sort(key=lambda i: (gap(i), i))
    random.Random(seed).shuffle(pool)
    control_blocks = {}
    remaining_pool = pool.copy()
    for group in GROUPS:
        if group in rules:
            candidates = remaining_pool if group == "R" else [i for i in remaining_pool if base[i] != "D"]
            selected = candidates[:rules[group]]
            control_blocks[group] = selected
            remaining_pool = [i for i in remaining_pool if i not in selected]
    return {"entries": _entries(base, blocks, ranks), "control": _entries(base, control_blocks, ranks),
            "blocks": {g: [i + 1 for i in indices] for g, indices in blocks.items()}, "seed": seed}


def score_portfolio(portfolio: Mapping, outcomes: str) -> dict:
    """Score complete entries; qualification requires at least n - 4 hits."""
    if not isinstance(outcomes, str) or not 11 <= len(outcomes) <= 100 or any(c not in OUTCOMES for c in outcomes):
        raise ValueError("outcomes must be a complete H/D/A string for 11 to 100 fixtures")
    if not isinstance(portfolio, Mapping):
        raise ValueError("portfolio must be a mapping")
    scoresets = []
    for field in ("entries", "control"):
        entries = portfolio.get(field)
        if not isinstance(entries, Mapping) or not entries or "Market" not in entries:
            raise ValueError(f"{field} must contain Market and complete entries")
        scores = {}
        for name, entry in entries.items():
            if not isinstance(name, str) or not name or not isinstance(entry, str) or len(entry) != len(outcomes) or any(c not in OUTCOMES for c in entry):
                raise ValueError(f"invalid {field} entry")
            scores[name] = sum(a == b for a, b in zip(entry, outcomes))
        scoresets.append(scores)
    if set(scoresets[0]) != set(scoresets[1]):
        raise ValueError("entries and control must have matching names")
    if portfolio["entries"]["Market"] != portfolio["control"]["Market"]:
        raise ValueError("entries and control must share their market baseline")
    scores, control = scoresets
    best, control_best = max(scores.values()), max(control.values())
    threshold = (9 * len(outcomes) + 9) // 10
    return {"scores": scores, "best": best, "winners": [k for k, v in scores.items() if v == best],
            "qualified": best >= len(outcomes) - 4, "hit90": best >= threshold,
            "control_scores": control, "control_best": control_best,
            "control_qualified": control_best >= len(outcomes) - 4, "control_hit90": control_best >= threshold}
