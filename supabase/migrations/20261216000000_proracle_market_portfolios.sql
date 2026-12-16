-- Market portfolio storage. Config times are assigned by the database.
create table if not exists proracle.market_configs (
 id uuid primary key default gen_random_uuid(), effective_at timestamptz not null default clock_timestamp(),
 update_id bigint not null unique, rules jsonb not null
);
create table if not exists proracle.market_portfolios (
 ticket_id uuid primary key references proracle.tickets(id), config_id uuid not null references proracle.market_configs(id),
 frozen_at timestamptz not null, fixture_ids uuid[] not null, prices jsonb not null, portfolio jsonb not null,
 created_at timestamptz not null default now()
);
create table if not exists proracle.market_settlements (
 id uuid primary key default gen_random_uuid(), ticket_id uuid not null references proracle.market_portfolios(ticket_id),
 revision integer not null check(revision > 0), result_key text not null, summary jsonb not null,
 created_at timestamptz not null default now(), unique(ticket_id, revision)
);
create table if not exists proracle.market_messages (
 ticket_id uuid not null references proracle.market_portfolios(ticket_id), revision integer not null check(revision > 0),
 state text not null check(state in ('SENDING','SENT','ALERTED')), created_at timestamptz not null default now(),
 unique(ticket_id, revision, state)
);
create or replace function proracle.market_config_guard() returns trigger language plpgsql
set search_path = pg_catalog, pg_temp as $$
begin
 if tg_op <> 'INSERT' then raise exception 'market configs are append-only'; end if;
 perform pg_advisory_xact_lock(hashtextextended('market-global',0));
 if jsonb_typeof(new.rules) <> 'object' or exists (
   select 1 from jsonb_each(new.rules) e where e.key not in ('D','U','R')
   or jsonb_typeof(e.value) <> 'number' or e.value::text !~ '^[1-5]$'
 ) then raise exception 'invalid market rules' using errcode='22023'; end if;
 -- Identical confirmations (including concurrent requests) do not start another cohort.
 if new.rules is not distinct from (select rules from proracle.market_configs order by effective_at desc,id desc limit 1) then
   return null;
 end if;
 new.effective_at := clock_timestamp();
 return new;
end $$;
drop trigger if exists market_config_guard on proracle.market_configs;
create trigger market_config_guard before insert or update or delete on proracle.market_configs for each row execute function proracle.market_config_guard();

-- The definer owns the sole insert path. All reads are explicitly qualified and callers cannot
-- supply an earlier config time, capture after kickoff, or race the per-config quota.
create or replace function proracle.write_market_portfolio(p_payload jsonb) returns text
language plpgsql security definer set search_path = pg_catalog, pg_temp as $$
declare
 v_ticket uuid := (p_payload->>'ticket_id')::uuid;
 v_config uuid := (p_payload->>'config_id')::uuid;
 v_frozen timestamptz := (p_payload->>'frozen_at')::timestamptz;
 v_ids uuid[]; v_ticket_row record; v_rules jsonb; v_active uuid; v_count integer; v_expected text[]; v_now uuid;
