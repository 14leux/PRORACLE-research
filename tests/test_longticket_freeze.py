"""Offline tests for the long-ticket experiment freeze (proracle/longticket.py, design lt-v1).

Synthetic data only: no real team, fixture, ticket or price from any upload appears here. The four
reference slates are arithmetic fixtures: structurally equivalent to four historical uploads (same pick
pattern, same results, same orientation of the prices) with invented probabilities and prices that keep
the same rank orders, so the freeze must give portfolio 1 of 4, original 0 of 4 and a matched-random
expectation of 0.2583. The brute-force control below exists only to check that arithmetic; the real
control is Goal 4.
"""

from __future__ import annotations

import itertools
import random
import unittest
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from proracle import longticket as lt

FROZEN = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)
RECEIVED = FROZEN - timedelta(minutes=2)
PREDICTED = FROZEN - timedelta(days=1)
KICKOFF = FROZEN + timedelta(hours=5)
PICK = {"H": "HOME_WIN", "D": "DRAW", "A": "AWAY_WIN"}
INTAKE = "00000000-0000-4000-8000-00000000aa01"
TICKET = "00000000-0000-4000-8000-00000000bb01"

SYNTHETIC = {
    '26 Nov': (
        ('H', 0.68, 0.2, 0.12, None, 'H'),
        ('H', 0.48, 0.28, 0.24, (2.2, 3.3, 3.6), 'D'),
        ('A', 0.15, 0.199, 0.651, (3.6, 3.3, 2.2), 'A'),
        ('A', 0.12, 0.27, 0.61, (2.2, 3.3, 3.6), 'H'),
        ('A', 0.23, 0.198, 0.572, (3.6, 3.3, 2.2), 'A'),
        ('A', 0.12, 0.197, 0.683, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.59, 0.29, 0.12, (3.6, 3.3, 2.2), 'A'),
        ('A', 0.149, 0.196, 0.655, (3.6, 3.3, 2.2), 'H'),
        ('A', 0.22, 0.195, 0.585, (3.6, 3.3, 2.2), 'A'),
        ('H', 0.658, 0.194, 0.148, (2.2, 3.3, 3.6), 'H'),
    ),
    '27 Nov': (
        ('H', 0.5, 0.27, 0.23, (2.2, 3.3, 3.6), 'H'),
        ('A', 0.12, 0.2, 0.68, (2.2, 3.3, 3.6), 'A'),
        ('A', 0.15, 0.199, 0.651, (3.6, 3.3, 2.2), 'H'),
        ('H', 0.682, 0.198, 0.12, (3.6, 3.3, 2.2), 'H'),
        ('H', 0.6, 0.28, 0.12, None, 'D'),
        ('A', 0.12, 0.197, 0.683, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.584, 0.196, 0.22, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.685, 0.195, 0.12, (3.6, 3.3, 2.2), 'D'),
        ('H', 0.47, 0.29, 0.24, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.657, 0.194, 0.149, (2.2, 3.3, 3.6), 'D'),
    ),
    '28 Nov': (
        ('A', 0.147, 0.2, 0.653, (3.6, 3.3, 2.2), 'H'),
        ('H', 0.657, 0.199, 0.144, (2.2, 3.3, 3.6), 'D'),
        ('H', 0.48, 0.29, 0.23, (2.2, 3.3, 3.6), 'H'),
        ('A', 0.149, 0.198, 0.653, (3.6, 3.3, 2.2), 'A'),
        ('A', 0.143, 0.197, 0.66, (3.6, 3.3, 2.2), 'A'),
        ('H', 0.684, 0.196, 0.12, (3.6, 3.3, 2.2), 'D'),
        ('A', 0.12, 0.195, 0.685, (2.2, 3.3, 3.6), 'D'),
        ('H', 0.66, 0.194, 0.146, (2.2, 3.3, 3.6), 'A'),
        ('H', 0.48, 0.28, 0.24, (2.2, 3.3, 3.6), 'D'),
        ('H', 0.58, 0.27, 0.15, (2.2, 3.3, 3.6), 'D'),
        ('A', 0.12, 0.193, 0.687, (2.5, 3.2, 2.5), 'H'),
        ('H', 0.66, 0.192, 0.148, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.689, 0.191, 0.12, (2.5, 3.2, 2.5), 'A'),
        ('H', 0.69, 0.19, 0.12, (3.6, 3.3, 2.2), 'A'),
        ('H', 0.666, 0.189, 0.145, (2.2, 3.3, 3.6), 'A'),
        ('H', 0.592, 0.188, 0.22, (2.2, 3.3, 3.6), 'A'),
    ),
    '8 Dec': (
        ('H', 0.653, 0.2, 0.147, (2.2, 3.3, 3.6), 'H'),
        ('A', 0.12, 0.29, 0.59, (2.2, 3.3, 3.6), 'D'),
        ('A', 0.22, 0.199, 0.581, (3.6, 3.3, 2.2), 'D'),
        ('H', 0.658, 0.198, 0.144, (2.2, 3.3, 3.6), 'A'),
        ('A', 0.12, 0.197, 0.683, (2.2, 3.3, 3.6), 'H'),
        ('A', 0.12, 0.27, 0.61, (2.2, 3.3, 3.6), 'D'),
        ('H', 0.684, 0.196, 0.12, (3.6, 3.3, 2.2), 'D'),
        ('H', 0.659, 0.195, 0.146, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.656, 0.194, 0.15, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.662, 0.193, 0.145, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.688, 0.192, 0.12, (3.6, 3.3, 2.2), 'A'),
        ('H', 0.66, 0.191, 0.149, (2.2, 3.3, 3.6), 'H'),
        ('H', 0.662, 0.19, 0.148, (2.2, 3.3, 3.6), 'D'),
        ('A', 0.23, 0.189, 0.581, (3.6, 3.3, 2.2), 'H'),
        ('A', 0.24, 0.28, 0.48, (3.6, 3.3, 2.2), 'D'),
    ),
}


