"""Offline tests for the luck check (proracle/luck.py) and its use on slates and ticket reviews."""

from __future__ import annotations

import itertools
import unittest
from datetime import datetime, timezone
from math import comb

from proracle import luck as lk
from proracle import slate as sl
from proracle.rating import RATING_MODEL_NAME
from proracle.ticket import Candidate

H, D, A = "HOME_WIN", "DRAW", "AWAY_WIN"


def row(i, pick, outcome, a_pick=None, p=None):
    return lk.Row(f"f{i}", pick, a_pick if a_pick is not None else pick, outcome, p)


class GeneratorTests(unittest.TestCase):
    def test_the_generator_is_splitmix64_with_known_outputs(self) -> None:
        r = lk.Rng(0)
        self.assertEqual([r.next() for _ in range(3)], [0xE220A8397B1DCDAF, 0x6E789E6AA1B965F4, 0x06C45D188009454F])

    def test_the_fixed_seed_gives_fixed_first_outputs(self) -> None:
        r = lk.Rng(lk.SEED)
        self.assertEqual([r.next() for _ in range(2)], [14923685392124320195, 13194210412921193962])

    def test_below_stays_in_range(self) -> None:
        r = lk.Rng(5)
        self.assertTrue(all(0 <= r.below(7) < 7 for _ in range(500)))


class ShuffleTests(unittest.TestCase):
    PICKS = [H] * 5 + [D] * 3 + [A] * 2
    OUTS = [H, D, A, H, H, D, H, A, D, H]

    def test_a_small_shuffle_has_pinned_numbers(self) -> None:
        s = lk.shuffle_test(self.PICKS, self.OUTS, shuffles=1000, seed=7)
        self.assertEqual(s.actual, 4)
        self.assertAlmostEqual(s.expected, 3.758)
        self.assertAlmostEqual(s.share_at_least, 0.5624375624375625)
        self.assertAlmostEqual(s.share_at_most, 0.7152847152847153)

    def test_the_shuffle_matches_the_exact_permutation_distribution_on_a_small_case(self) -> None:
        picks, outs = [H, H, D, A, H], [H, D, D, H, A]
        counts: dict[int, int] = {}
        for perm in itertools.permutations(range(5)):
            hits = sum(picks[i] == outs[perm[i]] for i in range(5))
            counts[hits] = counts.get(hits, 0) + 1
        total = sum(counts.values())
        exact_mean = sum(k * v for k, v in counts.items()) / total
        exact_ge = sum(v for k, v in counts.items() if k >= 2) / total
        s = lk.shuffle_test(picks, outs, shuffles=20000, seed=11)
        self.assertEqual(s.actual, 2)
        self.assertAlmostEqual(s.expected, exact_mean, delta=0.03)
        self.assertAlmostEqual(s.share_at_least, exact_ge, delta=0.02)

    def test_the_same_seed_repeats_exactly_and_another_seed_differs(self) -> None:
        a = lk.shuffle_test(self.PICKS, self.OUTS, shuffles=300, seed=1)
        self.assertEqual(a, lk.shuffle_test(self.PICKS, self.OUTS, shuffles=300, seed=1))
        self.assertNotEqual(a, lk.shuffle_test(self.PICKS, self.OUTS, shuffles=300, seed=2))

    def test_picks_that_follow_the_results_beat_almost_every_shuffle(self) -> None:
        outs = [H, D, A, H, A, D, H, A, D, H] * 4
        s = lk.shuffle_test(list(outs), outs, shuffles=500, seed=3)
        self.assertEqual(s.actual, 40)
        self.assertAlmostEqual(s.share_at_least, 1 / 501)

    def test_a_pick_set_with_one_kind_of_pick_cannot_beat_a_shuffle(self) -> None:
        s = lk.shuffle_test([H] * 20, [H, D, A, H] * 5, shuffles=200, seed=3)
        self.assertEqual((s.actual, s.expected, s.share_at_least, s.share_at_most), (10, 10.0, 1.0, 1.0))

    def test_the_default_number_of_shuffles_is_ten_thousand(self) -> None:
        self.assertEqual(lk.SHUFFLES, 10_000)


