"""The bot's /record (TypeScript) and the result messages must score a card the same way: shared cases."""

import json
import unittest
from pathlib import Path

from proracle.jackpot_tickets import build

CASES = Path(__file__).resolve().parents[1] / "supabase" / "functions" / "telegram-intake" / "jackpot_record_cases.json"


class RecordParityTests(unittest.TestCase):
    def test_python_gives_the_picks_and_scores_the_bot_is_tested_against(self) -> None:
        for case in json.loads(CASES.read_text(encoding="utf-8")):
            for size in (13, 16, 17):
                ticket = build(case["odds"], size, 1)
                chosen = [i for i, covered in enumerate(ticket.covers) if covered]
                self.assertEqual(chosen, case["chosen"][str(size)], case["name"])
                right = sum(case["outcomes"][i] == ticket.picks(i) for i in chosen)
                self.assertEqual(right, case["right"][str(size)], case["name"])


if __name__ == "__main__":
    unittest.main()