def fid(slate: int, i: int) -> str:
    return f"00000000-0000-4000-8{slate:03d}-{i:012d}"


def pid(slate: int, i: int) -> str:
    return f"00000000-0000-4000-9{slate:03d}-{i:012d}"


def make_source(
    legs,
    *,
    slate: int = 1,
    rows_read: int | None = None,
    frozen_at: datetime = FROZEN,
    kind: str = "TICKET",
    ticket_kind: str = "SCREENSHOT",
    received_at: datetime | None = None,
    kickoff: datetime | None = None,
    ids=None,
    unmapped=(),
) -> lt.FreezeSource:
    """A persisted ticket for synthetic legs: (a, home, draw, away, odds, result) tuples."""
    received_at = received_at if received_at is not None else frozen_at - timedelta(minutes=2)
    rows, a_rows, preds, kickoffs = [], [], {}, {}
    kickoff = kickoff if kickoff is not None else frozen_at + timedelta(hours=5)
    predicted = frozen_at - timedelta(days=1)
    observed = min(received_at, frozen_at)
    for i, (a, home, draw, away, odds, _result) in enumerate(legs):
        f = ids[i] if ids else fid(slate, i)
        p = pid(slate, i)
        mapped = i not in unmapped
        rows.append(
            lt.ReadRow(
                position=i + 1,
                home_team=f"Home {i}",
                away_team=f"Away {i}",
                printed_kickoff=kickoff,
                odds=odds,
                fixture_id=f if mapped else None,
                observed_at=observed,
            )
        )
        if mapped:
            a_rows.append(lt.ArmARow(fixture_id=f, pick=PICK[a], source_prediction_id=p, kickoff_at=kickoff))
            preds[p] = lt.PredictionSnapshot(p, f, home, draw, away, predicted, kickoff)
            kickoffs[f] = kickoff
    n = len(legs) if rows_read is None else rows_read
    return lt.FreezeSource(
        ticket=lt.PersistedTicket(
            ticket_id=TICKET if slate == 1 else f"00000000-0000-4000-8000-0000000b{slate:04d}",
            ticket_kind=ticket_kind,
            design_version="shot-v1",
            frozen_at=frozen_at,
            fixture_count=len(a_rows),
            intake_id=INTAKE,
        ),
        intake=lt.IntakeRead(intake_id=INTAKE, kind=kind, received_at=received_at, rows_read=n, rows_kept=len(rows)),
        rows=tuple(rows),
        arm_a=tuple(a_rows),
        fixture_kickoffs=kickoffs,
        predictions=preds,
    )


def results_of(legs):
    return [PICK[leg[5]] for leg in legs]


def score(picks, results):
    return sum(p == r for p, r in zip(picks, results))


def entry_picks(freeze: lt.SlateFreeze, name: str):
    entry = next(e for e in freeze.entries if e.name == name)
    return sorted(entry.picks, key=lambda p: p.position)


