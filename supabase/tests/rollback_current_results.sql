-- Rollback for the current results migration (20261209000000): puts the six result-reading views back to
-- their exact bodies from before it (as read from production on 2026-12-09: identical to the bodies in
-- 20261127000000, 20261201000000, 20261130000000 and 20261202000000), then drops proracle.current_results and
-- the one-first-version index. Views and an index hold no data, so nothing can be lost; create or replace
-- keeps each view's owner, comment and grants. Run it with psql against a DATABASE COPY first (see
-- docs/DATABASE.md), never straight against production. One transaction.
--
--   psql -X -v ON_ERROR_STOP=1 -f supabase/tests/rollback_current_results.sql
begin;

create or replace view proracle.intake_arm_scoreboard with (security_invoker = true) as
with current_results as (
    select r.fixture_id, r.actual_outcome
      from proracle.results r
     where r.status = 'FINAL'
       and not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)
)
select t.ticket_kind, p.arm,
       count(distinct p.ticket_id) as tickets,
       count(*) as picks_settled,
       count(*) filter (where p.pick = c.actual_outcome) as picks_right
  from proracle.ticket_arm_picks p
  join proracle.tickets t on t.id = p.ticket_id
  join current_results c on c.fixture_id = p.fixture_id
 where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
 group by t.ticket_kind, p.arm;

create or replace view proracle.intake_scoreboard with (security_invoker = true) as
with current_results as (
    select r.fixture_id, r.actual_outcome
      from proracle.results r
     where r.status = 'FINAL'
       and not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)
),
complete_tickets as (
    select t.id, t.ticket_kind
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       -- every arm present holds exactly one pick per fixture, and arms A and C are both there: a stopped
       -- append that left some arm short must not count (IMP-065)
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
),
settled as (
    select t.ticket_kind, p.ticket_id, p.fixture_id, p.arm, p.arm_version, p.pick,
           (p.adjustment is not null or p.forced) as adjusted, c.actual_outcome
      from proracle.ticket_arm_picks p
      join complete_tickets t on t.id = p.ticket_id
      join current_results c on c.fixture_id = p.fixture_id
)
select s.ticket_kind, s.arm, s.arm_version,
       count(distinct s.ticket_id) as tickets,
       count(*) as picks_settled,
       count(*) filter (where s.pick = s.actual_outcome) as picks_right,
       count(*) filter (where a.pick = s.actual_outcome) as a_right_same_fixtures,
       count(*) filter (where c.pick = s.actual_outcome) as c_right_same_fixtures,
       count(*) filter (where s.adjusted) as adjusted_settled,
       count(*) filter (where s.adjusted and s.pick = s.actual_outcome) as adjusted_right,
       count(*) filter (where s.adjusted and a.pick = s.actual_outcome) as a_right_on_adjusted
  from settled s
  left join settled a on a.ticket_id = s.ticket_id and a.fixture_id = s.fixture_id and a.arm = 'A'
  left join settled c on c.ticket_id = s.ticket_id and c.fixture_id = s.fixture_id and c.arm = 'C'
 group by s.ticket_kind, s.arm, s.arm_version;

create or replace view proracle.intake_recent_window with (security_invoker = true) as
with current_results as (
    select r.fixture_id, r.actual_outcome
      from proracle.results r
     where r.status = 'FINAL'
       and not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)
),
complete_tickets as (
    select t.id, t.ticket_kind
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       -- every arm present holds exactly one pick per fixture, and arms A and C are both there: a stopped
       -- append that left some arm short must not count (IMP-065)
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
),
settled as (
    select t.ticket_kind, p.ticket_id, p.fixture_id, p.arm, p.arm_version, p.pick, c.actual_outcome,
           case when p.kickoff_at >= now() - interval '28 days' then 'RECENT'
                when p.kickoff_at >= now() - interval '56 days' then 'PRIOR'
           end as window_name
      from proracle.ticket_arm_picks p
      join complete_tickets t on t.id = p.ticket_id
      join current_results c on c.fixture_id = p.fixture_id
     where p.kickoff_at >= now() - interval '56 days'
)
select s.ticket_kind, s.arm, s.arm_version, s.window_name,
       count(*) as picks_settled,
       count(*) filter (where s.pick = s.actual_outcome) as picks_right,
       count(*) filter (where a.pick = s.actual_outcome) as a_right_same_fixtures
  from settled s
  left join settled a on a.ticket_id = s.ticket_id and a.fixture_id = s.fixture_id and a.arm = 'A'
 group by s.ticket_kind, s.arm, s.arm_version, s.window_name;

