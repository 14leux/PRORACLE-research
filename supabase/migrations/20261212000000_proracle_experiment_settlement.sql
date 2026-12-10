-- PRORACLE: settle the long-ticket experiment slates (design lt-v1; docs/LONG_TICKET_EXPERIMENT.md).
--
-- Adds, without touching any existing table, view, grant or function (picks are never edited):
--   experiment_settlements          insert-only: one row per slate and result revision. status SETTLED (every leg has an
--                                   accepted FINAL result: the results used with their ids, the time the last one was
--                                   first observed, per-entry scores, informative flag, portfolio qualification and the
--                                   exact matched-random probability), PENDING (a settled slate that lost a result) or
--                                   EXCLUDED (void, cancelled, moved kickoff or 14 days without settlement; final).
--   experiment_slate_messages       one row per slate: the claim written BEFORE the per-slate message is sent.
--   proracle.write_experiment_settlement(p jsonb)   CREATED or EXISTS. One transaction, idempotent: the same result
--                                   set as the latest revision is EXISTS; a different one (a correction) is the next
--                                   revision of the same slate; an excluded slate is never re-admitted.
--
-- The function re-derives from the stored entries the scores, the informative flag and the portfolio qualification and
-- refuses a payload that disagrees. Security: SECURITY INVOKER, pinned search_path, execute only for proracle_runtime
-- and service_role; both tables are select and insert only behind row-level security.
-- Rollback: supabase/tests/rollback_experiment_settlement.sql

create table if not exists proracle.experiment_settlements (
    id uuid primary key default gen_random_uuid(),
    slate_id uuid not null references proracle.experiment_slates(id) on delete restrict,
    revision smallint not null check (revision >= 1),
    status text not null check (status in ('SETTLED', 'PENDING', 'EXCLUDED')),
    reason text check (reason is null or length(btrim(reason)) > 0),
    settled_at timestamptz,
    result_key text check (result_key is null or length(result_key) = 64),
    results jsonb check (results is null or jsonb_typeof(results) = 'object'),
    scores jsonb check (scores is null or jsonb_typeof(scores) = 'object'),
    informative boolean,
    portfolio_qualified boolean,
    p_random numeric(12, 10) check (p_random is null or p_random between 0 and 1),
    created_at timestamptz not null default now(),
    unique (slate_id, revision),
    check ((status = 'EXCLUDED') = (reason is not null)),
    check (
        (status = 'SETTLED') = (
            settled_at is not null and result_key is not null and results is not null and scores is not null
            and informative is not null and portfolio_qualified is not null and p_random is not null
        )
    ),
    check (status = 'SETTLED' or (settled_at is null and result_key is null and results is null and scores is null))
);

comment on table proracle.experiment_settlements is
    'Insert-only. One row per slate and result revision. A correction is a new revision of the same slate; a slate is never counted twice.';

create index if not exists experiment_settlements_slate_idx on proracle.experiment_settlements (slate_id, revision desc);

create table if not exists proracle.experiment_slate_messages (
    slate_id uuid primary key references proracle.experiment_slates(id) on delete restrict,
    settlement_id uuid not null references proracle.experiment_settlements(id) on delete restrict,
    claimed_at timestamptz not null default now()
);

comment on table proracle.experiment_slate_messages is
    'Insert-only claim written before the per-slate message is sent: one per slate, so a rerun cannot send it twice.';

create or replace function proracle.write_experiment_settlement(p jsonb)
returns text
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
    v_slate uuid := (p ->> 'slate_id')::uuid;
    v_status text := p ->> 'status';
    v_reason text := nullif(p ->> 'reason', '');
    v_key text := p ->> 'result_key';
    v_results jsonb := p -> 'results';
    v_scores jsonb := p -> 'scores';
    v_slate_status text;
    v_n integer;
    v_latest record;
    v_a integer;
    v_d integer;
    v_u integer;
    v_t integer;
    v_count integer;