def matched_random(freeze: lt.SlateFreeze, results) -> float:
    """Brute-force P(portfolio qualifies) with changes placed at random in the frozen pools (arithmetic check)."""
    n = freeze.original_count
    cutoff = n - 4
    a = [p.a_pick for p in entry_picks(freeze, "DRAWS")]
    s_a = score(a, results)
    if s_a >= cutoff:
        return 1.0

    def p_miss(name: str) -> float:
        picks = entry_picks(freeze, name)
        pool = [p for p in picks if p.in_eligible_set]
        k = next(e for e in freeze.entries if e.name == name).changes_made
        if k == 0:
            return 1.0
        total = hit = 0
        for sub in itertools.combinations(pool, k):
            trial = list(a)
            for p in sub:
                trial[p.position - 1] = "DRAW" if name == "DRAWS" else p.underdog_side
            total += 1
            hit += score(trial, results) >= cutoff
        return 1 - hit / total

    return 1 - p_miss("DRAWS") * p_miss("UNDERDOGS")


class ReferenceSlates(unittest.TestCase):
    EXPECTED = {
        "26 Nov": (5, 6, 3, True, 0.05),
        "27 Nov": (5, 4, 2, False, 0.208333),
        "28 Nov": (4, 5, 4, False, 0.0),
        "8 Dec": (5, 8, 6, False, 0.0),
    }

    def test_four_reference_slates_reproduce_portfolio_one_of_four_original_none_and_0_2583(self) -> None:
        qualified = original = 0
        expectation = 0.0
        for index, (name, legs) in enumerate(SYNTHETIC.items(), start=1):
            n = len(legs)
            with self.subTest(slate=name):
                freeze = lt.freeze_slate(make_source(legs, slate=index))
                self.assertIsNotNone(freeze)
                assert freeze is not None
                self.assertEqual((freeze.status, freeze.original_count, freeze.covered_count), ("ELIGIBLE", n, n))
                results = results_of(legs)
                a = [p.a_pick for p in entry_picks(freeze, "DRAWS")]
                s_a = score(a, results)
                s_d = score([p.pick for p in entry_picks(freeze, "DRAWS")], results)
                s_u = score([p.pick for p in entry_picks(freeze, "UNDERDOGS")], results)
                e_a, e_d, e_u, wins, p_expected = self.EXPECTED[name]
                self.assertEqual((s_a, s_d, s_u), (e_a, e_d, e_u))
                self.assertEqual(max(s_d, s_u) >= n - 4, wins)
                p = matched_random(freeze, results)
                self.assertAlmostEqual(p, p_expected, places=5)
                qualified += max(s_d, s_u) >= n - 4
                original += s_a >= n - 4
                expectation += p
        self.assertEqual((qualified, original), (1, 0))
        self.assertEqual(round(expectation, 4), 0.2583)


class Lengths(unittest.TestCase):
    def legs(self, n: int):
        # varied picks and prices; every leg has a team pick and valid prices
        out = []
        for i in range(n):
            a = "H" if i % 2 == 0 else "A"
            odds = (3.0 + i / 100, 3.3, 2.0) if i % 3 else (2.0, 3.3, 3.0 + i / 100)
            out.append((a, 0.5 if a == "H" else 0.2, 0.2 + i / 1000, 0.3 if a == "H" else 0.5, odds, "D"))
        return out

    def test_lengths_9_10_15_17_20_21(self) -> None:
        for n, status in ((9, "INELIGIBLE"), (10, "ELIGIBLE"), (15, "ELIGIBLE"), (17, "ELIGIBLE"), (20, "ELIGIBLE")):
            with self.subTest(n=n):
                freeze = lt.freeze_slate(make_source(self.legs(n)))
                assert freeze is not None
                self.assertEqual((freeze.status, freeze.original_count), (status, n))
                if status == "INELIGIBLE":
                    self.assertIn("outside 10 to 20", freeze.reason or "")
                    self.assertEqual(freeze.entries, ())
                else:
                    self.assertEqual(len(freeze.entries), 2)
                    for entry in freeze.entries:
                        self.assertEqual(len(entry.picks), n)
                        self.assertLessEqual(entry.changes_made, 3)

    def test_a_read_of_21_rows_has_only_20_stored_and_is_ineligible(self) -> None:
        freeze = lt.freeze_slate(make_source(self.legs(20), rows_read=21))
        assert freeze is not None
        self.assertEqual(freeze.status, "INELIGIBLE")
        self.assertIn("outside 10 to 20", freeze.reason or "")
        self.assertEqual((freeze.original_count, freeze.rejected_count), (21, 1))

    def test_a_pre_cutoff_read_of_exactly_20_rows_is_possibly_truncated(self) -> None:
        old = lt.CUTOFF_COMMIT_AT - timedelta(hours=1)
        source = make_source(self.legs(20), frozen_at=old + timedelta(minutes=2), received_at=old)
        freeze = lt.freeze_slate(source)
        assert freeze is not None
        self.assertEqual(freeze.status, "INELIGIBLE")
        self.assertIn("possibly truncated", freeze.reason or "")
        # the same read made after the change is a complete 20-row read
        new = lt.CUTOFF_COMMIT_AT + timedelta(hours=1)
        freeze2 = lt.freeze_slate(make_source(self.legs(20), frozen_at=new + timedelta(minutes=2), received_at=new))
        assert freeze2 is not None
        self.assertEqual(freeze2.status, "ELIGIBLE")
        # a pre-cutoff read of 19 rows is not suspected
        freeze3 = lt.freeze_slate(make_source(self.legs(19), frozen_at=old + timedelta(minutes=2), received_at=old))
        assert freeze3 is not None
        self.assertEqual(freeze3.status, "ELIGIBLE")