create or replace view proracle.intake_slate_score with (security_invoker = true) as
with slate_rows as (
    select r.matched_fixture_id as fixture_id, r.home_odds, r.draw_odds, r.away_odds,
           i.id as read_id, i.received_at, r.position
      from proracle.intake_ticket_rows r
      join proracle.intake_tickets i on i.id = r.intake_id
     where i.kind = 'SLATE' and r.read_kind = 'SLATE' and r.matched_fixture_id is not null
),
-- each fixture once; it keeps the earliest upload that printed all three prices, else the earliest upload
fixtures_once as (
    select distinct on (fixture_id) fixture_id, home_odds, draw_odds, away_odds
      from slate_rows
     order by fixture_id, (home_odds is null), received_at, read_id, position
),
-- the rating model's earliest prediction made before kickoff (the model name the Python side scores)
model_pick as (
    select distinct on (p.fixture_id) p.fixture_id,
           case when p.home_win_probability >= p.draw_probability and p.home_win_probability >= p.away_win_probability then 'HOME_WIN'
                when p.draw_probability >= p.away_win_probability then 'DRAW'
                else 'AWAY_WIN' end as pick
      from proracle.predictions p
      join fixtures_once f on f.fixture_id = p.fixture_id
     where p.model_name = 'elo_davidson_recalibrated' and p.predicted_at < p.kickoff_at
     order by p.fixture_id, p.predicted_at, p.id
),
current_results as (
    select r.fixture_id, r.actual_outcome
      from proracle.results r
     where r.status = 'FINAL'
       and not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)
),
settled as (
    select f.fixture_id, m.pick, c.actual_outcome,
           (f.home_odds is not null) as has_prices,
           case when f.home_odds is null then null
                when f.home_odds <= f.draw_odds and f.home_odds <= f.away_odds then 'HOME_WIN'
                when f.draw_odds <= f.away_odds then 'DRAW'
                else 'AWAY_WIN' end as market_pick
      from fixtures_once f
      join model_pick m on m.fixture_id = f.fixture_id
      join current_results c on c.fixture_id = f.fixture_id
)
select (select count(distinct read_id) from slate_rows) as slate_reads,
       (select count(*) from fixtures_once) as fixtures,
       count(*) as settled,
       count(*) filter (where pick = actual_outcome) as model_hits,
       count(*) filter (where has_prices) as compared,
       count(*) filter (where has_prices and pick = actual_outcome) as compared_model_hits,
       count(*) filter (where has_prices and market_pick = actual_outcome) as compared_market_hits
  from settled;

create or replace view proracle.intake_window_summary with (security_invoker = true) as
with current_results as (
    select r.fixture_id, r.actual_outcome
      from proracle.results r
     where r.status = 'FINAL'
       and not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)
),
complete_tickets as (
    select t.id, t.ticket_kind
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
),
settled as (
    select t.ticket_kind, p.ticket_id, p.fixture_id, p.arm, p.arm_version, p.pick, p.kickoff_at, c.actual_outcome
      from proracle.ticket_arm_picks p
      join complete_tickets t on t.id = p.ticket_id
      join current_results c on c.fixture_id = p.fixture_id
     where p.kickoff_at >= now() - interval '56 days'
),
windows(window_name, from_at, until_at) as (
    values ('LAST7', now() - interval '7 days', 'infinity'::timestamptz),
           ('LAST28', now() - interval '28 days', 'infinity'::timestamptz),
           ('PRIOR28', now() - interval '56 days', now() - interval '28 days')
)
select s.ticket_kind, s.arm, s.arm_version, w.window_name,
       count(*) as picks_settled,
       count(*) filter (where s.pick = s.actual_outcome) as picks_right,
       count(*) filter (where a.pick = s.actual_outcome) as a_right_same_fixtures
  from settled s
  join windows w on s.kickoff_at >= w.from_at and s.kickoff_at < w.until_at
  left join settled a on a.ticket_id = s.ticket_id and a.fixture_id = s.fixture_id and a.arm = 'A'
 group by s.ticket_kind, s.arm, s.arm_version, w.window_name;

create or replace view proracle.intake_ticket_hits with (security_invoker = true) as
with current_results as (
    select r.fixture_id, r.actual_outcome
      from proracle.results r
     where r.status = 'FINAL'
       and not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)
),
complete_tickets as (
    select t.id, t.ticket_kind, t.ticket_date, t.fixture_count
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
)
select t.id as ticket_id, t.ticket_kind, t.ticket_date, p.arm, p.arm_version, t.fixture_count,
       count(*) as picks_settled,
       count(*) filter (where p.pick = c.actual_outcome) as picks_right,
       max(p.kickoff_at) as last_kickoff_at
  from proracle.ticket_arm_picks p
  join complete_tickets t on t.id = p.ticket_id
  join current_results c on c.fixture_id = p.fixture_id
 where p.kickoff_at >= now() - interval '56 days'
 group by t.id, t.ticket_kind, t.ticket_date, p.arm, p.arm_version, t.fixture_count;

drop view if exists proracle.current_results;
drop index if exists proracle.results_one_first_version_per_fixture_idx;

commit;
select 'rollback_current_results: done' as result;
