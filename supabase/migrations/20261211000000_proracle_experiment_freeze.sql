-- PRORACLE: freeze the long-ticket experiment entries (design lt-v1; docs/LONG_TICKET_EXPERIMENT.md).
--
-- Adds, without touching any existing table, view, grant or function:
--   experiment_switch_log      the kill switch: an append-only ON/OFF log. State at a time = the latest row at or
--                              before it, OFF when there is none. The runtime roles can read it and cannot write
--                              it: only the database owner turns the experiment ON or OFF.
--   experiment_activation      one row per design version: the stored freeze time of the first eligible slate.
--   experiment_slates          one row per (ticket, design version): original count, covered count, stored freeze
--                              time, status (ELIGIBLE / INELIGIBLE / REPEAT), reason, dedup and alias keys.
--   experiment_slate_legs      one row per read row: matched fixture, the three kickoffs, prediction, leg status.
--   experiment_entries         the Draws and Underdogs entries of an eligible slate (Original is arm A, not copied).
--   experiment_entry_picks     one row per entry per fixture: pick, change, rank, rank input, model probabilities,
--                              price snapshot with the upload's received time.
--   proracle.write_experiment  ONE transaction that writes all of it for one ticket; idempotent.
--   proracle.experiment_switch_state(at)  the kill-switch state at a time.
--
-- Security: the function is SECURITY INVOKER with a pinned search_path; execute goes only to proracle_runtime and
-- service_role (the roles that write tickets today). Every table is append-only for them (select and insert, no
-- update or delete) behind row-level security. Nothing here is read by an existing view or by the Telegram parsers.
-- Rollback: supabase/tests/rollback_experiment_freeze.sql

create table if not exists proracle.experiment_switch_log (
    id bigint generated always as identity primary key,
    changed_at timestamptz not null default clock_timestamp(),
    state text not null check (state in ('ON', 'OFF')),
    note text check (note is null or length(note) <= 200)
);

comment on table proracle.experiment_switch_log is
    'Append-only kill switch of the long-ticket experiment. State at a time = latest row at or before it; OFF when none. Written only by the database owner.';

create index if not exists experiment_switch_log_changed_idx on proracle.experiment_switch_log (changed_at desc, id desc);

create table if not exists proracle.experiment_activation (
    design_version text primary key check (length(btrim(design_version)) > 0),
    activated_at timestamptz not null,
    ticket_id uuid not null references proracle.tickets(id) on delete restrict,
    recorded_at timestamptz not null default now()
);

comment on table proracle.experiment_activation is
    'The first eligible freeze of a design version (its stored frozen_at). Written once.';

create table if not exists proracle.experiment_slates (
    id uuid primary key default gen_random_uuid(),
    ticket_id uuid not null references proracle.tickets(id) on delete restrict,
    intake_id uuid not null references proracle.intake_tickets(id) on delete restrict,
    design_version text not null check (length(btrim(design_version)) > 0),
    original_count smallint not null check (original_count between 0 and 500),
    rejected_count smallint not null check (rejected_count >= 0),
    covered_count smallint not null check (covered_count >= 0),
    frozen_at timestamptz not null,
    eligibility_status text not null check (eligibility_status in ('ELIGIBLE', 'INELIGIBLE', 'REPEAT')),
    eligibility_reason text check (eligibility_reason is null or length(btrim(eligibility_reason)) > 0),
    dedup_key text not null check (length(dedup_key) > 0),
    alias_key text not null check (length(alias_key) > 0),
    normaliser_version text not null check (length(btrim(normaliser_version)) > 0),
    odds_received_at timestamptz not null,
    kill_switch_state text not null check (kill_switch_state = 'ON'),
    activation_at timestamptz,
    shared_fixtures jsonb not null default '[]'::jsonb check (jsonb_typeof(shared_fixtures) = 'array'),
    created_at timestamptz not null default now(),
    unique (ticket_id, design_version),
    check ((eligibility_status = 'ELIGIBLE') = (eligibility_reason is null)),
    check (
        eligibility_status <> 'ELIGIBLE'
        or (original_count between 10 and 20 and covered_count = original_count and rejected_count = 0)
    )
);

comment on table proracle.experiment_slates is
    'Append-only. One row per ticket and design version. original_count is rows_read, never rows kept. Written only while the kill switch was ON at the ticket''s stored frozen_at.';