class ChangeRules(unittest.TestCase):
    def base(self, n: int = 12):
        legs = []
        for i in range(n):
            legs.append(("H", 0.5, 0.20 + i / 100, 0.3 - i / 100, (3.0, 3.3, 2.0), "H"))
        return legs

    def test_draws_take_the_three_highest_draw_probabilities(self) -> None:
        legs = self.base()
        freeze = lt.freeze_slate(make_source(legs))
        assert freeze is not None
        picks = entry_picks(freeze, "DRAWS")
        changed = [p.position for p in picks if p.changed]
        self.assertEqual(changed, [10, 11, 12])
        self.assertTrue(all(p.pick == "DRAW" and p.change_type == "team_to_draw" for p in picks if p.changed))
        ranked = sorted((p for p in picks if p.in_eligible_set), key=lambda p: p.rank or 0)
        self.assertEqual([p.position for p in ranked[:3]], [12, 11, 10])
        self.assertEqual([p.rank for p in ranked[:3]], [1, 2, 3])
        for p in picks:
            if not p.changed:
                self.assertEqual(p.pick, p.a_pick)

    def test_fewer_than_three_candidates_changes_only_those_and_is_never_topped_up(self) -> None:
        legs = [("D", 0.3, 0.4, 0.3, (3.0, 3.3, 2.0), "D")] * 8 + [("H", 0.5, 0.3, 0.2, (3.0, 3.3, 2.0), "D")] * 2
        freeze = lt.freeze_slate(make_source(legs))
        assert freeze is not None
        draws = next(e for e in freeze.entries if e.name == "DRAWS")
        self.assertEqual((draws.changes_made, draws.eligible_count), (2, 2))
        self.assertEqual(sum(p.changed for p in draws.picks), 2)

    def test_all_draw_picks_leave_the_draws_entry_unchanged(self) -> None:
        legs = [("D", 0.3, 0.4, 0.3, (3.0, 3.3, 2.0), "D")] * 10
        freeze = lt.freeze_slate(make_source(legs))
        assert freeze is not None
        draws = next(e for e in freeze.entries if e.name == "DRAWS")
        self.assertEqual((draws.changes_made, draws.eligible_count), (0, 0))

    def test_underdog_is_the_longer_team_price_with_two_change_types(self) -> None:
        # leg 1: A=H, home is the favourite (shorter), underdog = away
        # leg 2: A=D, away longer -> underdog = away (draw_to_team)
        legs = [
            ("H", 0.5, 0.2, 0.3, (1.8, 3.3, 4.5), "A"),
            ("D", 0.3, 0.45, 0.25, (2.0, 3.3, 4.0), "A"),
            ("H", 0.5, 0.2, 0.3, (4.0, 3.3, 1.9), "H"),  # underdog = home; A already picked it -> excluded
        ] + [("H", 0.55, 0.2, 0.25, (1.7, 3.5, 5.0), "H")] * 7
        freeze = lt.freeze_slate(make_source(legs))
        assert freeze is not None
        picks = entry_picks(freeze, "UNDERDOGS")
        self.assertEqual(picks[0].underdog_side, "AWAY_WIN")
        self.assertEqual(picks[0].change_type if picks[0].changed else None, "favourite_to_underdog")
        self.assertEqual((picks[1].changed, picks[1].change_type, picks[1].pick), (True, "draw_to_team", "AWAY_WIN"))
        self.assertFalse(picks[2].in_eligible_set)
        self.assertFalse(picks[2].changed)
        self.assertEqual(picks[2].underdog_side, "HOME_WIN")

    def test_underdogs_rank_by_the_model_probability_that_the_underdog_wins(self) -> None:
        legs = [("H", 0.5, 0.2, 0.1 + i / 50, (1.8, 3.3, 4.5), "H") for i in range(10)]
        legs = [(a, 1 - d - aw, d, aw, o, r) for a, _h, d, aw, o, r in legs]
        freeze = lt.freeze_slate(make_source(legs))
        assert freeze is not None
        picks = entry_picks(freeze, "UNDERDOGS")
        self.assertEqual([p.position for p in picks if p.changed], [8, 9, 10])
        top = next(p for p in picks if p.position == 10)
        self.assertEqual((top.rank, round(top.rank_input, 6)), (1, round(legs[9][3], 6)))

    def test_missing_prices_make_a_leg_ineligible_for_underdogs_only(self) -> None:
        legs = self.base()
        legs = [(a, h, d, aw, None, r) for a, h, d, aw, _o, r in legs]
        freeze = lt.freeze_slate(make_source(legs))
        assert freeze is not None
        under = next(e for e in freeze.entries if e.name == "UNDERDOGS")
        draws = next(e for e in freeze.entries if e.name == "DRAWS")
        self.assertEqual((under.changes_made, under.eligible_count), (0, 0))
        self.assertEqual(draws.changes_made, 3)
        self.assertTrue(all(p.home_odds is None and p.pick == p.a_pick for p in under.picks))

    def test_equal_team_prices_are_ineligible_and_nothing_is_imputed(self) -> None:
        legs = [(a, h, d, aw, (2.5, 3.0, 2.5), r) for a, h, d, aw, _o, r in self.base()]
        freeze = lt.freeze_slate(make_source(legs))
        assert freeze is not None
        under = next(e for e in freeze.entries if e.name == "UNDERDOGS")
        self.assertEqual((under.changes_made, under.eligible_count), (0, 0))
        self.assertTrue(all(p.underdog_side is None for p in under.picks))

    def test_invalid_prices_are_ineligible(self) -> None:
        for bad in ((1.0, 3.0, 2.0), (float("nan"), 3.0, 2.0), (0.5, 3.0, 2.0), (3.0, 3.0, float("inf"))):
            with self.subTest(odds=bad):
                legs = [(a, h, d, aw, bad, r) for a, h, d, aw, _o, r in self.base()]
                freeze = lt.freeze_slate(make_source(legs))
                assert freeze is not None
                under = next(e for e in freeze.entries if e.name == "UNDERDOGS")
                self.assertEqual(under.eligible_count, 0)

    def test_prices_never_change_the_draws_entry_or_arm_a(self) -> None:
        legs = self.base()
        with_prices = lt.freeze_slate(make_source(legs))
        without = lt.freeze_slate(make_source([(a, h, d, aw, None, r) for a, h, d, aw, _o, r in legs]))
        assert with_prices is not None and without is not None
        strip = lambda f: [  # noqa: E731
            (p.position, p.pick, p.a_pick, p.changed, p.rank, p.rank_input) for p in entry_picks(f, "DRAWS")
        ]
        self.assertEqual(strip(with_prices), strip(without))

    def test_ties_break_on_the_full_fixture_id_not_a_prefix(self) -> None:
        # identical probabilities; ids share the first 12 characters and differ only after them
        ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(12)]
        order = list(range(12))
        random.Random(5).shuffle(order)
        legs = [("H", 0.5, 0.3, 0.2, (2.0, 3.3, 3.0), "H")] * 12
        source = make_source(legs, ids=[ids[i] for i in order])
        freeze = lt.freeze_slate(source)
        assert freeze is not None
        changed_ids = sorted(p.fixture_id for p in entry_picks(freeze, "DRAWS") if p.changed)
        self.assertEqual(changed_ids, sorted(ids)[:3])
        changed_u = sorted(p.fixture_id for p in entry_picks(freeze, "UNDERDOGS") if p.changed)
        self.assertEqual(changed_u, sorted(ids)[:3])


