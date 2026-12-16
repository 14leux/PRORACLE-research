# Decision 0006: Odds in the ticket experiment: what they may and may not be used for

- **Status:** Accepted when merged together with the CONTRIBUTING and docstring wording below.
- **Date:** 2026-12-10

[Decision 0007](0007-market-paper-portfolios.md) extends item 1 for a separate opt-in paper study. The original experiment remains unchanged.

## Context

[CONTRIBUTING.md](../../CONTRIBUTING.md) says odds must not become prediction inputs, and the Telegram intake stores odds from the operator's own screenshots. The ticket experiment ([LONG_TICKET_EXPERIMENT.md](../LONG_TICKET_EXPERIMENT.md)) adds a second use: an entry that changes a few picks to the priced underdog, and a random comparison on the same legs. CONTRIBUTING requires a separately reviewed research design for any such use. This record is that review. The experiment itself is written down before any data exists.

## Decision

1. **Allowed uses of stored odds, and only these:**
   1. the existing rule that ranks disagreement between the model and the market (an experimental rule arm, `odds_disagreement`);
   2. identifying, for the **Underdogs** paper entry and its matched-random comparison, which team side of a fixture has the longer decimal price at the freeze time;
   3. scoring market benchmarks (for example "the market favourite") after results are known.
2. **Never allowed:** odds as an input to the rating model, to arm A, to arm C, to any prompt, to any probability, or to any prediction. The Underdogs entry ranks its candidate legs by the model's own frozen probability that the underdog wins; the price only decides which side is the underdog.
3. **Eligibility.** A leg needs all three valid decimal prices at freeze. Equal home and away prices, or a missing or invalid price, make that leg ineligible for the Underdogs entry. Nothing is imputed and no price is fetched later.
4. **Provenance.** The only known time for a price is when the upload was received. That time is stored with the frozen price. When the screenshot itself was taken is unknown, and reports say so.
5. **No claims.** The experiment compares paper entries against a random placement of the same number of changes. It makes no claim about betting profit, stakes or return.
6. **Retiring a rule** that uses odds (item 1) does not change items 2 to 5. This record lists every odds use so the policy stays accurate in either case.

## Trade-offs

Using prices to pick the underdog is a second place odds enter the repository's experiments. It is confined to a clearly named paper entry and its control, kept out of every prediction path, and visible in the schema and tests. The alternative, defining "underdog" by the model's own lowest probability, would not test what the experiment is for.

## Checks

`tests/test_experiment_wiring.py` fails if a prediction or rating module mentions a price, if the simulated ticket builder takes one, if arm A or arm C of a screenshot ticket changes when the prices change, or if the Draws entry changes when the prices are removed.

## Text changes made with this record

- CONTRIBUTING.md now points to this record instead of saying odds feed "one experimental arm only".
- The `proracle/ticket_mode.py` module docstring lists the same uses.
