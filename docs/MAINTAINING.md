# Maintaining PRORACLE

This page is for maintainers. It records who reviews what, what CI may and may not do, how production is kept out of this repository, and the repository settings to apply and verify when the project is published. The settings were applied when the repository was published; the checklist below records what is verified and what is still open.

## Ownership

The maintainer owns the repository and is the default code owner (`.github/CODEOWNERS`). Changes that can affect trust, evaluation or claims have named owners in that file. CODEOWNERS review is advisory until branch rules require it.

## Review rules

| Change | Required before merge |
|---|---|
| Anything under `.github/` (workflows, templates, CODEOWNERS, dependabot) | Maintainer review. A workflow change is read line by line for triggers, permissions, secrets and pinned actions |
| New dependency, or a change to `tests/test_stdlib_only.py` | Written reason, licence check and dependency notice in the same pull request |
| Database migration under `supabase/` | Maintainer review and a run of the blank-database verifier; grants and row-level security re-checked |
| Prediction contract or evaluator change (`proracle/contracts.py`, `evaluate.py`, `retrospective.py`) | Maintainer review; tests prove temporal-leakage checks still fail when the guard is removed |
| Model or prompt change | A new versioned file (never overwrite a released prompt); comparison with a fixed baseline on a frozen cohort that tuning could not see; sample size and intervals; regressions listed |
| Any claim about accuracy, calibration or return | Evidence and limits in the same pull request, and a row in the maintainer's rights ledger for any new figure. Synthetic results demonstrate tooling only |
| Wording that implies profit, a winning strategy or a guarantee is not accepted | The release gate's claims guard runs on every candidate commit, and a reviewer checks the same |

## What CI may do

`.github/workflows/ci.yml` runs on `pull_request` and on pushes to `main`, with a read-only token and no secrets. It runs the offline tests on two Python versions, a compile check, the synthetic demo, and a Gitleaks scan with a pinned, checksum-verified binary.

Rules for any workflow in this repository:

- Triggers are only `pull_request`, `push` and, if ever needed, `schedule` or `workflow_dispatch`. Never `pull_request_target` or `workflow_run`, which can run untrusted code with trusted context.
- `permissions` is declared at the top and grants nothing beyond `contents: read` unless a maintainer has recorded why.
- `ci.yml` never references `secrets.*` or `environment:`. Only `runtime.yml` may, through the `production` environment described below. No self-hosted runners and no deployment steps anywhere.
- Every third-party action is pinned to a full commit SHA, with the version in a comment. Dependabot proposes updates; read the diff before merging.
- Expressions that come from the event (titles, branch names, bodies) are never interpolated into `run:` scripts.
- Every job has a timeout, and the workflow cancels superseded runs.

`tests/test_workflows.py` enforces these rules statically (triggers, SHA pins, read-only permissions, timeouts, secrets only in `runtime.yml`, no event values in `run:` scripts).

## The production runtime and its secrets

Decision (2026-10-18, supersedes the earlier private-runtime design): the scheduled production run lives in `.github/workflows/runtime.yml` so it uses public-repository Actions minutes. This is safe only because of these limits, which together keep a hostile pull request away from every secret:

- **Restricted credential.** The database secret is the token of the `proracle_runtime` Postgres role (see [RESTRICTED_ROLE.md](RESTRICTED_ROLE.md)): no access outside the `proracle` schema, no row-level-security bypass, append-only on the history tables. A service-role key is never stored here.
- **Environment gate.** Secrets are `production` environment secrets, and that environment accepts deployments from `main` only. A branch, a fork or a pull request cannot start a job that receives them.
- **Triggers.** `runtime.yml` has only `workflow_dispatch` and `schedule`. A scheduled run always uses the default branch.
- **One merger.** The only way to change what runs with the secrets is a merge to `main`, which needs a pull request with passing CI. Review `runtime.yml` and anything it imports as security-sensitive code.
- **Public logs.** Logs carry fixed codes and counts only. They do reveal run timing and aggregate counts.
- **Rotation.** The role token is revocable instantly (`revoke proracle_runtime from authenticator;`) without touching the project's signing secret. Rotate it before it expires and after any suspected exposure.