class Determinism(unittest.TestCase):
    def test_reordered_inputs_give_identical_output(self) -> None:
        legs = SYNTHETIC["28 Nov"]
        source = make_source(legs, slate=3)
        base = lt.freeze_slate(source)
        assert base is not None
        for seed in range(6):
            rng = random.Random(seed)
            rows, arm_a = list(source.rows), list(source.arm_a)
            rng.shuffle(rows)
            rng.shuffle(arm_a)
            preds = dict(rng.sample(sorted(source.predictions.items()), len(source.predictions)))
            kick = dict(rng.sample(sorted(source.fixture_kickoffs.items()), len(source.fixture_kickoffs)))
            shuffled = replace(source, rows=tuple(rows), arm_a=tuple(arm_a), predictions=preds, fixture_kickoffs=kick)
            self.assertEqual(lt.freeze_slate(shuffled), base)
            self.assertEqual(lt.to_payload(lt.freeze_slate(shuffled)), lt.to_payload(base))  # type: ignore[arg-type]

    def test_a_later_prediction_or_price_changes_nothing(self) -> None:
        legs = SYNTHETIC["8 Dec"]
        source = make_source(legs, slate=4)
        base = lt.freeze_slate(source)
        # a newer prediction for the same fixture with other probabilities exists, but arm A names its own
        preds = dict(source.predictions)
        for i in range(len(legs)):
            f = fid(4, i)
            preds[f"late-{i}"] = lt.PredictionSnapshot(f"late-{i}", f, 0.1, 0.8, 0.1, FROZEN + timedelta(hours=1), KICKOFF)
        self.assertEqual(lt.freeze_slate(replace(source, predictions=preds)), base)

    def test_no_clock_is_read(self) -> None:
        # the freeze is a function of its input alone: same input, same output on repeat
        source = make_source(SYNTHETIC["26 Nov"])
        self.assertEqual(lt.freeze_slate(source), lt.freeze_slate(source))