begin
    if v_slate is null or v_status is null or v_status not in ('SETTLED', 'PENDING', 'EXCLUDED') then
        raise exception 'write_experiment_settlement: the payload needs a slate and a status' using errcode = '22023';
    end if;

    select s.eligibility_status, s.original_count into v_slate_status, v_n from proracle.experiment_slates s where s.id = v_slate;
    if not found or v_slate_status <> 'ELIGIBLE' then
        raise exception 'write_experiment_settlement: only an eligible slate settles' using errcode = '22023';
    end if;

    perform pg_advisory_xact_lock(hashtextextended('proracle.write_experiment_settlement:' || v_slate::text, 0));

    select l.id, l.revision, l.status, l.result_key into v_latest
      from proracle.experiment_settlements l where l.slate_id = v_slate order by l.revision desc limit 1;

    if found and v_latest.status = 'EXCLUDED' then
        return 'EXISTS';  -- an excluded slate is never re-admitted
    end if;
    if v_status = 'PENDING' and (not found or v_latest.status = 'PENDING') then
        return 'EXISTS';  -- nothing to record: it was never settled, or the pending state is already stored
    end if;
    if v_status = 'SETTLED' and found and v_latest.status = 'SETTLED' and v_latest.result_key = v_key then
        return 'EXISTS';
    end if;
    if v_status = 'EXCLUDED' and v_reason is null then
        raise exception 'write_experiment_settlement: an exclusion needs its reason' using errcode = '22023';
    end if;

    if v_status = 'SETTLED' then
        if v_results is null or v_scores is null or v_key is null then
            raise exception 'write_experiment_settlement: a settled slate needs its results, scores and key' using errcode = '22023';
        end if;
        -- Every leg of the slate has exactly one accepted result in the payload.
        select count(*) into v_count from proracle.experiment_slate_legs l
         where l.slate_id = v_slate and v_results ? l.fixture_id::text and (v_results -> l.fixture_id::text ->> 'outcome') in ('HOME_WIN', 'DRAW', 'AWAY_WIN')
           and (v_results -> l.fixture_id::text ->> 'result_id') is not null;
        if v_count <> v_n or (select count(*) from jsonb_object_keys(v_results)) <> v_n then
            raise exception 'write_experiment_settlement: the results are not exactly the slate''s % legs', v_n using errcode = '22023';
        end if;
        -- The scores are re-derived from the stored picks; a payload that disagrees is refused.
        select count(*) into v_d from proracle.experiment_entry_picks pk join proracle.experiment_entries e on e.id = pk.entry_id
         where e.slate_id = v_slate and e.entry = 'DRAWS' and pk.pick = (v_results -> pk.fixture_id::text ->> 'outcome');
        select count(*) into v_u from proracle.experiment_entry_picks pk join proracle.experiment_entries e on e.id = pk.entry_id
         where e.slate_id = v_slate and e.entry = 'UNDERDOGS' and pk.pick = (v_results -> pk.fixture_id::text ->> 'outcome');
        select count(*) into v_a from proracle.experiment_entry_picks pk join proracle.experiment_entries e on e.id = pk.entry_id
         where e.slate_id = v_slate and e.entry = 'DRAWS' and pk.a_pick = (v_results -> pk.fixture_id::text ->> 'outcome');
        if (v_scores ->> 'DRAWS')::integer is distinct from v_d or (v_scores ->> 'UNDERDOGS')::integer is distinct from v_u
           or (v_scores ->> 'ORIGINAL')::integer is distinct from v_a then
            raise exception 'write_experiment_settlement: the scores do not match the stored picks and results' using errcode = '22023';
        end if;
        v_t := v_n - 4;
        if (p ->> 'informative')::boolean is distinct from (v_a < v_t and v_t - v_a <= 3)
           or (p ->> 'portfolio_qualified')::boolean is distinct from (v_d >= v_t or v_u >= v_t) then
            raise exception 'write_experiment_settlement: informative or portfolio flag does not match the scores' using errcode = '22023';
        end if;
        if v_a >= v_t and (p ->> 'p_random')::numeric is distinct from 1 then
            raise exception 'write_experiment_settlement: the original qualified, so the random probability is 1' using errcode = '22023';
        end if;
        if v_a + 3 < v_t and (p ->> 'p_random')::numeric is distinct from 0 then
            raise exception 'write_experiment_settlement: the cutoff is out of reach, so the random probability is 0' using errcode = '22023';
        end if;
    end if;

    insert into proracle.experiment_settlements (
        slate_id, revision, status, reason, settled_at, result_key, results, scores, informative, portfolio_qualified, p_random
    ) values (
        v_slate, coalesce(v_latest.revision, 0) + 1, v_status, v_reason,
        case when v_status = 'SETTLED' then (p ->> 'settled_at')::timestamptz end,
        case when v_status = 'SETTLED' then v_key end,
        case when v_status = 'SETTLED' then v_results end,
        case when v_status = 'SETTLED' then v_scores end,
        case when v_status = 'SETTLED' then (p ->> 'informative')::boolean end,
        case when v_status = 'SETTLED' then (p ->> 'portfolio_qualified')::boolean end,
        case when v_status = 'SETTLED' then (p ->> 'p_random')::numeric end
    );
    return 'CREATED';
end;
$$;

comment on function proracle.write_experiment_settlement(jsonb) is
    'Records one settlement revision of an eligible experiment slate. Idempotent: CREATED or EXISTS. SECURITY INVOKER.';

revoke all privileges on table proracle.experiment_settlements, proracle.experiment_slate_messages
    from public, anon, authenticated, service_role, proracle_runtime;
grant select, insert on table proracle.experiment_settlements, proracle.experiment_slate_messages to proracle_runtime, service_role;

alter table proracle.experiment_settlements enable row level security;
alter table proracle.experiment_slate_messages enable row level security;

do $policies$
declare
    table_name text;
    action text;
begin
    foreach table_name in array array['experiment_settlements', 'experiment_slate_messages'] loop
        foreach action in array array['select', 'insert'] loop
            if not exists (
                select 1 from pg_policies
                 where schemaname = 'proracle' and tablename = table_name and policyname = 'proracle_runtime_' || action || '_' || table_name
            ) then
                if action = 'select' then
                    execute format('create policy %I on proracle.%I for select to proracle_runtime using (true)',
                                   'proracle_runtime_' || action || '_' || table_name, table_name);
                else
                    execute format('create policy %I on proracle.%I for insert to proracle_runtime with check (true)',
                                   'proracle_runtime_' || action || '_' || table_name, table_name);
                end if;
            end if;
        end loop;
    end loop;
end
$policies$;

revoke all on function proracle.write_experiment_settlement(jsonb) from public, anon, authenticated;
grant execute on function proracle.write_experiment_settlement(jsonb) to proracle_runtime, service_role;

notify pgrst, 'reload schema';