create index if not exists experiment_slates_dedup_idx on proracle.experiment_slates (design_version, dedup_key);
create index if not exists experiment_slates_alias_idx on proracle.experiment_slates (design_version, alias_key);

create table if not exists proracle.experiment_slate_legs (
    slate_id uuid not null references proracle.experiment_slates(id) on delete restrict,
    position smallint not null check (position between 1 and 20),
    fixture_id uuid references proracle.fixtures(id) on delete restrict,
    home_team text not null check (length(btrim(home_team)) > 0),
    away_team text not null check (length(btrim(away_team)) > 0),
    printed_kickoff_at timestamptz,
    fixture_kickoff_at timestamptz,
    prediction_kickoff_at timestamptz,
    source_prediction_id uuid references proracle.predictions(id) on delete restrict,
    predicted_at timestamptz,
    leg_status text not null check (leg_status in (
        'OK', 'UNMAPPED', 'DUPLICATE_FIXTURE', 'NO_ARM_A', 'NO_PREDICTION', 'KICKOFF_NOT_AFTER_FREEZE',
        'PREDICTION_AFTER_FREEZE', 'PRICE_AFTER_FREEZE', 'ARM_A_PICK_MISMATCH'
    )),
    primary key (slate_id, position)
);

comment on table proracle.experiment_slate_legs is
    'Append-only. One row per read row of the slate: the three kickoffs compared at freeze, the prediction used, and the leg status.';

create table if not exists proracle.experiment_entries (
    id uuid primary key default gen_random_uuid(),
    slate_id uuid not null references proracle.experiment_slates(id) on delete restrict,
    entry text not null check (entry in ('DRAWS', 'UNDERDOGS')),
    changes_made smallint not null check (changes_made between 0 and 3),
    eligible_count smallint not null check (eligible_count >= changes_made),
    created_at timestamptz not null default now(),
    unique (slate_id, entry)
);

comment on table proracle.experiment_entries is
    'Append-only. The Draws and Underdogs entries of an eligible slate. Original is arm A and is not copied.';

create table if not exists proracle.experiment_entry_picks (
    entry_id uuid not null references proracle.experiment_entries(id) on delete restrict,
    position smallint not null check (position between 1 and 20),
    fixture_id uuid not null references proracle.fixtures(id) on delete restrict,
    pick text not null check (pick in ('HOME_WIN', 'DRAW', 'AWAY_WIN')),
    a_pick text not null check (a_pick in ('HOME_WIN', 'DRAW', 'AWAY_WIN')),
    changed boolean not null,
    change_type text check (change_type in ('team_to_draw', 'draw_to_team', 'favourite_to_underdog')),
    rank smallint check (rank >= 1),
    rank_input numeric(12, 10) check (rank_input is null or rank_input between 0 and 1),
    in_eligible_set boolean not null,
    source_prediction_id uuid not null references proracle.predictions(id) on delete restrict,
    p_home numeric(12, 10) not null check (p_home between 0 and 1),
    p_draw numeric(12, 10) not null check (p_draw between 0 and 1),
    p_away numeric(12, 10) not null check (p_away between 0 and 1),
    home_odds numeric(8, 3) check (home_odds is null or home_odds between 1.001 and 1000),
    draw_odds numeric(8, 3) check (draw_odds is null or draw_odds between 1.001 and 1000),
    away_odds numeric(8, 3) check (away_odds is null or away_odds between 1.001 and 1000),
    odds_received_at timestamptz not null,
    underdog_side text check (underdog_side in ('HOME_WIN', 'AWAY_WIN')),
    primary key (entry_id, position),
    unique (entry_id, fixture_id),
    check (changed = (change_type is not null)),
    check ((pick <> a_pick) = changed),
    check (not changed or (in_eligible_set and rank <= 3)),
    check ((rank is not null) = in_eligible_set),
    check ((home_odds is null) = (draw_odds is null) and (draw_odds is null) = (away_odds is null)),
    check (underdog_side is null or home_odds is not null)
);

comment on table proracle.experiment_entry_picks is
    'Append-only. One row per entry per fixture, with every ranking input and the price snapshot frozen (odds_received_at is the upload''s received time: when the screenshot was taken is unknown).';