class Eligibility(unittest.TestCase):
    def legs(self):
        return SYNTHETIC["26 Nov"]

    def freeze(self, source):
        result = lt.freeze_slate(source)
        assert result is not None
        return result

    def test_a_started_leg_makes_the_slate_ineligible_and_is_not_dropped(self) -> None:
        source = make_source(self.legs())
        f0 = source.rows[0].fixture_id
        kickoffs = dict(source.fixture_kickoffs)
        kickoffs[f0] = FROZEN - timedelta(minutes=1)
        out = self.freeze(replace(source, fixture_kickoffs=kickoffs))
        self.assertEqual(out.status, "INELIGIBLE")
        self.assertIn("leg 1", out.reason or "")
        self.assertEqual(out.entries, ())
        self.assertEqual(len(out.legs), 10)  # the leg stays on record
        self.assertEqual(out.covered_count, 10)

    def test_a_kickoff_equal_to_the_freeze_is_not_strictly_after_it(self) -> None:
        source = make_source(self.legs())
        kickoffs = dict(source.fixture_kickoffs)
        kickoffs[source.rows[3].fixture_id] = FROZEN
        self.assertEqual(self.freeze(replace(source, fixture_kickoffs=kickoffs)).status, "INELIGIBLE")

    def test_a_moved_kickoff_makes_the_slate_ineligible(self) -> None:
        source = make_source(self.legs())
        kickoffs = dict(source.fixture_kickoffs)
        kickoffs[source.rows[2].fixture_id] = FROZEN - timedelta(hours=3)
        out = self.freeze(replace(source, fixture_kickoffs=kickoffs))
        self.assertEqual(out.status, "INELIGIBLE")
        self.assertIn("leg 3", out.reason or "")

    def test_the_prediction_kickoff_and_the_printed_kickoff_count_too(self) -> None:
        source = make_source(self.legs())
        preds = dict(source.predictions)
        p0 = source.arm_a[0].source_prediction_id
        preds[p0] = replace(preds[p0], kickoff_at=FROZEN - timedelta(minutes=5))
        self.assertEqual(self.freeze(replace(source, predictions=preds)).status, "INELIGIBLE")
        rows = list(source.rows)
        rows[1] = replace(rows[1], printed_kickoff=FROZEN - timedelta(minutes=5))
        self.assertEqual(self.freeze(replace(source, rows=tuple(rows))).status, "INELIGIBLE")

    def test_a_missing_printed_kickoff_is_not_a_mismatch(self) -> None:
        source = make_source(self.legs())
        rows = [replace(r, printed_kickoff=None) for r in source.rows]
        out = self.freeze(replace(source, rows=tuple(rows)))
        self.assertEqual(out.status, "ELIGIBLE")
        self.assertTrue(all(leg.printed_kickoff_at is None for leg in out.legs))

    def test_a_prediction_recorded_after_the_freeze_is_ineligible(self) -> None:
        source = make_source(self.legs())
        preds = dict(source.predictions)
        p0 = source.arm_a[0].source_prediction_id
        preds[p0] = replace(preds[p0], predicted_at=FROZEN + timedelta(seconds=1))
        out = self.freeze(replace(source, predictions=preds))
        self.assertEqual(out.status, "INELIGIBLE")
        self.assertIn("after the freeze", out.reason or "")

    def test_a_price_or_upload_received_after_the_freeze_is_ineligible(self) -> None:
        source = make_source(self.legs())
        late = replace(source.intake, received_at=FROZEN + timedelta(seconds=1))
        self.assertEqual(self.freeze(replace(source, intake=late)).status, "INELIGIBLE")
        rows = list(source.rows)
        rows[0] = replace(rows[0], observed_at=FROZEN + timedelta(seconds=1))
        self.assertEqual(self.freeze(replace(source, rows=tuple(rows))).status, "INELIGIBLE")

    def test_arm_a_must_be_the_argmax_of_its_stored_prediction(self) -> None:
        source = make_source(self.legs())
        a_rows = list(source.arm_a)
        a_rows[0] = replace(a_rows[0], pick="DRAW")
        out = self.freeze(replace(source, arm_a=tuple(a_rows)))
        self.assertEqual(out.status, "INELIGIBLE")
        self.assertIn("does not match", out.reason or "")

    def test_an_unmatched_row_is_incomplete_coverage_k_of_n(self) -> None:
        out = self.freeze(make_source(self.legs(), unmapped=(4,)))
        self.assertEqual((out.status, out.reason, out.covered_count, out.original_count), ("INELIGIBLE", "incomplete coverage 9/10", 9, 10))
        self.assertEqual(out.entries, ())

    def test_rejected_rows_count_in_the_original_count(self) -> None:
        out = self.freeze(make_source(self.legs(), rows_read=13))
        self.assertEqual((out.status, out.reason, out.original_count, out.rejected_count), ("INELIGIBLE", "incomplete coverage 10/13", 13, 3))

    def test_two_rows_on_one_fixture_cover_it_once(self) -> None:
        source = make_source(self.legs())
        rows = list(source.rows)
        rows[1] = replace(rows[1], fixture_id=rows[0].fixture_id)
        out = self.freeze(replace(source, rows=tuple(rows)))
        self.assertEqual((out.status, out.reason), ("INELIGIBLE", "incomplete coverage 9/10"))

    def test_a_row_without_a_stored_prediction_is_not_covered(self) -> None:
        source = make_source(self.legs())
        preds = dict(source.predictions)
        del preds[source.arm_a[2].source_prediction_id]
        out = self.freeze(replace(source, predictions=preds))
        self.assertEqual(out.reason, "incomplete coverage 9/10")

    def test_slate_kind_reads_and_simulated_tickets_are_excluded(self) -> None:
        self.assertIsNone(lt.freeze_slate(make_source(self.legs(), kind="SLATE")))
        self.assertIsNone(lt.freeze_slate(make_source(self.legs(), ticket_kind="SIMULATED")))

    def test_the_slate_is_stamped_with_the_stored_freeze_and_the_design(self) -> None:
        out = self.freeze(make_source(self.legs()))
        self.assertEqual((out.design_version, out.frozen_at, out.normaliser_version), ("lt-v1", FROZEN, "lt-norm-v1"))
        self.assertEqual(out.odds_received_at, RECEIVED)
        for entry in out.entries:
            for p in entry.picks:
                self.assertEqual(p.odds_received_at, RECEIVED)

    def test_every_leg_records_the_three_kickoffs_and_the_prediction(self) -> None:
        out = self.freeze(make_source(self.legs()))
        for leg in out.legs:
            self.assertEqual(
                (leg.fixture_kickoff_at, leg.prediction_kickoff_at, leg.printed_kickoff_at), (KICKOFF, KICKOFF, KICKOFF)
            )
            self.assertEqual(leg.status, "OK")
            self.assertIsNotNone(leg.source_prediction_id)


