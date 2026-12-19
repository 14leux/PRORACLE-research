-- DRAFT ONLY: separate subset cohort. Never apply without integration, role,
-- concurrency, parity, rollback and PostgreSQL verification.
-- Preserve legacy compact positions and record the source position separately.
-- Historical source positions are deliberately NULL: discarded/rejected rows
-- mean the original location cannot safely be reconstructed from compact order.
alter table proracle.intake_ticket_rows add column if not exists source_position smallint;
alter table proracle.intake_ticket_rows drop constraint if exists intake_ticket_rows_source_position_check;
alter table proracle.intake_ticket_rows add constraint intake_ticket_rows_source_position_check
 check (source_position is null or source_position between 1 and 100);
create unique index if not exists intake_ticket_rows_source_position_idx
 on proracle.intake_ticket_rows (intake_id, source_position) where source_position is not null;

-- The existing SLATE cap is 100. Broaden ticket storage to the same bounded
-- limit; simulated tickets retain their existing 20-fixture cap.
alter table proracle.intake_tickets drop constraint if exists intake_tickets_ticket_limits_check;
alter table proracle.intake_tickets add constraint intake_tickets_ticket_limits_check
 check (rows_kept <= 100 and rows_matched <= 100);
alter table proracle.intake_ticket_rows drop constraint if exists intake_ticket_rows_ticket_position_check;
alter table proracle.tickets drop constraint if exists tickets_fixture_count_check;
alter table proracle.tickets add constraint tickets_fixture_count_check
 check (fixture_count between 1 and 100 and (ticket_kind <> 'SIMULATED' or fixture_count <= 20));
alter table proracle.ticket_fixtures drop constraint if exists ticket_fixtures_position_check;
alter table proracle.ticket_fixtures add constraint ticket_fixtures_position_check check (position between 1 and 100);

create table if not exists proracle.partial_market_portfolios (
 intake_id uuid primary key references proracle.intake_tickets(id),
 config_id uuid not null references proracle.market_configs(id),
 frozen_at timestamptz not null, original_count integer not null check(original_count between 11 and 100),
 fixture_ids uuid[] not null check(cardinality(fixture_ids) between 11 and 100),
 original_positions integer[] not null, omitted jsonb not null,
 prices jsonb not null, portfolio jsonb not null,
 created_at timestamptz not null default clock_timestamp(),
 check(cardinality(fixture_ids)=cardinality(original_positions))
);
create table if not exists proracle.partial_market_settlements (
 id uuid primary key default gen_random_uuid(), intake_id uuid not null references proracle.partial_market_portfolios(intake_id),
 revision integer not null check(revision>0), result_key text not null, summary jsonb not null,
 created_at timestamptz not null default now(), unique(intake_id,revision)
);
create table if not exists proracle.partial_market_messages (
 intake_id uuid not null references proracle.partial_market_portfolios(intake_id), revision integer not null check(revision>0),
 state text not null check(state in ('SENDING','SENT','ALERTED')), created_at timestamptz not null default now(),
 unique(intake_id,revision,state)
);
create or replace function proracle.write_partial_market_portfolio(p_payload jsonb) returns text
language plpgsql security definer set search_path=pg_catalog,pg_temp as $$
declare
 v_intake_id uuid := (p_payload->>'intake_id')::uuid;
 v_config uuid := (p_payload->>'config_id')::uuid;
 v_frozen timestamptz := clock_timestamp();
 v_original integer := (p_payload->>'original_count')::integer;
 v_ids uuid[]; v_positions integer[]; v_intake record;
 v_active uuid; v_now uuid; v_rules jsonb; v_count integer; v_expected text[]; v_omitted_positions integer[];
