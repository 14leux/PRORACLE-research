import unittest
from datetime import datetime, timedelta, timezone

from proracle.partial_freeze import Row, FrozenFixture, prepare_partial, result_message, card_details
from proracle.partial_review import _message

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


def data(matched=17, n=30):
    positions = [1, 2, 4, 6, 7, 9, 11, 12, 13, 14, 15, 18, 20, 23, 25, 28, 30][:matched]
    rows = []
    for position in range(1, n + 1):
        ident = f"f{position}" if position in positions else None
        rows.append(Row(position, f"home{position}", f"away{position}", ident,
                        (2.0 + position / 100, 4.0, 6.0), NOW + timedelta(days=3), NOW))
    frozen = [FrozenFixture(f"f{p}", NOW + timedelta(days=3)) for p in positions]
    return rows, frozen, positions


def prepare(rows, frozen, count=30):
    return prepare_partial(rows=rows, original_count=count, frozen_fixtures=frozen,
                           intake_received=NOW, frozen_at=NOW + timedelta(seconds=1),
                           capture_at=NOW + timedelta(seconds=2), config_effective=NOW - timedelta(days=1),
                           rules={"D": 3, "U": 3, "R": 3})


class PartialCardTest(unittest.TestCase):
    def test_30_with_noncontiguous_17_fixtures_preserves_prices(self):
        rows, frozen, positions = data()
        card = prepare(rows, list(reversed(frozen)))
        self.assertEqual(card["original_count"], 30)
        self.assertEqual(card["original_positions"], positions)
        self.assertEqual(card["fixture_ids"], [f"f{p}" for p in positions])
        self.assertEqual(card["prices"], [[2.0 + p / 100, 4.0, 6.0] for p in positions])
        self.assertEqual(len(card["omitted"]), 13)
        self.assertEqual(len(card["portfolio"]["entries"]), 8)
        text = result_message(card, "H" * 17)
        self.assertIn("30 uploaded, 17 processed", text)
        self.assertIn("N-4 (on the 17 processed): need 13+ of 17 (max 4 wrong)", text)
        details = card_details(card, rows)
        self.assertIn("3. home3 v away3 — not included", details)
        self.assertIn("30. home30 v away30 — processing", details)
        self.assertEqual(len(details.splitlines()), 31)

    def test_final_message_cutoff_uses_selected_card(self):
        score = {"scores": {"Market": 11, "D": 13}, "best": 13, "control_scores": {"Market": 11, "D": 12},
                 "control_best": 12, "qualified": True, "hit90": False}
        text = _message({"status": "SETTLED", "score": score}, 17, "", 1, "id", "config", 30)
        self.assertIn("30 uploaded, 17 processed", text)
        self.assertIn("need 13+ of 17", text)
        self.assertIn("Result: Reached N-4", text)
        self.assertIn("Subset only. Not a result for the 30-match card.", text)

    def test_ten_rejected_eleven_processed(self):
        rows, frozen, _ = data(10)
        with self.assertRaisesRegex(ValueError, "only 10 eligible"):
            prepare(rows, frozen)
        rows, frozen, _ = data(11)
        self.assertEqual(len(prepare(rows, frozen)["fixture_ids"]), 11)

    def test_truncated_or_missing_source_rows_cannot_claim_full_card(self):
        rows, frozen, _ = data()
        with self.assertRaisesRegex(ValueError, "original card rows"):
            prepare(rows[:-1], frozen)

    def test_duplicate_fixture_cannot_be_matched_to_wrong_price(self):
        rows, frozen, _ = data()
        row = rows[0]
        rows[2] = Row(3, "x", "y", row.fixture_id, (2, 4, 6), row.printed_kickoff, NOW)
        card = prepare(rows, frozen)
        self.assertNotIn(1, card["original_positions"])
        self.assertNotIn(3, card["original_positions"])
        self.assertEqual(len(card["original_positions"]), 16)
        self.assertIn("duplicate fixture needs review", card_details(card, rows))

    def test_late_capture_does_not_backfill(self):
        rows, frozen, _ = data()
        with self.assertRaisesRegex(ValueError, "only 0 eligible"):
            prepare_partial(rows=rows, original_count=30, frozen_fixtures=frozen,
                            intake_received=NOW, frozen_at=NOW + timedelta(seconds=1),
                            capture_at=NOW + timedelta(days=4), config_effective=NOW - timedelta(days=1),
                            rules={"D": 3, "U": 3, "R": 3})


if __name__ == "__main__":
    unittest.main()