create index if not exists experiment_entry_picks_fixture_idx on proracle.experiment_entry_picks (fixture_id);

-- The kill-switch state at a time. A function so every reader asks the same question the same way.
create or replace function proracle.experiment_switch_state(p_at timestamptz)
returns text
language sql
stable
security invoker
set search_path = pg_catalog, pg_temp
as $$
    select coalesce(
        (select l.state from proracle.experiment_switch_log l where l.changed_at <= p_at order by l.changed_at desc, l.id desc limit 1),
        'OFF'
    )
$$;

comment on function proracle.experiment_switch_state(timestamptz) is
    'Kill-switch state of the long-ticket experiment at a time: the latest log row at or before it, OFF when none.';

create or replace function proracle.write_experiment(p_slate jsonb, p_legs jsonb, p_entries jsonb, p_picks jsonb)
returns text
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
    v_ticket uuid := (p_slate ->> 'ticket_id')::uuid;
    v_intake uuid := (p_slate ->> 'intake_id')::uuid;
    v_design text := p_slate ->> 'design_version';
    v_dedup text := p_slate ->> 'dedup_key';
    v_alias text := p_slate ->> 'alias_key';
    v_status text := p_slate ->> 'eligibility_status';
    v_reason text := nullif(p_slate ->> 'eligibility_reason', '');
    v_original integer := (p_slate ->> 'original_count')::integer;
    v_t_frozen timestamptz;
    v_t_kind text;
    v_t_intake uuid;
    v_slate uuid;
    v_existing record;
    v_prior record;
    v_activated timestamptz;
    v_shared jsonb := '[]'::jsonb;
    v_n integer;
    v_entry record;
