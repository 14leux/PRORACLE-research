"""Web search backup, the found results and the one corrected message."""
import unittest
from datetime import timedelta

from proracle import jackpot_run as run
from proracle import jackpot_web as web
from tests.test_jackpot_check import records
from tests.test_jackpot_run import SAT, Store, all_home


class FoundStore(Store):
    def __init__(self, reads, results):
        super().__init__(reads, results)
        self.found, self.result_log, self.clock = [], [], SAT

    def jackpot_found_results(self):
        return list(self.found)

    def record_jackpot_found(self, row):
        key = (row["intake_id"], row["position"], row["source"])
        if any((r["intake_id"], r["position"], r["source"]) == key for r in self.found):
            return False
        self.found.append(dict(row, recorded_at=self.clock.isoformat()))
        return True

    def jackpot_result_log(self):
        return list(self.result_log)

    def record_jackpot_log(self, intake_id, state, outcomes=None):
        if any(r["intake_id"] == intake_id and r["state"] == state for r in self.result_log):
            return False
        self.result_log.append({"intake_id": intake_id, "state": state, "outcomes": outcomes})
        return True


def card_store(unfollowed=(3, 8)):
    """A card whose matches at the given numbers have no fixture; every other one is a home win."""
    rows = records()
    for row in rows:
        if int(row["position"]) in unfollowed:
            row["matched_fixture_id"] = None
    return FoundStore({"a": (SAT - timedelta(days=2), rows)}, all_home())


def page(site, home=2, away=1):
    return {"url": f"https://{site}/match", "home_score": home, "away_score": away}


def send(store, now):
    out = []
    summary = run.run_results(store, now=now, send=out.append, dry_run=False, sleep=lambda s: None)
    return summary, out


def waiting(store, now=SAT + timedelta(hours=4)):
    return [m for _, matches in web.pending(store, now) for m in matches]


def record(store, position, *pages, allowed=None):
    findings = {"matches": [{"intake_id": "a", "position": position, "pages": list(pages)}]}
    return web.record(store, findings, waiting(store), allowed)


class AgreementTests(unittest.TestCase):
    def test_two_sites_agreeing_are_accepted_and_marked_web(self):
        store = card_store()
        self.assertEqual(record(store, 3, page("one.com"), page("two.org"))["web_accepted"], 1)
        row = store.found[0]
        self.assertEqual((row["source"], row["outcome"], len(row["pages"])), ("web", "HOME_WIN", 2))

    def test_one_page_only_is_rejected_even_twice_from_one_site(self):
        store = card_store()
        self.assertEqual(record(store, 3, page("one.com"))["web_rejected"], 1)
        self.assertEqual(record(store, 3, page("www.one.com"), page("m.one.com"))["web_rejected"], 1)
        self.assertEqual(store.found, [])

    def test_pages_that_disagree_are_rejected(self):
        store = card_store()
        self.assertEqual(record(store, 3, page("one.com"), page("two.com"), page("x.com", 1, 1))["web_rejected"], 1)
        self.assertEqual(store.found, [])

    def test_a_followed_match_cannot_be_recorded(self):
        store = card_store()
        self.assertEqual(record(store, 4, page("one.com"), page("two.com")), {"web_accepted": 0, "web_rejected": 0})

    def test_a_page_the_search_did_not_return_is_ignored(self):
        store = card_store()
        pages = (page("one.com"), page("made-up.com"))
        self.assertEqual(record(store, 3, *pages, allowed={pages[0]["url"]})["web_rejected"], 1)


class JobTests(unittest.TestCase):
    def post(self, calls):
        def reply(body, key):
            calls.append(body)
            urls = ["https://one.com/match", "https://two.com/match"]
            return {"stop_reason": "tool_use", "content": [
                {"type": "web_search_tool_result", "content": [{"type": "web_search_result", "url": u} for u in urls]},
                {"type": "tool_use", "name": "report_scores", "input": {"matches": [
                    {"intake_id": "a", "position": 3, "pages": [page("one.com"), page("two.com")]}]}}]}
        return reply

    def test_searches_once_and_only_when_the_computer_has_not(self):
        calls = []
        store = card_store()
        self.assertEqual(web.fallback(store, SAT + timedelta(hours=11), "k", self.post(calls))["web_cards"], 0)
        self.assertEqual(web.fallback(store, SAT + timedelta(hours=13), "k", self.post(calls))["web_accepted"], 1)
        web.fallback(store, SAT + timedelta(hours=14), "k", self.post(calls))
        self.assertEqual(len(calls), 1)
        local = card_store()
        local.record_jackpot_log("a", "SEARCHED_LOCAL")
        web.fallback(local, SAT + timedelta(hours=13), "k", self.post(calls))
        self.assertEqual(len(calls), 1)


class CorrectionTests(unittest.TestCase):
    def test_sent_on_time_with_unknowns_then_corrected_once(self):
        store = card_store()
        summary, out = send(store, SAT + timedelta(hours=4))
        self.assertEqual(summary["jackpot_sent"], 1)
        self.assertIn("(15 of 17 results known)", out[0])
        record(store, 3, page("one.com"), page("two.com"))
        self.assertEqual(send(store, SAT + timedelta(hours=5))[1], [])  # match 8 may still arrive
        record(store, 8, page("one.com"), page("two.com"))
        summary, out = send(store, SAT + timedelta(hours=6))
        self.assertEqual(summary["jackpot_corrected"], 1)
        self.assertTrue(out[0].startswith("Corrected jackpot result"))
        self.assertIn("(17 of 17 results known)", out[0])
        self.assertIn("Found by web search (two agreeing pages): matches 3, 8", out[0])
        self.assertEqual(send(store, SAT + timedelta(hours=90))[1], [])

    def test_a_part_answer_is_corrected_after_three_days(self):
        store = card_store()
        send(store, SAT + timedelta(hours=4))
        record(store, 3, page("one.com"), page("two.com"))
        self.assertEqual(len(send(store, SAT + timedelta(hours=73))[1]), 1)

    def test_a_screenshot_result_is_sent_an_hour_later_and_beats_the_web(self):
        store = card_store()
        send(store, SAT + timedelta(hours=4))
        record(store, 3, page("one.com"), page("two.com"))
        store.clock = SAT + timedelta(hours=20)
        store.record_jackpot_found({"intake_id": "a", "position": 3, "source": "screenshot", "outcome": "DRAW"})
        self.assertEqual(send(store, store.clock + timedelta(minutes=30))[1], [])
        out = send(store, store.clock + timedelta(hours=2))[1]
        self.assertIn("Read from your results screenshot: matches 3", out[0])
        self.assertNotIn("Found by web search", out[0])

    def test_nothing_new_means_no_correction(self):
        store = card_store()
        send(store, SAT + timedelta(hours=4))
        self.assertEqual(send(store, SAT + timedelta(hours=100))[1], [])


if __name__ == "__main__":
    unittest.main()
