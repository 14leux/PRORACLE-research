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
