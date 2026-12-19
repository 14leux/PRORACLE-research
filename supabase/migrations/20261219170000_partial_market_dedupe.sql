-- Partial-card cohort: a portfolio can be excluded (with a reason), and a card sent again is refused as a duplicate
-- of a portfolio that is still counted. Nothing already stored is changed or deleted.
create table if not exists proracle.partial_market_exclusions(
 intake_id uuid primary key references proracle.partial_market_portfolios(intake_id),
 reason text not null check(length(btrim(reason))>0),
 excluded_at timestamptz not null default now());
revoke all on proracle.partial_market_exclusions from public,anon,authenticated,service_role,proracle_runtime;
grant select on proracle.partial_market_exclusions to proracle_runtime,service_role;
alter table proracle.partial_market_exclusions enable row level security;
drop policy if exists partial_market_read on proracle.partial_market_exclusions;
create policy partial_market_read on proracle.partial_market_exclusions for select to proracle_runtime,service_role using (true);
create or replace function proracle.write_partial_market_portfolio(p_payload jsonb) returns text
language plpgsql security definer set search_path=pg_catalog,pg_temp as $$
declare
 v_intake_id uuid := (p_payload->>'intake_id')::uuid;
 v_config uuid := (p_payload->>'config_id')::uuid;
 v_frozen timestamptz := clock_timestamp();
 v_original integer := (p_payload->>'original_count')::integer;
 v_ids uuid[]; v_positions integer[]; v_intake record;
 v_dup uuid; v_active uuid; v_now uuid; v_rules jsonb; v_count integer; v_expected text[]; v_omitted_positions integer[];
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
 -- The same card sent again (a better read of it, a re-send) must not be counted twice in the cohort: if at least 80% of
 -- the smaller selection is already inside another counted portfolio, this one is a duplicate. A portfolio listed in
 -- partial_market_exclusions is not counted, so excluding a bad first read lets its corrected re-upload through.
 select q.intake_id into v_dup from proracle.partial_market_portfolios q
  where q.intake_id<>v_intake_id
    and not exists(select 1 from proracle.partial_market_exclusions x where x.intake_id=q.intake_id)
    and (select count(*) from unnest(q.fixture_ids) f where f=any(v_ids))::numeric >= 0.8*least(cardinality(q.fixture_ids),v_count)
  order by q.frozen_at limit 1;
 if found then return 'DUPLICATE ' || left(v_dup::text,8); end if;
 insert into proracle.partial_market_portfolios(intake_id,config_id,frozen_at,original_count,fixture_ids,original_positions,omitted,prices,portfolio)
 values(v_intake_id,v_config,v_frozen,v_original,v_ids,v_positions,p_payload->'omitted',p_payload->'prices',p_payload->'portfolio');
 return 'CREATED';
end $$;
revoke all on function proracle.write_partial_market_portfolio(jsonb) from public,anon,authenticated;
grant execute on function proracle.write_partial_market_portfolio(jsonb) to proracle_runtime,service_role;
notify pgrst, 'reload schema';