class BandAndSignTests(unittest.TestCase):
    def test_poisson_binomial_matches_brute_force(self) -> None:
        probs = [0.2, 0.5, 0.7, 0.9]
        brute = [0.0] * 5
        for combo in itertools.product([0, 1], repeat=4):
            mass = 1.0
            for bit, p in zip(combo, probs):
                mass *= p if bit else 1 - p
            brute[sum(combo)] += mass
        for got, want in zip(lk.poisson_binomial(probs), brute):
            self.assertAlmostEqual(got, want)

    def test_the_band_of_ten_fair_coins_is_two_to_eight(self) -> None:
        rows = [row(i, H, H if i < 5 else D, p=0.5) for i in range(10)]
        b = lk.luck_band(rows)
        self.assertEqual((b.hits, b.rows, b.low, b.high), (5, 10, 2, 8))
        self.assertAlmostEqual(b.expected, 5.0)

    def test_rows_without_a_probability_are_left_out_of_the_band_and_its_hits(self) -> None:
        rows = [row(1, H, H, p=0.5), row(2, H, H), row(3, H, D, p=0.5)]
        b = lk.luck_band(rows)
        self.assertEqual((b.hits, b.rows), (1, 2))
        self.assertIsNone(lk.luck_band([row(1, H, H)]))

    def test_the_sign_test_is_exact(self) -> None:
        self.assertAlmostEqual(lk.sign_test(8, 3), 2 * sum(comb(11, k) for k in range(4)) / 2**11)
        self.assertEqual(lk.sign_test(5, 5), 1.0)
        self.assertEqual(lk.sign_test(0, 0), 1.0)
        self.assertAlmostEqual(lk.sign_test(0, 10), 2 / 2**10)


class RowsTests(unittest.TestCase):
    def pick(self, fid, arm, version, pick, pred=None):
        return {"fixture_id": fid, "arm": arm, "arm_version": version, "pick": pick, "source_prediction_id": pred}

    def test_a_fixture_on_two_tickets_counts_once_per_arm_and_the_first_pick_stays(self) -> None:
        picks = [
            self.pick("f1", "A", "rating-v1", H, "p1"), self.pick("f1", "A", "rating-v1", D, "p9"),
            self.pick("f1", "C", "draw-score-v1", D), self.pick("f1", "C", "draw-score-v1", D),
        ]
        rows = lk.build_rows(picks, {"f1": H}, {"p1": (0.5, 0.3, 0.2), "p9": (0.1, 0.8, 0.1)})
        self.assertEqual([len(rows["A"]), len(rows["C"])], [1, 1])
        self.assertEqual((rows["A"][0].pick, rows["A"][0].probability), (H, 0.5))

    def test_an_unsettled_fixture_is_left_out(self) -> None:
        rows = lk.build_rows([self.pick("f1", "A", "rating-v1", H, "p1")], {}, {"p1": (0.5, 0.3, 0.2)})
        self.assertEqual(rows, {})

    def test_a_rule_arm_is_labelled_and_takes_its_pick_probability_from_the_model_prediction(self) -> None:
        picks = [self.pick("f1", "A", "rating-v1", H, "p1"), self.pick("f1", "B", "rule-v3", A)]
        rows = lk.build_rows(picks, {"f1": A}, {"p1": (0.5, 0.3, 0.2)})
        self.assertEqual(list(rows), ["A", "B3"])
        self.assertEqual((rows["B3"][0].pick, rows["B3"][0].a_pick, rows["B3"][0].probability), (A, H, 0.2))

    def test_without_a_stored_prediction_the_probability_is_unknown_not_guessed(self) -> None:
        rows = lk.build_rows([self.pick("f1", "A", "rating-v1", H, "missing")], {"f1": H}, {})
        self.assertIsNone(rows["A"][0].probability)

    def test_arms_come_out_in_order(self) -> None:
        picks = [self.pick("f1", "C", "draw-score-v1", D), self.pick("f1", "B", "rule-v10", H), self.pick("f1", "B", "rule-v2", H), self.pick("f1", "A", "rating-v1", H)]
        self.assertEqual(list(lk.build_rows(picks, {"f1": H}, {})), ["A", "B2", "B10", "C"])