begin
    if v_ticket is null or v_intake is null or v_design is null or v_dedup is null or v_alias is null
       or v_status is null or v_status not in ('ELIGIBLE', 'INELIGIBLE') or v_original is null then
        raise exception 'write_experiment: the slate needs ticket_id, intake_id, design_version, keys, a status and an original count'
            using errcode = '22023';
    end if;
    if v_status = 'ELIGIBLE' and exists (
        select 1 from jsonb_array_elements(coalesce(p_legs, '[]'::jsonb)) g where g ->> 'leg_status' is distinct from 'OK'
    ) then
        raise exception 'write_experiment: an eligible slate needs every leg OK' using errcode = '22023';
    end if;

    select t.frozen_at, t.ticket_kind, t.intake_id into v_t_frozen, v_t_kind, v_t_intake
      from proracle.tickets t where t.id = v_ticket;
    if not found or v_t_kind <> 'SCREENSHOT' or v_t_intake is distinct from v_intake then
        raise exception 'write_experiment: the ticket is not a stored screenshot ticket of that intake' using errcode = '22023';
    end if;
    -- The freeze point is the stored one: a caller cannot move it.
    if (p_slate ->> 'frozen_at')::timestamptz is distinct from v_t_frozen then
        raise exception 'write_experiment: the payload freeze time is not the ticket''s stored frozen_at' using errcode = '22023';
    end if;

    -- Lock order is always: ticket, dedup key, alias key, activation.
    perform pg_advisory_xact_lock(hashtextextended('proracle.write_experiment:' || v_ticket::text || ':' || v_design, 0));

    select s.id, s.eligibility_status, s.covered_count into v_existing
      from proracle.experiment_slates s where s.ticket_id = v_ticket and s.design_version = v_design;
    if found then
        select count(*) into v_n from proracle.experiment_slate_legs l where l.slate_id = v_existing.id;
        if v_n = 0 then
            raise exception 'write_experiment: slate % exists without legs', v_existing.id using errcode = 'PR001';
        end if;
        if v_existing.eligibility_status = 'ELIGIBLE' then
            select count(*) into v_n from proracle.experiment_entries e where e.slate_id = v_existing.id;
            if v_n <> 2 or (select count(*) from proracle.experiment_entry_picks p
                              join proracle.experiment_entries e on e.id = p.entry_id
                             where e.slate_id = v_existing.id) <> 2 * v_existing.covered_count then
                raise exception 'write_experiment: eligible slate % is incomplete', v_existing.id using errcode = 'PR001';
            end if;
        end if;
        return 'EXISTS';
    end if;

    -- Kill switch as of the ticket's stored freeze time, never now: nothing is back-filled.
    if proracle.experiment_switch_state(v_t_frozen) <> 'ON' then
        return 'SWITCH_OFF';
    end if;

    perform pg_advisory_xact_lock(hashtextextended('proracle.write_experiment.key:' || v_design || ':' || v_dedup, 0));
    perform pg_advisory_xact_lock(hashtextextended('proracle.write_experiment.alias:' || v_design || ':' || v_alias, 0));

    -- A later upload of a slate already seen is a repeat whatever the earlier one's status; re-uploading repairs nothing.
    select s.id, s.eligibility_status, s.eligibility_reason, (s.dedup_key = v_dedup) as same_dedup into v_prior
      from proracle.experiment_slates s
     where s.design_version = v_design and s.ticket_id <> v_ticket
       and (s.dedup_key = v_dedup or s.alias_key = v_alias)
     order by s.frozen_at, s.id
     limit 1;
    if found then
        if not v_prior.same_dedup and v_prior.eligibility_status = 'INELIGIBLE'
           and v_prior.eligibility_reason like 'incomplete coverage%' then
            v_status := 'INELIGIBLE';
            v_reason := 'repeat of an incomplete slate';
        else
            v_status := 'REPEAT';
            v_reason := 'repeat of an earlier upload of the same slate';
        end if;
    elsif position('n:' in v_dedup) = 0 and exists (
        -- a fully mapped earlier screenshot ticket with the same fixtures and no slate row (frozen while OFF)
        select 1 from proracle.tickets t2
         where t2.ticket_kind = 'SCREENSHOT' and t2.id <> v_ticket
           and (t2.frozen_at < v_t_frozen or (t2.frozen_at = v_t_frozen and t2.id < v_ticket))
           and proracle.experiment_switch_state(t2.frozen_at) <> 'ON'  -- one frozen while ON is still owed a write
           and not exists (select 1 from proracle.experiment_slates s2 where s2.ticket_id = t2.id and s2.design_version = v_design)
           and (select string_agg('f:' || f.fixture_id::text, ';' order by ('f:' || f.fixture_id::text) collate "C")
                  from proracle.ticket_fixtures f where f.ticket_id = t2.id) = v_dedup
    ) then
        v_status := 'REPEAT';
        v_reason := 'repeat of a slate frozen before activation';
    end if;

    if v_status = 'ELIGIBLE' then
        perform pg_advisory_xact_lock(hashtextextended('proracle.write_experiment.activation:' || v_design, 0));
        select a.activated_at into v_activated from proracle.experiment_activation a where a.design_version = v_design;
        if not found then
            insert into proracle.experiment_activation (design_version, activated_at, ticket_id)
            values (v_design, v_t_frozen, v_ticket);
            v_activated := v_t_frozen;
        elsif v_t_frozen < v_activated then
            v_status := 'INELIGIBLE';
            v_reason := 'frozen before activation';
        end if;
    else
        select a.activated_at into v_activated from proracle.experiment_activation a where a.design_version = v_design;
    end if;

    if v_status = 'ELIGIBLE' then
        select coalesce(jsonb_agg(jsonb_build_object('ticket_id', x.ticket_id, 'fixture_ids', x.ids) order by x.ticket_id), '[]'::jsonb)
          into v_shared
          from (
              select s.ticket_id, jsonb_agg(l.fixture_id order by l.fixture_id) as ids
                from proracle.experiment_slates s
                join proracle.experiment_slate_legs l on l.slate_id = s.id
               where s.design_version = v_design and s.eligibility_status = 'ELIGIBLE'
                 and l.fixture_id in (select (g ->> 'fixture_id')::uuid from jsonb_array_elements(p_legs) g where g ->> 'fixture_id' is not null)
               group by s.ticket_id
          ) x;
    end if;

    insert into proracle.experiment_slates (
        ticket_id, intake_id, design_version, original_count, rejected_count, covered_count, frozen_at,
        eligibility_status, eligibility_reason, dedup_key, alias_key, normaliser_version, odds_received_at,
        kill_switch_state, activation_at, shared_fixtures
    ) values (
        v_ticket, v_intake, v_design, v_original, (p_slate ->> 'rejected_count')::smallint,
        (p_slate ->> 'covered_count')::smallint, v_t_frozen,
        v_status, case when v_status = 'ELIGIBLE' then null else coalesce(v_reason, 'ineligible') end,
        v_dedup, v_alias, p_slate ->> 'normaliser_version', (p_slate ->> 'odds_received_at')::timestamptz,
        'ON', v_activated, v_shared
    ) returning id into v_slate;

    insert into proracle.experiment_slate_legs (
        slate_id, position, fixture_id, home_team, away_team, printed_kickoff_at, fixture_kickoff_at,
        prediction_kickoff_at, source_prediction_id, predicted_at, leg_status
    )
    select v_slate, x.position, x.fixture_id, x.home_team, x.away_team, x.printed_kickoff_at, x.fixture_kickoff_at,
           x.prediction_kickoff_at, x.source_prediction_id, x.predicted_at, x.leg_status
      from jsonb_to_recordset(p_legs) as x(
          position smallint, fixture_id uuid, home_team text, away_team text, printed_kickoff_at timestamptz,
          fixture_kickoff_at timestamptz, prediction_kickoff_at timestamptz, source_prediction_id uuid,
          predicted_at timestamptz, leg_status text
      );

    if v_status <> 'ELIGIBLE' then
        return 'CREATED';  -- ineligible and repeat slates keep their legs and no entries
    end if;

    insert into proracle.experiment_entries (slate_id, entry, changes_made, eligible_count)
    select v_slate, x.entry, x.changes_made, x.eligible_count
      from jsonb_to_recordset(p_entries) as x(entry text, changes_made smallint, eligible_count smallint);

    insert into proracle.experiment_entry_picks (
        entry_id, position, fixture_id, pick, a_pick, changed, change_type, rank, rank_input, in_eligible_set,
        source_prediction_id, p_home, p_draw, p_away, home_odds, draw_odds, away_odds, odds_received_at, underdog_side
    )
    select e.id, x.position, x.fixture_id, x.pick, x.a_pick, x.changed, x.change_type, x.rank, x.rank_input,
           x.in_eligible_set, x.source_prediction_id, x.p_home, x.p_draw, x.p_away, x.home_odds, x.draw_odds,
           x.away_odds, x.odds_received_at, x.underdog_side
      from jsonb_to_recordset(p_picks) as x(
          entry text, position smallint, fixture_id uuid, pick text, a_pick text, changed boolean, change_type text,
          rank smallint, rank_input numeric, in_eligible_set boolean, source_prediction_id uuid, p_home numeric,
          p_draw numeric, p_away numeric, home_odds numeric, draw_odds numeric, away_odds numeric,
          odds_received_at timestamptz, underdog_side text
      )
      join proracle.experiment_entries e on e.slate_id = v_slate and e.entry = x.entry;

    -- The payload must describe exactly what the stored ticket holds; otherwise the whole transaction is undone.
    select count(*) into v_n from proracle.experiment_slate_legs l where l.slate_id = v_slate;
    if v_n <> v_original then
        raise exception 'write_experiment: % legs for an original count of %', v_n, v_original using errcode = '22023';
    end if;
    select count(*) into v_n from proracle.experiment_entries e where e.slate_id = v_slate;
    if v_n <> 2 or not exists (select 1 from proracle.experiment_entries e where e.slate_id = v_slate and e.entry = 'DRAWS')
       or not exists (select 1 from proracle.experiment_entries e where e.slate_id = v_slate and e.entry = 'UNDERDOGS') then
        raise exception 'write_experiment: an eligible slate needs exactly the DRAWS and UNDERDOGS entries' using errcode = '22023';
    end if;
    for v_entry in select e.id, e.entry, e.changes_made, e.eligible_count from proracle.experiment_entries e where e.slate_id = v_slate loop
        select count(*) into v_n from proracle.experiment_entry_picks p where p.entry_id = v_entry.id;
        if v_n <> v_original then
            raise exception 'write_experiment: entry % has % picks for an original count of %', v_entry.entry, v_n, v_original
                using errcode = '22023';
        end if;
        if (select count(*) filter (where p.changed) from proracle.experiment_entry_picks p where p.entry_id = v_entry.id) <> v_entry.changes_made
           or (select count(*) filter (where p.in_eligible_set) from proracle.experiment_entry_picks p where p.entry_id = v_entry.id) <> v_entry.eligible_count
           or v_entry.changes_made <> least(3, v_entry.eligible_count) then
            raise exception 'write_experiment: entry % counts do not match its picks', v_entry.entry using errcode = '22023';
        end if;
        -- every entry copies the stored arm A: same fixture, same pick, same prediction
        select count(*) into v_n
          from proracle.experiment_entry_picks p
          join proracle.ticket_arm_picks a
            on a.ticket_id = v_ticket and a.fixture_id = p.fixture_id and a.arm = 'A'
           and a.pick = p.a_pick and a.source_prediction_id = p.source_prediction_id
         where p.entry_id = v_entry.id;
        if v_n <> v_original
           or (select count(*) from proracle.ticket_fixtures f where f.ticket_id = v_ticket) <> v_original then
            raise exception 'write_experiment: entry % does not copy the stored arm A of the ticket', v_entry.entry using errcode = '22023';
        end if;
    end loop;

    return 'CREATED';
