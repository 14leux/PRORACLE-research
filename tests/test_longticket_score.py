"""Offline tests for scoring the frozen long-ticket entries (proracle/longticket_score.py, design lt-v1).

Synthetic data only. Written before the module: prize arithmetic, partial states, the exact matched-random control
(checked against direct subset enumeration, overlaps and empty pools included), settlement decisions and the exact
message strings.
"""

from __future__ import annotations

import itertools
import random
import unittest
from datetime import datetime, timedelta, timezone
from fractions import Fraction

from proracle import longticket as lt
from proracle import longticket_score as ls
from tests import test_longticket_freeze as base

OUT = {"H": "HOME_WIN", "D": "DRAW", "A": "AWAY_WIN"}
NOW = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)


def fx(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012d}"


def pick(i, a, new=None, *, in_set=False, underdog=None):
    new = new or a
    return ls.ScoredPick(position=i + 1, fixture_id=fx(i), pick=new, a_pick=a, changed=new != a, in_eligible_set=in_set, underdog_side=underdog)


def slate_from(a_picks, draws_changes=(), under_changes=(), *, draw_pool=None, under_pool=None, underdog=None):
    """n legs; A's picks; Draws changes the listed positions to DRAW, Underdogs sets them to the underdog side."""
    n = len(a_picks)
    underdog = underdog or {}
    draw_pool = set(range(n)) if draw_pool is None else set(draw_pool)
    under_pool = set(range(n)) if under_pool is None else set(under_pool)
    original = ls.EntryInput("ORIGINAL", tuple(pick(i, a) for i, a in enumerate(a_picks)), 0)
    d = tuple(pick(i, a, "DRAW" if i in draws_changes else a, in_set=i in draw_pool) for i, a in enumerate(a_picks))
    u = tuple(
        pick(i, a, underdog.get(i, "AWAY_WIN") if i in under_changes else a, in_set=i in under_pool, underdog=underdog.get(i, "AWAY_WIN"))
        for i, a in enumerate(a_picks)
    )
    return ls.SlateInput(
        n=n,
        original=original,
        draws=ls.EntryInput("DRAWS", d, len(draws_changes)),
        underdogs=ls.EntryInput("UNDERDOGS", u, len(under_changes)),
    )


def results_for(a_picks, wrong):
    """Outcomes where exactly the legs in `wrong` differ from A's pick (A's pick is never DRAW there; wrong = DRAW)."""
    return {fx(i): ("DRAW" if i in wrong else a) for i, a in enumerate(a_picks)}