begin
 perform pg_advisory_xact_lock(hashtextextended('market-ticket:' || v_ticket::text,0));
 if exists(select 1 from proracle.market_portfolios where ticket_id=v_ticket) then return 'EXISTS'; end if;
 select * into v_ticket_row from proracle.tickets where id=v_ticket;
 if not found or v_ticket_row.ticket_kind <> 'SCREENSHOT' or v_ticket_row.frozen_at is distinct from v_frozen then
   raise exception 'invalid ticket or freeze time' using errcode='22023';
 end if;
 perform pg_advisory_xact_lock(hashtextextended('market-global',0));
 select id,rules into v_active,v_rules from proracle.market_configs where effective_at <= v_frozen order by effective_at desc,id desc limit 1;
 if v_active is null or v_rules = '{}'::jsonb then return 'OFF'; end if;
 select id into v_now from proracle.market_configs order by effective_at desc,id desc limit 1;
 if v_now is distinct from v_active then return 'OFF'; end if;
 if v_active <> v_config or v_frozen > clock_timestamp() then raise exception 'config is not active at freeze' using errcode='22023'; end if;
 select array_agg(x::uuid order by ord) into v_ids from jsonb_array_elements_text(p_payload->'fixture_ids') with ordinality a(x,ord);
 v_count := cardinality(v_ids);
 if v_count is null or v_count not between 15 and 19 or
    (select count(distinct x) from unnest(v_ids) x) <> v_count or
    v_ticket_row.fixture_count <> v_count or
    (select count(*) from proracle.ticket_fixtures where ticket_id=v_ticket) <> v_count or
    v_ids is distinct from (select array_agg(f.fixture_id order by f.position) from proracle.ticket_fixtures f where f.ticket_id=v_ticket) or
    not exists(select 1 from proracle.intake_tickets i where i.id=v_ticket_row.intake_id and i.rows_read=v_count and i.rows_kept=v_count and i.rows_matched=v_count and i.received_at >= (select effective_at from proracle.market_configs where id=v_config) and i.received_at <= v_frozen) or
    (select count(*) from proracle.ticket_fixtures f join proracle.intake_ticket_rows r
     on r.intake_id=v_ticket_row.intake_id and r.position=f.position and r.matched_fixture_id=f.fixture_id and r.observed_at <= v_frozen and r.kickoff_at is not null and r.home_odds > 1 and r.draw_odds > 1 and r.away_odds > 1
     where f.ticket_id=v_ticket) <> v_count then
   raise exception 'portfolio must cover the complete original ticket in order' using errcode='22023';
 end if;
 if jsonb_typeof(p_payload->'prices') is distinct from 'array' or jsonb_array_length(p_payload->'prices') <> v_count or
    exists(select 1 from jsonb_array_elements(p_payload->'prices') x where jsonb_typeof(x) <> 'array' or jsonb_array_length(x) <> 3) or
    p_payload->'prices' is distinct from (
      select jsonb_agg(jsonb_build_array(r.home_odds,r.draw_odds,r.away_odds) order by r.position)
      from proracle.intake_ticket_rows r where r.intake_id=v_ticket_row.intake_id
    ) or
    jsonb_typeof(p_payload->'portfolio') is distinct from 'object' or
    jsonb_typeof(p_payload->'portfolio'->'entries') is distinct from 'object' or
    jsonb_typeof(p_payload->'portfolio'->'control') is distinct from 'object' or
    jsonb_typeof(p_payload->'portfolio'->'blocks') is distinct from 'object' or
    jsonb_typeof(p_payload->'portfolio'->'seed') is distinct from 'string' then
   raise exception 'invalid portfolio shape' using errcode='22023';
 end if;
 select array_agg(name order by name) into v_expected from (
  select case when bits=0 then 'Market' else concat_ws('+',case when bits & 1 <> 0 then 'D' end,case when bits & 2 <> 0 then 'U' end,case when bits & 4 <> 0 then 'R' end) end name
  from generate_series(0,7) bits where (bits & 1 = 0 or v_rules ? 'D') and (bits & 2 = 0 or v_rules ? 'U') and (bits & 4 = 0 or v_rules ? 'R')
 ) n;
 if (select array_agg(key order by key) from jsonb_object_keys(p_payload->'portfolio'->'entries') key) is distinct from v_expected or
    (select array_agg(key order by key) from jsonb_object_keys(p_payload->'portfolio'->'control') key) is distinct from v_expected or
    exists(select 1 from jsonb_each(p_payload->'portfolio'->'entries') e where jsonb_typeof(e.value) <> 'string' or e.value #>> '{}' !~ ('^[HDA]{' || v_count || '}$')) or
    exists(select 1 from jsonb_each(p_payload->'portfolio'->'control') e where jsonb_typeof(e.value) <> 'string' or e.value #>> '{}' !~ ('^[HDA]{' || v_count || '}$')) or
    p_payload->'portfolio'->'entries'->'Market' is distinct from p_payload->'portfolio'->'control'->'Market' then
  raise exception 'invalid portfolio entries or control' using errcode='22023';
 end if;
 if exists(select 1 from proracle.market_portfolios p where p.fixture_ids @> v_ids and p.fixture_ids <@ v_ids) then return 'REPEAT'; end if;
 if (select count(*) from proracle.market_portfolios where config_id=v_config) >= 30 then return 'FULL'; end if;
 if exists(select 1 from proracle.ticket_fixtures tf join proracle.fixtures f on f.id=tf.fixture_id
           left join proracle.intake_ticket_rows r on r.intake_id=v_ticket_row.intake_id and r.position=tf.position
           where tf.ticket_id=v_ticket and (f.kickoff_at <= clock_timestamp() or f.kickoff_at <= v_frozen
                 or r.kickoff_at <= clock_timestamp() or r.kickoff_at <= v_frozen)) then return 'LATE'; end if;
 insert into proracle.market_portfolios(ticket_id,config_id,frozen_at,fixture_ids,prices,portfolio)
 values(v_ticket,v_config,v_frozen,v_ids,p_payload->'prices',p_payload->'portfolio');
 return 'CREATED';
end $$;
revoke all on function proracle.write_market_portfolio(jsonb) from public, anon, authenticated;
grant execute on function proracle.write_market_portfolio(jsonb) to proracle_runtime, service_role;
revoke all on function proracle.market_config_guard() from public, anon, authenticated;
revoke all on proracle.market_configs, proracle.market_portfolios, proracle.market_settlements, proracle.market_messages from public, anon, authenticated, service_role, proracle_runtime;
grant select on proracle.market_configs, proracle.market_portfolios to proracle_runtime, service_role;
grant insert on proracle.market_configs to service_role;
grant select,insert on proracle.market_settlements, proracle.market_messages to proracle_runtime, service_role;
do $$
declare t text;
begin
 foreach t in array array['market_configs','market_portfolios','market_settlements','market_messages'] loop
  execute format('alter table proracle.%I enable row level security',t);
  execute format('drop policy if exists market_read on proracle.%I',t);
  execute format('create policy market_read on proracle.%I for select to proracle_runtime, service_role using (true)',t);
  execute format('drop policy if exists market_insert on proracle.%I',t);
  if t in ('market_settlements','market_messages') then
   execute format('create policy market_insert on proracle.%I for insert to proracle_runtime, service_role with check (true)',t);
  elsif t='market_configs' then
   execute format('create policy market_insert on proracle.%I for insert to service_role with check (true)',t);
  end if;
 end loop;
end $$;
notify pgrst, 'reload schema';
