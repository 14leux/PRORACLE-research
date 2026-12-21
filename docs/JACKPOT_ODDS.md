# Jackpot card odds

`proracle/jackpot_odds.py` works out how likely each result is on a 17-match jackpot card, from the prices printed on the card. It is arithmetic only: it predicts nothing and adds no edge.

## What it does

1. Turns each match's three prices into home, draw and away chances, with the bookmaker's margin removed.
2. Places up to 7 doubles where a second pick adds the most (the match with the biggest second-best chance relative to the best).
3. Returns the chance of exactly `k` matches right, and at least `k`, on the best line, plus the number of lines and the cost.

```python
from proracle.jackpot_odds import plan, one_in

p = plan(card, doubles=7)         # card: 17 rows of [home, draw, away] prices
p.lines, p.cost                   # 128, 12672 (at 99 per line)
one_in(p.exactly(17))             # all 17 right
one_in(p.at_least(13))            # 13 or more right
```

## Rules it assumes

SportPesa Mega Jackpot Pro as read from the site on 2026-12-21: 17 matches, at most 7 doubles, no triples, 99 per line. Prize amounts for 12 to 16 right are not published there, so `expected_return` takes a payout table from the caller. Prizes shared between winners are not modelled.

## Limits

The chances are only as good as the prices. Slates full of clear favourites are many times better than balanced ones, but most weeks the stake is still lost. Nothing here changes that.

## The card check message

`proracle/jackpot_report.py` turns a card into one Telegram message: it lists every price it was given (so a misread can be caught first), says whether the slate is stronger, weaker or about typical against the six real cards checked so far, and shows cost and chances for 1, 8, 32 and 128 lines (or only what a stated budget pays for). It never tells anyone to play, leaves out prize amounts it does not know, and says most weeks the stake is lost.

## Wiring and the track record

When the ticket step stores a **new** ticket (`python -m proracle.ticket_mode`), it also sends the card check if the read has exactly 17 rows and all three prices on every row. Nothing else is needed: no caption word, no migration, no function redeploy, no workflow change. A re-run of the same upload sends nothing, a read with any other row count gets no check, and a failure in the check never stops the freeze.

Under the check, a **track record** from earlier cards of the same shape (17 priced rows, every match matched and with a final result; a card sent twice counts once; the current card is left out) compares what the prices expected with what happened: matches right per card on the favourites-only line and on the 7-double line, and how many cards reached 13 or more right against how many the prices expected. Under 10 settled cards it says too early to tell. The history is recomputed from the stored prices and results each time, so no new table is needed.

Any 17-row priced upload is treated as a jackpot card, so a 17-match ticket that is not the jackpot gets the check too. It is read-only text and harmless, but the label is a guess from the shape.