class WordsTests(unittest.TestCase):
    def aligned(self, n):
        outs = [H, D, A] * (n // 3 + 1)
        return [row(i, outs[i], outs[i], p=0.4) for i in range(n)]

    def test_below_the_minimum_the_verdict_is_too_early_to_tell(self) -> None:
        line = lk.arm_line("A", self.aligned(29))
        self.assertIn("Too early to tell (needs 30 settled picks)", line)
        self.assertNotIn("Better than chance", line)

    def test_picks_that_follow_the_results_are_better_than_chance(self) -> None:
        line = lk.arm_line("A", self.aligned(60))
        self.assertIn("Better than chance.", line)
        self.assertIn("above the band", line)
        self.assertIn("Model pick (A): 60 of 60.", line)

    def test_picks_that_miss_every_time_are_worse_than_chance(self) -> None:
        outs = [H, D, A] * 20
        rows = [row(i, [D, A, H][i % 3], outs[i], p=0.4) for i in range(60)]
        line = lk.arm_line("A", rows)
        self.assertIn("Worse than chance.", line)
        self.assertIn("below the band", line)

    def test_a_pick_set_with_one_kind_of_pick_is_not_distinguishable(self) -> None:
        outs = ([H, D, A] * 20)
        rows = [row(i, H, outs[i], p=0.4) for i in range(60)]
        self.assertIn("Not distinguishable from chance.", lk.arm_line("A", rows))

    def test_a_single_pick_is_not_shuffled(self) -> None:
        self.assertIn("Too few picks to shuffle.", lk.arm_line("A", [row(1, H, H)]))

    def test_the_paired_check_needs_twenty_differing_picks_before_a_verdict(self) -> None:
        rows = [row(i, D, D, a_pick=H) for i in range(19)]
        text = lk.rule_line("B3", rows)
        self.assertIn("Rule 3 (B3) differs from the model pick on 19: it was right on 19, the model pick on 0, neither on 0.", text)
        self.assertIn("Too early to tell (needs 20 such picks).", text)

    def test_the_paired_check_names_ahead_behind_and_no_difference(self) -> None:
        ahead = [row(i, D, D, a_pick=H) for i in range(25)]
        behind = [row(i, D, H, a_pick=H) for i in range(25)]
        even = [row(i, D, D if i % 2 else H, a_pick=H) for i in range(24)]
        self.assertIn("ahead of the model pick", lk.rule_line("B3", ahead))
        self.assertIn("behind the model pick", lk.rule_line("B3", behind))
        self.assertIn("no difference we can see", lk.rule_line("B3", even))

    def test_the_paired_check_ignores_fixtures_where_the_pick_equals_the_model_pick(self) -> None:
        rows = [row(i, H, H, a_pick=H) for i in range(30)]
        self.assertIsNone(lk.rule_line("C", rows))

    def test_the_ticket_block_has_this_ticket_everything_together_the_paired_check_and_the_chance_note(self) -> None:
        this = {"A": self.aligned(8)}
        pooled = {"A": self.aligned(40), "B3": [row(i, D, D, a_pick=H) for i in range(5)]}
        text = "\n".join(lk.luck_lines(this, pooled))
        self.assertIn("Luck check (is this better than chance?):", text)
        self.assertIn("All tickets together (each fixture once per arm, up to 40 fixtures):", text)
        self.assertIn("Against the model pick, only where the pick differs:", text)
        self.assertIn("3 checks above; about 1 in 20 look good or bad by luck alone.", text)

    def test_an_unreadable_pool_is_said_so_and_this_ticket_is_still_checked(self) -> None:
        text = "\n".join(lk.luck_lines({"A": self.aligned(8)}, None))
        self.assertIn("All tickets together: not available this time.", text)
        self.assertIn("Model pick (A): 8 of 8.", text)

    def test_the_wording_never_gives_stakes_profit_or_advice(self) -> None:
        text = "\n".join(lk.luck_lines({"A": self.aligned(40)}, {"A": self.aligned(60), "B3": [row(i, D, D, a_pick=H) for i in range(30)]})).lower()
        for word in ("stake", "profit", "bankroll", "you should bet", "guaranteed", "working", "dropping"):
            self.assertNotIn(word, text)


def cand(fid, probs):
    return Candidate(fid, "L1", datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc), f"p-{fid}", RATING_MODEL_NAME, *probs)