class PrizeArithmetic(unittest.TestCase):
    def test_cutoff_is_four_wrong(self) -> None:
        self.assertEqual([ls.cutoff(n) for n in (10, 15, 20)], [6, 11, 16])

    def test_n10_five_hits_fails_six_qualifies_ten_is_perfect(self) -> None:
        self.assertEqual(ls.tier(10, 5), "ONE_SHORT")
        self.assertEqual(ls.tier(10, 6), "FOUR_WRONG")
        self.assertEqual(ls.tier(10, 10), "PERFECT")

    def test_n15_ten_fails_eleven_qualifies(self) -> None:
        self.assertEqual(ls.tier(15, 10), "ONE_SHORT")
        self.assertEqual(ls.tier(15, 11), "FOUR_WRONG")

    def test_all_five_miss_levels_are_distinct_at_every_size(self) -> None:
        for n in (10, 12, 15, 20):
            levels = [ls.tier(n, n - w) for w in range(0, 6)]
            self.assertEqual(levels, ["PERFECT", "ONE_WRONG", "TWO_WRONG", "THREE_WRONG", "FOUR_WRONG", "ONE_SHORT"], n)
            self.assertEqual(ls.tier(n, n - 6), "MISS")
            self.assertEqual([ls.qualifies(n, n - w) for w in range(0, 7)], [True] * 5 + [False] * 2)

    def test_original_only_one_alternative_both_alternatives_and_ties(self) -> None:
        a = ["HOME_WIN"] * 10
        # A has 6 hits (qualifies at N=10): informative = no, extra = no
        res = results_for(a, {0, 1, 2, 3})
        s = ls.score_slate(slate_from(a), res)
        self.assertEqual((s.hits["ORIGINAL"], s.portfolio_qualified, s.extra_qualification, s.informative), (6, True, False, False))  # D and U copy A here
        self.assertTrue(s.original_qualified)
        # A has 5 hits; Draws changes three wrong legs to DRAW (all right) -> 8 hits; Underdogs changes nothing
        res = results_for(a, {0, 1, 2, 3, 4})
        s = ls.score_slate(slate_from(a, draws_changes={0, 1, 2}), res)
        self.assertEqual((s.hits["ORIGINAL"], s.hits["DRAWS"], s.hits["UNDERDOGS"]), (5, 8, 5))
        self.assertTrue(s.portfolio_qualified and s.extra_qualification and s.informative)
        self.assertEqual(s.credit, {"DRAWS": Fraction(1), "UNDERDOGS": Fraction(0)})
        # both alternatives qualify the same slate: each 1/2, X still adds one (portfolio_qualified is one boolean)
        res = {fx(i): ("DRAW" if i in {0, 1, 2} else "HOME_WIN") for i in range(10)}
        res.update({fx(i): "AWAY_WIN" for i in (3, 4)})
        s = ls.score_slate(slate_from(a, draws_changes={0, 1, 2}, under_changes={3, 4}), res)
        self.assertEqual((s.hits["ORIGINAL"], s.hits["DRAWS"], s.hits["UNDERDOGS"]), (5, 8, 7))
        self.assertEqual(s.credit, {"DRAWS": Fraction(1, 2), "UNDERDOGS": Fraction(1, 2)})
        self.assertTrue(s.portfolio_qualified)
        # tied best entries keep a stable name order
        self.assertEqual(s.best_entry, "DRAWS")

    def test_five_wrong_is_one_short_and_not_a_qualification(self) -> None:
        a = ["HOME_WIN"] * 10
        s = ls.score_slate(slate_from(a), results_for(a, {0, 1, 2, 3, 4}))
        self.assertEqual((s.tiers["ORIGINAL"], s.shortfall, s.portfolio_qualified), ("ONE_SHORT", 1, False))
        a = ["HOME_WIN"] * 15
        s = ls.score_slate(slate_from(a), results_for(a, set(range(5))))
        self.assertEqual((s.tiers["ORIGINAL"], s.shortfall), ("ONE_SHORT", 1))  # 10 of 15: needs 11 -> one short
        self.assertEqual(ls.tier(15, 10), "ONE_SHORT")

    def test_informative_means_a_missed_by_at_most_three(self) -> None:
        a = ["HOME_WIN"] * 15  # T = 11
        flags = {}
        for wrong in range(0, 10):
            s = ls.score_slate(slate_from(a), results_for(a, set(range(wrong))))
            flags[wrong] = s.informative
        self.assertEqual(flags, {0: False, 1: False, 2: False, 3: False, 4: False, 5: True, 6: True, 7: True, 8: False, 9: False})


