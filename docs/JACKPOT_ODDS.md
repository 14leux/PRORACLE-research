# Jackpot card messages

Arithmetic on the prices printed on a 17-match card. It predicts nothing and adds no edge; most weeks the stake is lost.

## Rules used

SportPesa Mega Jackpot Pro, terms and conditions clause 5.3.4, read 2026-12-24: the 17, 16, 15, 14 and 13 match jackpots are each won only with every selected match right; at most 10 doubles and 5 triples (10 together); 99 per row. Lower scores earn bonuses of unpublished amounts. The terms list doubles for 14 to 17 match entries and do not mention 13; the app accepted doubles and triples on a 13 match ticket on 2026-12-24.

## Messages

| When | Message | Code |
|---|---|---|
| After a new 17-row priced upload | Jackpot check: each match's pick, and for 13, 16 and 17 the matches to leave out or double at 1, 8 and 128 rows | `jackpot_check.py`, `jackpot_tickets.py` |
| 3 hours after the last game (36 hours if results are missing) | Card result out of 13, 16 and 17 | `jackpot_run.py` |
| Monday 07:00 EAT, if a card finished last week | Weekly summary | `jackpot_run.py` |

A match the provider does not cover shows as unknown; it is never guessed, and that card does not count towards the card total. Only cards received before their first kickoff are scored. The result message needs migration `20261224120000_proracle_jackpot_messages.sql`; until it is applied the older reviews are still sent.

For these cards the older pick list, per-ticket review and study messages are not sent; the studies keep settling in the database. Other tickets are unchanged. The daily summary is no longer sent.

## Results the provider does not give

Order used for each match of a jackpot card: the provider's result, then a results screenshot, then a web search.
Found results are stored in `jackpot_found_results`, never in `results`, so they reach the card messages only.

- **On your computer:** `python -m proracle.jackpot_web list --env-file <file>` prints the pending matches as JSON.
  Search each, write `{"matches": [{"intake_id": "...", "position": 3, "pages": [{"url": "...", "home_score": 2,
  "away_score": 1}]}]}` to a file, then run `python -m proracle.jackpot_web record <that file> --env-file <file>`.
  Running `record` marks those cards as searched, so the job does not search them again.
- **In GitHub:** if nothing marked a card searched 12 hours after its last kickoff, the ticket review job searches once
  per card with the Claude API (needs the `ANTHROPIC_API_KEY` secret in the `production` environment; billed to it).
- **Acceptance:** two different sites report the same score and no page reports another one.
- **Screenshot:** send the finished results page to the bot with the caption `result`. At least three of its matches
  must fit one card read before kickoff. A later screenshot replaces a screenshot score that differs, and the reply
  lists what changed. A changed score does not by itself send a new result message.

The result message is sent on time with unknowns. One corrected message follows when the card is complete, an hour
after a screenshot, or 72 hours after the last kickoff if something new arrived.

Needs migration `20261225000000_proracle_jackpot_found_results.sql` and a redeploy of `telegram-intake`. Until the
migration is applied, nothing changes.

Replacing a score also needs migration `20261226000000_proracle_screenshot_score_correction.sql`, applied before the
redeploy. It allows updates to the score columns of screenshot rows only.