Required `production` environment secrets: `SUPABASE_URL`, `PRORACLE_RUNTIME_JWT` (the role token, passed to the code as `SUPABASE_SERVICE_KEY`), `SUPABASE_API_KEY` (the publishable key), `BSD_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.

Failures produce explicit failure records and never a partial prediction. A failed run sends a Telegram failure notice.

## Budget and concurrency controls

- CI: 10-minute job timeouts, superseded runs cancelled, two Python versions only.
- Production: a single concurrent run, a documented schedule, a cost cap per run, and a monthly budget alert on every paid account.
- The scheduled jobs are `runtime.yml` (one concurrent run, a 30-minute timeout) and `ticket_review.yml` (every 30 minutes, a 10-minute timeout, one run at a time, counts-only logs), both on public-repository minutes.

## Repository settings checklist (apply and verify at publication)

Applied on 2026-10-17, when the repository was published. Read each setting back from the repository's Settings page or API after any change; one item remains open, below.

- [x] Default branch protection (applied 2026-10-17 as a repository ruleset, no bypass actors): a pull request is required, the `tests (Python 3.11)`, `tests (Python 3.13)` and `secret scan` checks must pass, force pushes and deletion are blocked. No independent approval is required, so a merged pull request is not independent review.
- [x] Code-owner review: deliberately not required. GitHub does not let an author approve their own pull request, and this is a single-maintainer project; `.github/CODEOWNERS` still requests the owner as reviewer.
- [x] Actions (applied 2026-10-17): default workflow token read-only, Actions cannot approve pull requests, only GitHub-owned actions are allowed, and full-SHA pinning is required.
- [x] Fork pull requests: approval is required to run workflows from all outside contributors (applied 2026-10-17).
- [x] Secret scanning and push protection are on (applied 2026-10-17).
- [x] Private vulnerability reporting is on (applied 2026-10-17), as a second route beside the address in `SECURITY.md`.
- [x] Dependabot alerts and security updates are on, and `.github/dependabot.yml` keeps the pinned actions current.
- [x] Anonymous view verified 2026-10-17: Apache-2.0 shown, default branch `main`, a single root commit with no inherited history, no private identifiers.
- [ ] Open a test pull request from a fork with no secrets and confirm the workflow runs with a read-only token and sees no secrets. Not done: the maintainer has one GitHub account, so this needs a second account or a first outside contributor.

## Releases

Tag a release only from a commit on `main` that passed CI and that the maintainer has reviewed. The production runtime runs the default branch; review every change to `runtime.yml` and the modules it runs as security-sensitive.

## A result that looks available before kickoff

If a fixture's kickoff is moved later after its result was stored (the source changed the date), that result looks as if it was known before the match. No result row is ever dropped and no correction link is ever changed. For each fixture the current result is the one version nothing supersedes, and it counts only if it became available at or after kickoff. If the current version looks available before kickoff, that fixture has no current result: it is counted (`quarantined_result_fixtures` on the store, printed in the run summary) and never replaced by an older version, because that would be a guess. A correction that is itself valid replaces an earlier row that looks early, and is judged on its own row alone. Nothing is printed about which row. The database applies the same rule in one place, the view `proracle.current_results`, and the views behind the scoreboard and `/eli5` read results only through it, so the Python run and the bot count the same fixtures (see [DATABASE.md](DATABASE.md)).

A genuinely inconsistent chain (a fork with two current versions, a link to a missing version, a malformed row) stops the read as a **data** failure, not a database outage: stderr says `PERSISTENCE_FAILED kind=data`, the exit code is 5 (3 still means the database could not be read or written), the ticket reply says the stored results failed a consistency check, and the failure notice reads "(data check)". The Runtime workflow starts with `python -m proracle.integrity`, a read-only check that prints counts only (`rows`, `fixtures`, `quarantined_heads`, `orphan_links`, `multi_head_fixtures`) and exits 5 if `orphan_links` or `multi_head_fixtures` is not zero.

The repository and its Actions logs are public, so logs carry no ids or names. To find the rows behind a count, run this SELECT-only query privately (service role, never from a workflow):

```sql
select r.id, r.fixture_id, r.supersedes_result_id, r.created_at
from proracle.results r join proracle.fixtures f on f.id = r.fixture_id
where coalesce(r.source_retrieved_at, r.observed_at) < f.kickoff_at;
```

To stop it happening again, the fixture sync no longer reopens a fixture that is already `COMPLETED`: if the source shows that event as upcoming, the stored fixture is left as it is and the case is counted (`fixture_reopen_skipped`). Reschedules of fixtures that are not completed, and updates that keep a fixture completed, still apply.