class PartialStates(unittest.TestCase):
    A = ["HOME_WIN"] * 10  # T = 6

    def test_alive_secured_and_out(self) -> None:
        full = results_for(self.A, set())
        alive = {k: v for k, v in full.items() if k != fx(9)}  # 9 hits, 1 unresolved
        s = ls.score_slate(slate_from(self.A), {k: v for k, v in list(full.items())[:5]})
        self.assertEqual(s.state, "ALIVE")
        self.assertEqual((s.resolved, s.unresolved), (5, 5))
        self.assertEqual(ls.score_slate(slate_from(self.A), alive).state, "SECURED")
        # 6 wrong of 9 resolved: best possible is 3 + 1 = 4 < 6
        out = results_for(self.A, set(range(6)))
        out.pop(fx(9))
        self.assertEqual(ls.score_slate(slate_from(self.A), out).state, "OUT")

    def test_the_boundaries_of_secured_and_out_are_inclusive_of_the_cutoff(self) -> None:
        # N=10, T=6. Exactly six correct with four unresolved: secured (the cutoff is reached).
        six = {fx(i): "HOME_WIN" for i in range(6)}
        self.assertEqual(ls.score_slate(slate_from(self.A), six).state, "SECURED")
        # Four correct, four wrong, two unresolved: 4 + 2 = 6 can still reach the cutoff, so not out of contention.
        edge = {fx(i): "HOME_WIN" for i in range(4)} | {fx(i): "AWAY_WIN" for i in range(4, 8)}
        self.assertEqual(ls.score_slate(slate_from(self.A), edge).state, "ALIVE")
        # One fewer correct: 3 + 2 = 5 < 6, out.
        gone = {fx(i): "HOME_WIN" for i in range(3)} | {fx(i): "AWAY_WIN" for i in range(3, 8)}
        self.assertEqual(ls.score_slate(slate_from(self.A), gone).state, "OUT")

    def test_equal_best_entries_resolve_to_draws_first(self) -> None:
        full = results_for(self.A, set(range(3)))
        self.assertEqual(ls.score_slate(slate_from(self.A), full).best_entry, "DRAWS")

    def test_partial_slate_is_never_scored_for_qualification(self) -> None:
        full = results_for(self.A, set(range(5)))
        partial = {k: v for k, v in full.items() if k != fx(9)}
        s = ls.score_slate(slate_from(self.A), partial)
        self.assertNotEqual(s.state, "FINAL")
        self.assertIsNone(s.p_random)
        self.assertIsNone(s.portfolio_qualified)

    def test_best_positioned_entry_needs(self) -> None:
        res = {fx(i): "HOME_WIN" for i in range(4)}
        s = ls.score_slate(slate_from(self.A), res)
        self.assertEqual(s.state, "ALIVE")
        self.assertEqual(s.needs, 2)  # 4 hits of 6 needed with 6 unresolved