class SlateTests(unittest.TestCase):
    def test_slate_rows_take_the_pickers_own_probability_and_settled_fixtures_only(self) -> None:
        fixtures = [sl.SlateFixture("f1", (2.0, 3.4, 3.8)), sl.SlateFixture("f2", None), sl.SlateFixture("f3", None)]
        # on f1 the model leans away (0.5) while the market favourite is the home side
        candidates = {"f1": cand("f1", (0.2, 0.3, 0.5)), "f2": cand("f2", (0.2, 0.3, 0.5)), "f3": cand("f3", (0.4, 0.3, 0.3))}
        model, market = sl.luck_rows(fixtures, candidates, {"f1": H, "f2": D})  # f3 is unsettled
        self.assertEqual([(r.fixture_id, r.pick, r.outcome, r.probability) for r in model], [("f1", A, H, 0.5), ("f2", A, D, 0.5)])
        self.assertEqual([r.fixture_id for r in market], ["f1"])  # prices were printed on f1 only
        self.assertEqual((market[0].pick, market[0].a_pick), (H, A))
        self.assertAlmostEqual(market[0].probability, lk_devig_home())

    def test_the_slate_lines_say_what_is_missing_and_end_with_the_chance_note(self) -> None:
        empty = "\n".join(lk.slate_lines([], []))
        self.assertIn("Model pick: no settled slate fixture yet.", empty)
        self.assertIn("0 checks above", empty)
        some = "\n".join(lk.slate_lines([row(i, H, H, p=0.5) for i in range(40)], [row(i, H, D, p=0.5) for i in range(40)]))
        self.assertIn("Luck check on slates (each fixture once):", some)
        self.assertIn("Model pick: 40 of 40.", some)
        self.assertIn("Market favourite (all three prices printed): 0 of 40.", some)
        self.assertIn("2 checks above", some)

    def test_checking_stored_slates_reads_each_thing_once_and_returns_the_score_and_the_lines(self) -> None:
        class Store:
            calls: list[str] = []

            def slate_reads(self):
                self.calls.append("rows")
                return [{"matched_fixture_id": "f1", "home_odds": 2.0, "draw_odds": 3.4, "away_odds": 3.8}]

            def earliest_predictions_any_status(self, ids, model):
                self.calls.append("predictions")
                return {"f1": cand("f1", (0.6, 0.2, 0.2))}

            def current_outcomes(self, ids):
                self.calls.append("results")
                return {"f1": H}

        store = Store()
        score, lines = sl.check_stored_slates(store)
        self.assertEqual(store.calls, ["rows", "predictions", "results"])
        self.assertEqual((score.settled, score.model_hits), (1, 1))
        self.assertIn("Model pick: 1 of 1.", "\n".join(lines))

    def test_no_stored_slate_gives_an_empty_check_not_an_error(self) -> None:
        class Store:
            def slate_reads(self):
                return []

        score, lines = sl.check_stored_slates(Store())
        self.assertEqual(score.fixtures, 0)
        self.assertIn("no settled slate fixture yet", "\n".join(lines))


def lk_devig_home():
    from proracle.ticket import devig

    return devig((2.0, 3.4, 3.8))[0]


if __name__ == "__main__":
    unittest.main()