class Keys(unittest.TestCase):
    def test_a_reupload_of_the_same_slate_has_the_same_dedup_key(self) -> None:
        legs = SYNTHETIC["26 Nov"]
        a = lt.freeze_slate(make_source(legs, slate=1))
        b = lt.freeze_slate(make_source(legs, slate=1, frozen_at=FROZEN + timedelta(minutes=30), kickoff=KICKOFF))
        assert a is not None and b is not None
        self.assertEqual(a.dedup_key, b.dedup_key)
        self.assertEqual(a.alias_key, b.alias_key)

    def test_the_key_does_not_depend_on_the_order_of_the_rows(self) -> None:
        source = make_source(SYNTHETIC["26 Nov"])
        shuffled = replace(source, rows=tuple(reversed(source.rows)))
        self.assertEqual(lt.freeze_slate(source).dedup_key, lt.freeze_slate(shuffled).dedup_key)  # type: ignore[union-attr]

    def test_overlapping_slates_have_different_keys(self) -> None:
        legs = SYNTHETIC["28 Nov"][:12]
        a = lt.freeze_slate(make_source(legs, slate=1))
        ids = [fid(1, i) for i in range(11)] + [fid(9, 99)]
        b = lt.freeze_slate(make_source(legs, slate=2, ids=ids))
        assert a is not None and b is not None
        self.assertNotEqual(a.dedup_key, b.dedup_key)

    def test_an_unmapped_leg_is_keyed_by_normalised_names_and_printed_kickoff(self) -> None:
        legs = SYNTHETIC["26 Nov"]
        out = lt.freeze_slate(make_source(legs, unmapped=(2,)))
        assert out is not None
        self.assertIn("n:home 2|away 2|2030-01-01T14:00", out.dedup_key)
        self.assertEqual(out.dedup_key.count("f:"), 9)
        self.assertEqual(out.alias_key.count("a:"), 10)

    def test_the_alias_key_links_a_later_fully_mapped_upload_to_an_incomplete_one(self) -> None:
        legs = SYNTHETIC["26 Nov"]
        incomplete = lt.freeze_slate(make_source(legs, unmapped=(2,)))
        complete = lt.freeze_slate(make_source(legs))
        assert incomplete is not None and complete is not None
        self.assertNotEqual(incomplete.dedup_key, complete.dedup_key)
        self.assertEqual(incomplete.alias_key, complete.alias_key)

    def test_normaliser_folds_case_accents_punctuation_and_club_affixes(self) -> None:
        self.assertEqual(lt.normalise_team_name("  FC Bayern  München "), "bayern munchen")
        self.assertEqual(lt.normalise_team_name("Be'er Sheva"), lt.normalise_team_name("Beer Sheva"))
        self.assertEqual(lt.normalise_team_name("Tromsø"), lt.normalise_team_name("Tromsoe"))
        self.assertEqual(lt.normalise_team_name("St. Pauli & Co"), "st pauli and co")
        self.assertEqual(lt.NORMALISER_VERSION, "lt-norm-v1")