end;
$$;

comment on function proracle.write_experiment(jsonb, jsonb, jsonb, jsonb) is
    'Writes the experiment rows of one screenshot ticket in one transaction. Idempotent: CREATED, EXISTS, or SWITCH_OFF (kill switch OFF at the ticket''s stored frozen_at). SECURITY INVOKER.';

revoke all privileges on table
    proracle.experiment_switch_log, proracle.experiment_activation, proracle.experiment_slates,
    proracle.experiment_slate_legs, proracle.experiment_entries, proracle.experiment_entry_picks
    from public, anon, authenticated, service_role, proracle_runtime;

grant select on table proracle.experiment_switch_log to proracle_runtime, service_role;
grant select, insert on table
    proracle.experiment_activation, proracle.experiment_slates, proracle.experiment_slate_legs,
    proracle.experiment_entries, proracle.experiment_entry_picks
    to proracle_runtime, service_role;

alter table proracle.experiment_switch_log enable row level security;
alter table proracle.experiment_activation enable row level security;
alter table proracle.experiment_slates enable row level security;
alter table proracle.experiment_slate_legs enable row level security;
alter table proracle.experiment_entries enable row level security;
alter table proracle.experiment_entry_picks enable row level security;

do $policies$
declare
    table_name text;
begin
    foreach table_name in array array[
        'experiment_switch_log', 'experiment_activation', 'experiment_slates', 'experiment_slate_legs',
        'experiment_entries', 'experiment_entry_picks'
    ] loop
        if not exists (
            select 1 from pg_policies
             where schemaname = 'proracle' and tablename = table_name
               and policyname = 'proracle_runtime_select_' || table_name
        ) then
            execute format(
                'create policy %I on proracle.%I for select to proracle_runtime using (true)',
                'proracle_runtime_select_' || table_name, table_name
            );
        end if;
        if table_name <> 'experiment_switch_log' and not exists (
            select 1 from pg_policies
             where schemaname = 'proracle' and tablename = table_name
               and policyname = 'proracle_runtime_insert_' || table_name
        ) then
            execute format(
                'create policy %I on proracle.%I for insert to proracle_runtime with check (true)',
                'proracle_runtime_insert_' || table_name, table_name
            );
        end if;
    end loop;
end
$policies$;

revoke all on function proracle.write_experiment(jsonb, jsonb, jsonb, jsonb) from public, anon, authenticated;
revoke all on function proracle.experiment_switch_state(timestamptz) from public, anon, authenticated;
grant execute on function proracle.write_experiment(jsonb, jsonb, jsonb, jsonb) to proracle_runtime, service_role;
grant execute on function proracle.experiment_switch_state(timestamptz) to proracle_runtime, service_role;

create or replace function proracle.experiment_switch_log_immutable() returns trigger
language plpgsql set search_path = pg_catalog, pg_temp as $$
begin
    raise exception 'experiment_switch_log is append-only' using errcode = '42501';
end $$;
drop trigger if exists experiment_switch_log_append_only on proracle.experiment_switch_log;
create trigger experiment_switch_log_append_only before update or delete on proracle.experiment_switch_log
    for each row execute function proracle.experiment_switch_log_immutable();
revoke all on function proracle.experiment_switch_log_immutable() from public, anon, authenticated;

notify pgrst, 'reload schema';