class ControlMath(unittest.TestCase):
    @staticmethod
    def brute(slate: ls.SlateInput, outcomes) -> Fraction:
        n, t = slate.n, ls.cutoff(slate.n)
        a_hits = sum(p.pick == outcomes[p.fixture_id] for p in slate.original.picks)
        if a_hits >= t:
            return Fraction(1)

        def entry_p_miss(entry: ls.EntryInput, new_of) -> Fraction:
            pool = [p for p in entry.picks if p.in_eligible_set]
            k = entry.changes_made
            miss = total = 0
            for sub in itertools.combinations(pool, k):
                trial = {p.fixture_id: p.a_pick for p in slate.original.picks}
                for p in sub:
                    trial[p.fixture_id] = new_of(p)
                hits = sum(trial[f] == outcomes[f] for f in trial)
                total += 1
                miss += hits < t
            return Fraction(miss, total)

        pd = entry_p_miss(slate.draws, lambda p: "DRAW")
        pu = entry_p_miss(slate.underdogs, lambda p: p.underdog_side)
        return 1 - pd * pu

    def test_matches_direct_enumeration_on_random_small_pools_with_overlaps(self) -> None:
        rng = random.Random(20261210)
        for trial in range(300):
            n = rng.randint(10, 14)
            a = [rng.choice(["HOME_WIN", "AWAY_WIN", "DRAW"]) for _ in range(n)]
            underdog = {i: rng.choice(["HOME_WIN", "AWAY_WIN"]) for i in range(n)}
            draw_pool = set(rng.sample(range(n), rng.randint(0, min(n, 7))))
            under_pool = set(rng.sample(range(n), rng.randint(0, min(n, 7))))
            kd = min(3, len(draw_pool)) if rng.random() < 0.8 else rng.randint(0, min(3, len(draw_pool)))
            ku = min(3, len(under_pool)) if rng.random() < 0.8 else rng.randint(0, min(3, len(under_pool)))
            slate = slate_from(
                a,
                draws_changes=set(sorted(draw_pool)[:kd]),
                under_changes=set(sorted(under_pool)[:ku]),
                draw_pool=draw_pool,
                under_pool=under_pool,
                underdog=underdog,
            )
            outcomes = {fx(i): rng.choice(["HOME_WIN", "DRAW", "AWAY_WIN"]) for i in range(n)}
            got = ls.matched_random_probability(slate, outcomes)
            self.assertEqual(got, self.brute(slate, outcomes), (trial, n))

    def test_a_qualifies_gives_one_and_an_unreachable_cutoff_gives_zero(self) -> None:
        a = ["HOME_WIN"] * 10
        self.assertEqual(ls.matched_random_probability(slate_from(a), results_for(a, {0, 1})), 1)
        # A has 2 hits, T = 6, three changes can add at most 3 -> impossible
        self.assertEqual(ls.matched_random_probability(slate_from(a, draws_changes={0, 1, 2}, under_changes={3, 4, 5}), results_for(a, set(range(8)))), 0)

    def test_zero_edits_and_empty_pools_give_zero_when_a_missed(self) -> None:
        a = ["HOME_WIN"] * 10
        res = results_for(a, {0, 1, 2, 3, 4})
        self.assertEqual(ls.matched_random_probability(slate_from(a, draw_pool=set(), under_pool=set()), res), 0)

    def test_overlapping_changes_are_allowed_between_entries(self) -> None:
        a = ["HOME_WIN"] * 10
        res = results_for(a, {0, 1, 2, 3, 4})  # A has 5 hits, needs 1 more
        slate = slate_from(a, draws_changes={0, 1, 2}, under_changes={0, 1, 2}, draw_pool={0, 1, 2}, under_pool={0, 1, 2}, underdog={0: "DRAW", 1: "DRAW", 2: "DRAW"})
        self.assertEqual(ls.matched_random_probability(slate, res), 1)  # every change is a right DRAW

    def test_the_four_reference_slates_give_portfolio_one_of_four_original_none_and_0_2583(self) -> None:
        qualified = original = 0
        expectation = Fraction(0)
        expected_p = [Fraction(1, 20), Fraction(5, 24), Fraction(0), Fraction(0)]
        for index, (name, legs) in enumerate(base.SYNTHETIC.items(), start=1):
            freeze = lt.freeze_slate(base.make_source(legs, slate=index))
            assert freeze is not None
            slate = ls.slate_from_freeze(freeze)
            outcomes = {leg.fixture_id: base.PICK[legs[i][5]] for i, leg in enumerate(freeze.legs)}
            s = ls.score_slate(slate, outcomes)
            qualified += bool(s.portfolio_qualified)
            original += bool(s.original_qualified)
            expectation += s.p_random
            self.assertEqual(s.p_random, expected_p[index - 1], name)
        self.assertEqual((qualified, original), (1, 0))
        self.assertAlmostEqual(float(expectation), 0.2583, places=4)

    def test_blind_luck_is_binomial_with_p_one_third(self) -> None:
        n, t = 10, 6
        q = sum(Fraction(__import__("math").comb(n, k) * 2 ** (n - k), 3**n) for k in range(t, n + 1))
        self.assertEqual(ls.blind_luck_probability(n, 5), 1 - (1 - q) ** 2)
        self.assertEqual(ls.blind_luck_probability(n, 6), 1)


class Helped(unittest.TestCase):
    def test_changes_helped_hurt_and_no_effect(self) -> None:
        a = ["HOME_WIN"] * 10
        # leg 0 wrong->DRAW right (helped); leg 1 right->DRAW wrong (hurt); leg 2 wrong->DRAW wrong (no effect: result is AWAY)
        res = results_for(a, {0, 2})
        res[fx(0)] = "DRAW"
        res[fx(2)] = "AWAY_WIN"
        s = ls.score_slate(slate_from(a, draws_changes={0, 1, 2}), res)
        self.assertEqual(s.effects["DRAWS"], (1, 1, 1))


def leg(i, **kw):
    base_leg = dict(fixture_id=fx(i), kind="FINAL", outcome="HOME_WIN", result_id=f"r{i}", available_at=NOW - timedelta(hours=5), kickoff_at=NOW - timedelta(hours=9), status="FINAL")
    base_leg.update(kw)
    return ls.LegResult(**base_leg)