begin
 if v_intake_id is null or v_config is null or v_original is null then
  raise exception 'missing capture context' using errcode='22023';
 end if;
 perform pg_advisory_xact_lock(hashtextextended('partial-market-intake:' || v_intake_id::text,0));
 if exists(select 1 from proracle.partial_market_portfolios where intake_id=v_intake_id) then return 'EXISTS'; end if;
 select * into v_intake from proracle.intake_tickets where id=v_intake_id;
 if not found or v_intake.kind <> 'TICKET' or v_original not between 11 and 100 or
    v_intake.rows_read <> v_original or
    v_intake.received_at > v_frozen or
    (select count(*) from proracle.intake_ticket_rows r where r.intake_id=v_intake.id) <> v_intake.rows_kept or
    (select array_agg(p order by p) from (select r.source_position::int p from proracle.intake_ticket_rows r where r.intake_id=v_intake.id union all select x.position::int p from proracle.intake_rejected_rows x where x.intake_id=v_intake.id) positions)
     is distinct from array(select generate_series(1,v_original)) then
  raise exception 'incomplete original intake' using errcode='22023';
 end if;
 perform pg_advisory_xact_lock(hashtextextended('market-global',0));
 select id,rules into v_active,v_rules from proracle.market_configs where effective_at<=v_frozen order by effective_at desc,id desc limit 1;
 select id into v_now from proracle.market_configs order by effective_at desc,id desc limit 1;
 if v_active is null or v_rules='{}'::jsonb or v_now is distinct from v_active then return 'OFF'; end if;
 if v_active<>v_config or v_intake.received_at < (select effective_at from proracle.market_configs where id=v_config)
    or v_frozen>clock_timestamp() then raise exception 'invalid configuration time' using errcode='22023'; end if;
 if jsonb_typeof(p_payload->'fixture_ids') is distinct from 'array' or jsonb_typeof(p_payload->'original_positions') is distinct from 'array'
    or jsonb_typeof(p_payload->'omitted') is distinct from 'array' then raise exception 'invalid selection' using errcode='22023'; end if;
 select array_agg(x::uuid order by ord) into v_ids from jsonb_array_elements_text(p_payload->'fixture_ids') with ordinality a(x,ord);
 select array_agg(x::integer order by ord) into v_positions from jsonb_array_elements_text(p_payload->'original_positions') with ordinality a(x,ord);
 v_count:=cardinality(v_ids);
 if v_count is null or v_count not between 11 and 100 or v_count>v_original or cardinality(v_positions)<>v_count or
    (select count(distinct x) from unnest(v_ids) x)<>v_count or
    (select count(distinct x) from unnest(v_positions) x)<>v_count or
    exists(select 1 from unnest(v_positions) with ordinality a(pos,ord) where pos<1 or pos>v_original or (ord>1 and pos<=v_positions[ord::int-1])) then
   raise exception 'invalid unique ordered selection' using errcode='22023'; end if;
 -- Match by ID and original position. ticket_fixtures.position is compacted and MUST NOT be used here.
 if (select count(*) from unnest(v_ids,v_positions) as p(fid,pos)
     join proracle.intake_ticket_rows r on r.intake_id=v_intake.id and r.source_position=p.pos and r.matched_fixture_id=p.fid
     where r.observed_at>=v_intake.received_at and r.observed_at<=v_frozen and r.kickoff_at is not null and r.home_odds>1 and r.draw_odds>1 and r.away_odds>1)<>v_count
    or exists(select 1 from unnest(v_ids) fid where (select count(*) from proracle.intake_ticket_rows r where r.intake_id=v_intake.id and r.matched_fixture_id=fid)<>1) then
   raise exception 'selection not supported by unique pre-freeze intake' using errcode='22023'; end if;
 -- A selected fixture that kicked off between the runner's decision and this clock is LATE, not an error.
 if exists(select 1 from unnest(v_ids,v_positions) p(fid,pos)
    join proracle.fixtures f on f.id=p.fid join proracle.intake_ticket_rows r on r.intake_id=v_intake.id and r.source_position=p.pos
    where f.kickoff_at<=clock_timestamp() or f.kickoff_at<=v_frozen or r.kickoff_at<=clock_timestamp() or r.kickoff_at<=v_frozen) then return 'LATE'; end if;
 if v_positions is distinct from (select array_agg(r.source_position::int order by r.source_position)
    from proracle.intake_ticket_rows r
    join proracle.fixtures f on f.id=r.matched_fixture_id
    where r.intake_id=v_intake.id and r.observed_at>=v_intake.received_at and r.observed_at<=v_frozen and r.home_odds>1 and r.draw_odds>1 and r.away_odds>1
      and r.kickoff_at>v_frozen and r.kickoff_at>clock_timestamp() and f.kickoff_at>v_frozen and f.kickoff_at>clock_timestamp()
      and (select count(*) from proracle.intake_ticket_rows q where q.intake_id=v_intake.id and q.matched_fixture_id=r.matched_fixture_id)=1) then
   raise exception 'selection must include every eligible source fixture' using errcode='22023'; end if;
 if jsonb_typeof(p_payload->'prices') is distinct from 'array' or
    p_payload->'prices' is distinct from (select jsonb_agg(jsonb_build_array(r.home_odds,r.draw_odds,r.away_odds) order by r.source_position)
       from proracle.intake_ticket_rows r where r.intake_id=v_intake.id and r.source_position=any(v_positions)) then
   raise exception 'prices differ from original intake' using errcode='22023'; end if;
 -- Every omitted original position must be accounted for; reason is descriptive, never a trust decision.
 if exists(select 1 from jsonb_array_elements(p_payload->'omitted') x where jsonb_typeof(x)<>'object' or jsonb_typeof(x->'reason') is distinct from 'string' or (x->>'reason')='') then
   raise exception 'invalid omissions' using errcode='22023'; end if;
 select coalesce(array_agg((x->>'position')::integer order by (x->>'position')::integer),array[]::integer[]) into v_omitted_positions from jsonb_array_elements(p_payload->'omitted') x;
 if v_omitted_positions is distinct from array(select n from generate_series(1,v_original) n where not(n=any(v_positions))) then
   raise exception 'omissions do not cover original card' using errcode='22023'; end if;
 if jsonb_typeof(p_payload->'portfolio') is distinct from 'object' or jsonb_typeof(p_payload->'portfolio'->'entries') is distinct from 'object' or
    jsonb_typeof(p_payload->'portfolio'->'control') is distinct from 'object' or jsonb_typeof(p_payload->'portfolio'->'blocks') is distinct from 'object' or
    jsonb_typeof(p_payload->'portfolio'->'seed') is distinct from 'string' then raise exception 'invalid portfolio shape' using errcode='22023'; end if;
 select array_agg(name order by name) into v_expected from (
   select case when bits=0 then 'Market' else concat_ws('+',case when bits & 1<>0 then 'D' end,case when bits & 2<>0 then 'U' end,case when bits & 4<>0 then 'R' end) end name
   from generate_series(0,7) bits where (bits & 1=0 or v_rules ? 'D') and (bits & 2=0 or v_rules ? 'U') and (bits & 4=0 or v_rules ? 'R')
 ) names;
 if (select array_agg(key order by key) from jsonb_object_keys(p_payload->'portfolio'->'entries') key) is distinct from v_expected or
    (select array_agg(key order by key) from jsonb_object_keys(p_payload->'portfolio'->'control') key) is distinct from v_expected or
    exists(select 1 from jsonb_each(p_payload->'portfolio'->'entries') e where jsonb_typeof(e.value)<>'string' or e.value #>> '{}' !~ ('^[HDA]{' || v_count || '}$')) or
    exists(select 1 from jsonb_each(p_payload->'portfolio'->'control') e where jsonb_typeof(e.value)<>'string' or e.value #>> '{}' !~ ('^[HDA]{' || v_count || '}$')) or
    p_payload->'portfolio'->'entries'->'Market' is distinct from p_payload->'portfolio'->'control'->'Market' then raise exception 'invalid entries' using errcode='22023'; end if;
 -- Each uploaded intake is processed; only the same intake ID is idempotent.
 -- Cohort quotas, if any, must never suppress this record.
 if exists(select 1 from unnest(v_ids,v_positions) p(fid,pos)
    join proracle.fixtures f on f.id=p.fid join proracle.intake_ticket_rows r on r.intake_id=v_intake.id and r.source_position=p.pos
    where f.kickoff_at<=clock_timestamp() or f.kickoff_at<=v_frozen or r.kickoff_at<=clock_timestamp() or r.kickoff_at<=v_frozen) then return 'LATE'; end if;
 insert into proracle.partial_market_portfolios(intake_id,config_id,frozen_at,original_count,fixture_ids,original_positions,omitted,prices,portfolio)
 values(v_intake_id,v_config,v_frozen,v_original,v_ids,v_positions,p_payload->'omitted',p_payload->'prices',p_payload->'portfolio');
 return 'CREATED';
end $$;
revoke all on function proracle.write_partial_market_portfolio(jsonb) from public,anon,authenticated;
grant execute on function proracle.write_partial_market_portfolio(jsonb) to proracle_runtime,service_role;
revoke all on proracle.partial_market_portfolios,proracle.partial_market_settlements,proracle.partial_market_messages from public,anon,authenticated,service_role,proracle_runtime;
grant select on proracle.partial_market_portfolios to proracle_runtime,service_role;
grant select,insert on proracle.partial_market_settlements,proracle.partial_market_messages to proracle_runtime,service_role;
do $$ declare t text; begin
 foreach t in array array['partial_market_portfolios','partial_market_settlements','partial_market_messages'] loop
  execute format('alter table proracle.%I enable row level security',t);
  execute format('drop policy if exists partial_market_read on proracle.%I',t);
  execute format('create policy partial_market_read on proracle.%I for select to proracle_runtime,service_role using (true)',t);
  if t in ('partial_market_settlements','partial_market_messages') then
   execute format('drop policy if exists partial_market_insert on proracle.%I',t);
   execute format('create policy partial_market_insert on proracle.%I for insert to proracle_runtime,service_role with check (true)',t);
  end if;
 end loop;
end $$;
-- Both writers take the existing market-global lock before inserting. Enforce
-- exclusivity at the table boundary, including concurrent v1/v2 workers.
create or replace function proracle.guard_market_intake_cohort() returns trigger
language plpgsql security definer set search_path=pg_catalog,pg_temp as $$
declare v_intake uuid;
begin
 -- The exclusivity check below reads committed rows AFTER waiting for the lock. That is only
 -- sound when each statement takes a fresh snapshot (READ COMMITTED, the PostgREST default).
 -- Under REPEATABLE READ/SERIALIZABLE the snapshot predates the wait and would miss the other
 -- cohort's commit, so refuse those levels outright (verified by verify_cross_cohort_race.py).
 if current_setting('transaction_isolation') <> 'read committed' then
  raise exception 'market cohort capture requires READ COMMITTED isolation' using errcode='P7502';
 end if;
 perform pg_advisory_xact_lock(hashtextextended('market-global',0));
 if tg_table_name = 'market_portfolios' then
  select intake_id into v_intake from proracle.tickets where id = new.ticket_id;
  if v_intake is not null and exists(select 1 from proracle.partial_market_portfolios where intake_id=v_intake) then
   raise exception 'intake already has partial market portfolio' using errcode='P7501';
  end if;
 else
  if exists(select 1 from proracle.market_portfolios p join proracle.tickets t on t.id=p.ticket_id where t.intake_id=new.intake_id) then
   raise exception 'intake already has full market portfolio' using errcode='P7501';
  end if;
 end if;
 return new;
end $$;
revoke all on function proracle.guard_market_intake_cohort() from public,anon,authenticated;
drop trigger if exists guard_market_intake_cohort on proracle.market_portfolios;
create trigger guard_market_intake_cohort before insert on proracle.market_portfolios
 for each row execute function proracle.guard_market_intake_cohort();
drop trigger if exists guard_market_intake_cohort on proracle.partial_market_portfolios;
create trigger guard_market_intake_cohort before insert on proracle.partial_market_portfolios
 for each row execute function proracle.guard_market_intake_cohort();
notify pgrst, 'reload schema';