class Payload(unittest.TestCase):
    def test_the_payload_is_json_ready_and_complete(self) -> None:
        import json

        out = lt.freeze_slate(make_source(SYNTHETIC["8 Dec"], slate=4))
        assert out is not None
        payload = lt.to_payload(out)
        text = json.dumps(payload)  # must serialise as is
        self.assertIn("p_slate", payload)
        self.assertEqual(len(payload["p_legs"]), 15)
        self.assertEqual(len(payload["p_entries"]), 2)
        self.assertEqual(len(payload["p_picks"]), 30)
        # every pick row has the same keys (a PostgREST batch needs uniform keys)
        self.assertEqual(len({tuple(sorted(p)) for p in payload["p_picks"]}), 1)
        self.assertEqual(len({tuple(sorted(p)) for p in payload["p_legs"]}), 1)
        self.assertNotIn("NaN", text)

    def test_an_ineligible_slate_payload_has_legs_but_no_entries(self) -> None:
        out = lt.freeze_slate(make_source(SYNTHETIC["8 Dec"], unmapped=(0,)))
        assert out is not None
        payload = lt.to_payload(out)
        self.assertEqual((payload["p_entries"], payload["p_picks"]), ([], []))
        self.assertEqual(payload["p_slate"]["eligibility_status"], "INELIGIBLE")
        self.assertEqual(len(payload["p_legs"]), 15)
        self.assertEqual(len({tuple(sorted(p)) for p in payload["p_legs"]}), 1)

    def test_the_uuids_in_the_payload_are_the_ones_frozen(self) -> None:
        out = lt.freeze_slate(make_source(SYNTHETIC["26 Nov"]))
        assert out is not None
        payload = lt.to_payload(out)
        self.assertEqual(payload["p_slate"]["ticket_id"], TICKET)
        for pick in payload["p_picks"]:
            uuid.UUID(pick["fixture_id"])
            uuid.UUID(pick["source_prediction_id"])


if __name__ == "__main__":
    unittest.main()