FROZEN = NOW - timedelta(days=3)
LAST_KICKOFF = NOW - timedelta(hours=9)


class Settlement(unittest.TestCase):
    def decide(self, legs, now=NOW, last=LAST_KICKOFF):
        return ls.settlement_decision(legs, frozen_at=FROZEN, last_printed_kickoff=last, now=now)

    def test_settles_when_every_leg_has_an_accepted_final_and_records_the_last_arrival(self) -> None:
        legs = [leg(i, available_at=NOW - timedelta(hours=10 - i)) for i in range(10)]
        d = self.decide(legs)
        self.assertEqual((d.status, d.reason), ("SETTLED", None))
        self.assertEqual(d.settled_at, NOW - timedelta(hours=1))
        self.assertEqual(len(d.result_key), 64)

    def test_a_late_last_result_keeps_the_slate_pending(self) -> None:
        legs = [leg(i) for i in range(9)] + [leg(9, kind="NONE", outcome=None, result_id=None, available_at=None, status=None)]
        d = self.decide(legs)
        self.assertEqual(d.status, "PENDING")
        self.assertEqual(d.pending, 1)

    def test_a_corrected_final_changes_the_key_but_it_is_the_same_slate(self) -> None:
        legs = [leg(i) for i in range(10)]
        first = self.decide(legs)
        fixed = list(legs)
        fixed[3] = leg(3, outcome="DRAW", result_id="r3b")
        second = self.decide(fixed)
        self.assertNotEqual(first.result_key, second.result_key)
        self.assertEqual(second.status, "SETTLED")
        self.assertEqual(self.decide(legs).result_key, first.result_key)  # repeat polling: same key

    def test_a_new_result_id_with_the_same_outcome_is_a_new_key(self) -> None:
        legs = [leg(i) for i in range(10)]
        again = list(legs)
        again[2] = leg(2, result_id="r2-second-version")
        self.assertNotEqual(self.decide(legs).result_key, self.decide(again).result_key)

    def test_a_kickoff_exactly_at_the_freeze_instant_is_excluded(self) -> None:
        legs = [leg(i) for i in range(9)] + [leg(9, kickoff_at=FROZEN)]
        self.assertEqual(self.decide(legs).status, "EXCLUDED")

    def test_the_key_does_not_depend_on_the_order_of_legs(self) -> None:
        legs = [leg(i) for i in range(10)]
        self.assertEqual(self.decide(legs).result_key, self.decide(list(reversed(legs))).result_key)

    def test_void_cancelled_and_moved_kickoff_are_excluded_for_good(self) -> None:
        for kind, status in (("NONFINAL", "CANCELLED"),):
            legs = [leg(i) for i in range(9)] + [leg(9, kind=kind, status=status, outcome=None, result_id="rx")]
            d = self.decide(legs)
            self.assertEqual(d.status, "EXCLUDED", status)
            self.assertIn(status.lower(), d.reason)
        moved = [leg(i) for i in range(9)] + [leg(9, kickoff_at=FROZEN - timedelta(minutes=1))]
        d = self.decide(moved)
        self.assertEqual(d.status, "EXCLUDED")
        self.assertIn("kickoff moved", d.reason)

    def test_postponed_waits_then_is_excluded_after_fourteen_days(self) -> None:
        legs = [leg(i) for i in range(9)] + [leg(9, kind="NONFINAL", status="POSTPONED", outcome=None, result_id="rx")]
        self.assertEqual(self.decide(legs).status, "PENDING")
        late = LAST_KICKOFF + timedelta(days=14, seconds=1)
        d = self.decide(legs, now=late)
        self.assertEqual((d.status, d.reason), ("EXCLUDED", "no full settlement 14 days after the last kickoff"))
        self.assertEqual(self.decide(legs, now=LAST_KICKOFF + timedelta(days=14)).status, "PENDING")

    def test_quarantined_result_is_pending_with_a_visible_reason(self) -> None:
        legs = [leg(i) for i in range(9)] + [leg(9, kind="QUARANTINED", outcome=None, status="FINAL", result_id="rq")]
        d = self.decide(legs)
        self.assertEqual(d.status, "PENDING")
        self.assertEqual(d.quarantined, 1)

    def test_a_settled_slate_that_loses_a_result_returns_to_pending(self) -> None:
        legs = [leg(i) for i in range(9)] + [leg(9, kind="NONE", outcome=None, result_id=None, available_at=None, status=None)]
        self.assertEqual(self.decide(legs).status, "PENDING")


def draws_8_dec():
    """The synthetic equivalent of 8 Dec: N = 15, T = 11, Original 5, Draws 8, Underdogs 6."""
    legs = base.SYNTHETIC["8 Dec"]
    freeze = lt.freeze_slate(base.make_source(legs, slate=4))
    assert freeze is not None
    outcomes = {leg_.fixture_id: base.PICK[legs[i][5]] for i, leg_ in enumerate(freeze.legs)}
    return ls.slate_from_freeze(freeze), outcomes


class Messages(unittest.TestCase):
    D = datetime(2030, 12, 8, 17, 0, tzinfo=timezone.utc)

    def test_missed_slate_message_is_exact(self) -> None:
        slate, outcomes = draws_8_dec()
        s = ls.score_slate(slate, outcomes)
        text = ls.slate_message(s, self.D, label="Historical replay")
        self.assertEqual(
            text,
            "8 Dec · 15 fixtures · Final · Historical replay\n"
            "3 picks short of the first prize tier. Needed 11/15. Best entry scored 8/15, with 7 wrong.\n"
            "Draws 8 · Underdogs 6 · Original 5.\n"
            "All 3 draw changes helped. Underdog changes: 1 helped, 0 hurt, 2 no effect. "
            "The original needed 6 correct changes to qualify, beyond the three this design allows.",
        )

    def test_qualifying_slate_leads_with_the_tier_then_detail(self) -> None:
        legs = base.SYNTHETIC["26 Nov"]
        freeze = lt.freeze_slate(base.make_source(legs, slate=1))
        assert freeze is not None
        outcomes = {leg_.fixture_id: base.PICK[legs[i][5]] for i, leg_ in enumerate(freeze.legs)}
        s = ls.score_slate(ls.slate_from_freeze(freeze), outcomes)
        lines = ls.slate_message(s, datetime(2030, 11, 26, 18, 0, tzinfo=timezone.utc)).split("\n")
        self.assertEqual(lines[0], "26 Nov · 10 fixtures · Final")
        self.assertEqual(lines[1], "First prize tier reached · 4 wrong")
        self.assertEqual(lines[2], "Draws 6 · Underdogs 3 · Original 5.")
        self.assertIn("Random placement would have qualified here 5.0% of the time.", lines)

    def test_higher_tiers_and_perfect(self) -> None:
        a = ["HOME_WIN"] * 10
        for wrong, expected in ((3, "Prize tier reached · 3 wrong"), (1, "Prize tier reached · 1 wrong"), (0, "Perfect ticket · 0 wrong")):
            s = ls.score_slate(slate_from(a), results_for(a, set(range(wrong))))
            self.assertEqual(ls.slate_message(s, self.D).split("\n")[1], expected, wrong)

    def test_one_short_wording_and_singular(self) -> None:
        a = ["HOME_WIN"] * 10
        s = ls.score_slate(slate_from(a), results_for(a, set(range(5))))
        self.assertIn("1 pick short of the first prize tier. Needed 6/10. Best entry scored 5/10, with 5 wrong.", ls.slate_message(s, self.D))

    def test_no_p_value_no_money_no_advice_and_short(self) -> None:
        slate, outcomes = draws_8_dec()
        text = ls.slate_message(ls.score_slate(slate, outcomes), self.D)
        self.assertLess(len(text), 500)
        for word in ("p-value", "stake", "profit", "bet ", "edge", "significant"):
            self.assertNotIn(word, text.lower())

    def test_excluded_message(self) -> None:
        text = ls.excluded_message(15, self.D, "a leg was cancelled")
        self.assertEqual(text, "8 Dec · 15 fixtures · Excluded\nNot counted: a leg was cancelled.")


if __name__ == "__main__":
    unittest.main()
