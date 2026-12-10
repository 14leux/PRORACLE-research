-- Verifies 20261212000000_proracle_experiment_settlement.sql on a DISPOSABLE database that already has the
-- experiment freeze migration. One transaction, rolled back at the end: nothing is kept. Synthetic data only.
--   psql -X -v ON_ERROR_STOP=1 -f supabase/tests/verify_experiment_settlement.sql
-- Proves: the function is SECURITY INVOKER with a pinned search_path and execute for proracle_runtime and service_role
-- only; a settled slate is written once and the same result set is EXISTS; a correction is the next revision of the
-- same slate; a settled slate that loses a result is PENDING and settles again; an excluded slate is never re-admitted;
-- a payload whose scores, flags or probability disagree with the stored picks is refused whole; only an eligible slate
-- settles; the table constraints fire; the message claim is unique per slate; the runtime role can call the function
-- and cannot update or delete a row.
begin;

-- Synthetic helpers; they live in pg_temp and vanish with the transaction.
create function pg_temp.fid(p_tag int, p_i int) returns uuid language sql immutable as
$$ select format('00000000-0000-4000-8%s-%s', lpad(p_tag::text, 3, '0'), lpad(p_i::text, 12, '0'))::uuid $$;

create function pg_temp.tid(p_tag int) returns uuid language sql immutable as
$$ select format('00000000-0000-4000-8000-%s', lpad((100000 + p_tag)::text, 12, '0'))::uuid $$;

create function pg_temp.iid(p_tag int) returns uuid language sql immutable as
$$ select format('00000000-0000-4000-8000-%s', lpad((200000 + p_tag)::text, 12, '0'))::uuid $$;

create function pg_temp.z(p_at timestamptz) returns text language sql immutable as
$$ select to_char(p_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') $$;

-- A stored screenshot ticket: n fixtures with predictions, a read of p_read rows, arm A picks. Tickets that use the
-- same fixture tag share fixtures.
create function pg_temp.mk(p_tag int, p_n int, p_frozen timestamptz, p_fix_tag int default null, p_read int default null)
returns uuid language plpgsql as $f$
declare
    ft int := coalesce(p_fix_tag, p_tag);
    i int;
begin
    insert into proracle.intake_updates (update_id, kind) values (900000 + p_tag, 'IMAGE');
    insert into proracle.intake_tickets (id, update_id, received_at, ticket_date, source_kind, vision_model, rows_read, rows_kept, rows_matched, kind)
    values (pg_temp.iid(p_tag), 900000 + p_tag, p_frozen - interval '2 minutes', (p_frozen at time zone 'utc')::date, 'IMAGE', 'synthetic',
            coalesce(p_read, p_n), p_n, p_n, 'TICKET');
    for i in 1..p_n loop
        insert into proracle.fixtures (id, home_team, away_team, kickoff_at, source_name, source_event_key)
        values (pg_temp.fid(ft, i), 'H' || ft || '-' || i, 'A' || ft || '-' || i, p_frozen + interval '5 hours', 'synthetic', 'vx-' || ft || '-' || i)
        on conflict (id) do nothing;
        insert into proracle.predictions (id, fixture_id, contract_version, predicted_at, kickoff_at, model_provider, model_name,
               model_version, prompt_version, input_schema_version, input_snapshot_hash, home_win_probability, draw_probability, away_win_probability)
        values (pg_temp.fid(ft + 500, i + 1000 * p_tag), pg_temp.fid(ft, i), '1.0', p_frozen - interval '1 day', p_frozen + interval '5 hours',
                'synthetic', 'test-model', '1', 'p', 'features-v1', repeat('c', 64), 0.5, 0.3 - i::numeric / 100, 0.2 + i::numeric / 100);
        insert into proracle.intake_ticket_rows (intake_id, position, home_team, away_team, kickoff_at, home_odds, draw_odds, away_odds, matched_fixture_id, observed_at)
        values (pg_temp.iid(p_tag), i, 'H' || ft || '-' || i, 'A' || ft || '-' || i, p_frozen + interval '5 hours', 3.0, 3.3, 2.0, pg_temp.fid(ft, i), p_frozen - interval '2 minutes');
    end loop;
    insert into proracle.tickets (id, ticket_date, ticket_kind, design_version, seed, pool_size, fixture_count, frozen_at, intake_id, last_kickoff_at, review_due_at)
    values (pg_temp.tid(p_tag), (p_frozen at time zone 'utc')::date, 'SCREENSHOT', 'shot-v1', 'vx-' || p_tag, p_n, p_n, p_frozen, pg_temp.iid(p_tag),
            p_frozen + interval '5 hours', p_frozen + interval '41 hours');
    for i in 1..p_n loop
        insert into proracle.ticket_fixtures (ticket_id, fixture_id, position) values (pg_temp.tid(p_tag), pg_temp.fid(ft, i), i);
        insert into proracle.ticket_arm_picks (ticket_id, fixture_id, arm, arm_version, pick, source_prediction_id, kickoff_at, frozen_at)
        values (pg_temp.tid(p_tag), pg_temp.fid(ft, i), 'A', 'rating-v1', 'HOME_WIN', pg_temp.fid(ft + 500, i + 1000 * p_tag), p_frozen + interval '5 hours', p_frozen);
    end loop;
    return pg_temp.tid(p_tag);
end
$f$;

-- The payload the Python module would send: the first three legs are the changes of both entries. p_kick fixes the
-- printed kickoff so two tickets frozen at different times can still carry the same alias key.
create function pg_temp.payload(p_tag int, p_n int, p_frozen timestamptz, p_fix_tag int default null, p_status text default 'ELIGIBLE',
                                p_reason text default null, p_covered int default null, p_names boolean default false, p_kick timestamptz default null)
returns jsonb language plpgsql as $f$
declare
    ft int := coalesce(p_fix_tag, p_tag);
    legs jsonb := '[]'::jsonb; picks jsonb := '[]'::jsonb; entries jsonb := '[]'::jsonb;
    dedup text; alias text; e text; i int; ch boolean; kick text; received text;
begin
    kick := pg_temp.z(coalesce(p_kick, p_frozen + interval '5 hours'));
    received := pg_temp.z(p_frozen - interval '2 minutes');
    select string_agg(x, ';' order by x collate "C") into dedup from (
        select case when p_names and g = 1 then 'n:h' || ft || '-' || g || '|a' || ft || '-' || g || '|' || kick
                    else 'f:' || pg_temp.fid(ft, g)::text end as x from generate_series(1, p_n) g) q;
    select string_agg(x, ';' order by x collate "C") into alias from (
        select 'a:h' || ft || '-' || g || '|a' || ft || '-' || g || '|' || kick as x from generate_series(1, p_n) g) q;
    for i in 1..p_n loop
        legs := legs || jsonb_build_object('position', i, 'fixture_id', case when p_names and i = 1 then null else pg_temp.fid(ft, i) end,
            'home_team', 'H' || ft || '-' || i, 'away_team', 'A' || ft || '-' || i, 'printed_kickoff_at', kick, 'fixture_kickoff_at', kick,
            'prediction_kickoff_at', kick, 'source_prediction_id', pg_temp.fid(ft + 500, i + 1000 * p_tag),
            'predicted_at', pg_temp.z(p_frozen - interval '1 day'), 'leg_status', case when p_names and i = 1 then 'UNMAPPED' else 'OK' end);
    end loop;
    if p_status = 'ELIGIBLE' then
        foreach e in array array['DRAWS', 'UNDERDOGS'] loop
            entries := entries || jsonb_build_object('entry', e, 'changes_made', 3, 'eligible_count', p_n);
            for i in 1..p_n loop
                ch := i <= 3;
                picks := picks || jsonb_build_object('entry', e, 'position', i, 'fixture_id', pg_temp.fid(ft, i),
                    'pick', case when ch and e = 'DRAWS' then 'DRAW' when ch then 'AWAY_WIN' else 'HOME_WIN' end, 'a_pick', 'HOME_WIN',
                    'changed', ch, 'change_type', case when not ch then null when e = 'DRAWS' then 'team_to_draw' else 'favourite_to_underdog' end,
                    'rank', i, 'rank_input', 0.25, 'in_eligible_set', true, 'source_prediction_id', pg_temp.fid(ft + 500, i + 1000 * p_tag),
                    'p_home', 0.5, 'p_draw', 0.3 - i::numeric / 100, 'p_away', 0.2 + i::numeric / 100, 'home_odds', 3.0, 'draw_odds', 3.3, 'away_odds', 2.0,
                    'odds_received_at', received, 'underdog_side', 'HOME_WIN');
            end loop;
        end loop;
    end if;
    return jsonb_build_object(
        'slate', jsonb_build_object('ticket_id', pg_temp.tid(p_tag), 'intake_id', pg_temp.iid(p_tag), 'design_version', 'lt-v1', 'original_count', p_n,
            'rejected_count', 0, 'covered_count', coalesce(p_covered, p_n), 'frozen_at', pg_temp.z(p_frozen), 'eligibility_status', p_status,
            'eligibility_reason', p_reason, 'dedup_key', dedup, 'alias_key', alias, 'normaliser_version', 'lt-norm-v1', 'odds_received_at', received),
        'legs', legs, 'entries', entries, 'picks', picks);
end
$f$;

create function pg_temp.w(p jsonb) returns text language sql as
$$ select proracle.write_experiment(p -> 'slate', p -> 'legs', p -> 'entries', p -> 'picks') $$;


-- results of the ten legs of slate `tag`: p_outcomes[i] is the outcome of leg i (positions 1..n)
create function pg_temp.res(p_tag int, p_outcomes text[]) returns jsonb language sql as $$
    select coalesce(jsonb_object_agg(pg_temp.fid(p_tag, i)::text, jsonb_build_object('outcome', p_outcomes[i], 'result_id', 'r' || p_tag || '-' || i)), '{}'::jsonb)
      from generate_subscripts(p_outcomes, 1) i
$$;

create function pg_temp.sp(p_tag int, p_results jsonb, p_scores jsonb, p_informative boolean, p_portfolio boolean, p_prob numeric,
                           p_status text default 'SETTLED', p_reason text default null, p_key text default null) returns jsonb language sql as $$
    select jsonb_build_object('slate_id', (select s.id from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(p_tag)),
        'status', p_status, 'reason', p_reason, 'settled_at', pg_temp.z(now()),
        'result_key', coalesce(p_key, md5(p_results::text) || md5(p_status || p_results::text)), 'results', p_results, 'scores', p_scores,
        'informative', p_informative, 'portfolio_qualified', p_portfolio, 'p_random', p_prob)
$$;

create function pg_temp.sw(p jsonb) returns text language sql as $$ select proracle.write_experiment_settlement(p) $$;

create function pg_temp.rows_of(p_tag int) returns bigint language sql as $$
    select count(*) from proracle.experiment_settlements t join proracle.experiment_slates s on s.id = t.slate_id where s.ticket_id = pg_temp.tid(p_tag)
$$;

create function pg_temp.refused2(p_label text, p jsonb, p_state text, p_text text) returns void language plpgsql as $f$
declare before_rows bigint := (select count(*) from proracle.experiment_settlements);
begin
    begin
        perform pg_temp.sw(p);
    exception when others then
        if sqlstate <> p_state or position(p_text in sqlerrm) = 0 then
            raise exception '% failed for the wrong reason: % %', p_label, sqlstate, sqlerrm;
        end if;
        if (select count(*) from proracle.experiment_settlements) <> before_rows then
            raise exception '% left rows behind', p_label;
        end if;
        return;
    end;
    raise exception '% was not refused', p_label;
end
$f$;

do $verify$
declare
    base timestamptz := date_trunc('minute', now()) - interval '1 hour';
    p jsonb; r jsonb; ans text; n bigint; failed boolean; rec record;
    ok_scores jsonb := '{"ORIGINAL": 5, "DRAWS": 8, "UNDERDOGS": 5}';
    -- legs 1-3 DRAW, 4-8 HOME_WIN, 9-10 AWAY_WIN: A (all HOME) has 5, Draws 8, Underdogs (3 x AWAY_WIN on legs 1-3) 5
    outcomes_a text[] := array['DRAW','DRAW','DRAW','HOME_WIN','HOME_WIN','HOME_WIN','HOME_WIN','HOME_WIN','AWAY_WIN','AWAY_WIN'];
begin
    -- 1. Catalog: invoker, pinned search_path, execute for the two roles only, RLS on, no runtime write on settlements beyond insert.
    if exists (select 1 from pg_proc f join pg_namespace s on s.oid = f.pronamespace where s.nspname = 'proracle' and f.proname = 'write_experiment_settlement'
               and (f.prosecdef or f.proconfig is null or not (f.proconfig @> array['search_path=pg_catalog, pg_temp']))) then
        raise exception 'check 1 failed: not invoker or search_path not pinned';
    end if;
    if has_function_privilege('anon', 'proracle.write_experiment_settlement(jsonb)', 'execute') or has_function_privilege('authenticated', 'proracle.write_experiment_settlement(jsonb)', 'execute')
       or has_function_privilege('public', 'proracle.write_experiment_settlement(jsonb)', 'execute')
       or not has_function_privilege('proracle_runtime', 'proracle.write_experiment_settlement(jsonb)', 'execute')
       or not has_function_privilege('service_role', 'proracle.write_experiment_settlement(jsonb)', 'execute') then
        raise exception 'check 1 failed: function privileges';
    end if;
    if (select count(*) from pg_class c join pg_namespace s on s.oid = c.relnamespace where s.nspname = 'proracle'
         and c.relname in ('experiment_settlements', 'experiment_slate_messages') and c.relrowsecurity) <> 2
       or has_table_privilege('proracle_runtime', 'proracle.experiment_settlements', 'update')
       or has_table_privilege('proracle_runtime', 'proracle.experiment_settlements', 'delete')
       or has_table_privilege('anon', 'proracle.experiment_settlements', 'select') then
        raise exception 'check 1 failed: table privileges or row-level security';
    end if;

    -- A frozen eligible slate (ticket 1), an ineligible one (ticket 2) and a second eligible one (ticket 3).
    insert into proracle.experiment_switch_log (changed_at, state, note) values (base - interval '1 day', 'ON', 'verify');
    perform pg_temp.mk(1, 10, base);
    if pg_temp.w(pg_temp.payload(1, 10, base)) <> 'CREATED' then raise exception 'setup failed: slate 1'; end if;
    perform pg_temp.mk(2, 10, base + interval '1 hour');
    if pg_temp.w(pg_temp.payload(2, 10, base + interval '1 hour', null, 'INELIGIBLE', 'incomplete coverage 9/10', 9)) <> 'CREATED' then raise exception 'setup failed: slate 2'; end if;
    perform pg_temp.mk(3, 10, base + interval '2 hours');
    if pg_temp.w(pg_temp.payload(3, 10, base + interval '2 hours')) <> 'CREATED' then raise exception 'setup failed: slate 3'; end if;

    -- 2. A settled slate is CREATED once; the same result set is EXISTS and adds nothing.
    r := pg_temp.res(1, outcomes_a);
    p := pg_temp.sp(1, r, ok_scores, true, true, 0.05);
    if pg_temp.sw(p) <> 'CREATED' then raise exception 'check 2 failed: first settlement'; end if;
    if pg_temp.sw(p) <> 'EXISTS' or pg_temp.rows_of(1) <> 1 then raise exception 'check 2 failed: repeat polling'; end if;
    select t.revision, t.status, t.informative, t.portfolio_qualified, t.p_random into rec from proracle.experiment_settlements t
      join proracle.experiment_slates s on s.id = t.slate_id where s.ticket_id = pg_temp.tid(1);
    if (rec.revision, rec.status, rec.informative, rec.portfolio_qualified, rec.p_random) <> (1, 'SETTLED', true, true, 0.05) then raise exception 'check 2 failed: stored row'; end if;

    -- 3. A corrected final is the next revision of the same slate (leg 9 becomes HOME_WIN: A has 6 and qualifies, so p = 1).
    r := pg_temp.res(1, array['DRAW','DRAW','DRAW','HOME_WIN','HOME_WIN','HOME_WIN','HOME_WIN','HOME_WIN','HOME_WIN','AWAY_WIN']);
    p := pg_temp.sp(1, r, '{"ORIGINAL": 6, "DRAWS": 9, "UNDERDOGS": 6}', false, true, 1);
    if pg_temp.sw(p) <> 'CREATED' or pg_temp.rows_of(1) <> 2 then raise exception 'check 3 failed: correction'; end if;
    if (select count(distinct slate_id) from proracle.experiment_settlements) <> 1 then raise exception 'check 3 failed: not one slate'; end if;

    -- 4. A settled slate that loses a result is PENDING (once), and settles again.
    p := pg_temp.sp(1, null, null, null, null, null, 'PENDING');
    if pg_temp.sw(p) <> 'CREATED' or pg_temp.rows_of(1) <> 3 then raise exception 'check 4 failed: pending'; end if;
    if pg_temp.sw(p) <> 'EXISTS' or pg_temp.rows_of(1) <> 3 then raise exception 'check 4 failed: pending twice'; end if;
    if pg_temp.sw(pg_temp.sp(1, r, '{"ORIGINAL": 6, "DRAWS": 9, "UNDERDOGS": 6}', false, true, 1)) <> 'CREATED' or pg_temp.rows_of(1) <> 4 then raise exception 'check 4 failed: settles again'; end if;
    if pg_temp.sw(pg_temp.sp(3, null, null, null, null, null, 'PENDING')) <> 'EXISTS' or pg_temp.rows_of(3) <> 0 then raise exception 'check 4 failed: pending for a never-settled slate stored a row'; end if;

    -- 5. Refusals, each for the stated reason and leaving nothing behind.
    r := pg_temp.res(3, outcomes_a);
    perform pg_temp.refused2('check 5 (wrong scores)', pg_temp.sp(3, r, '{"ORIGINAL": 5, "DRAWS": 7, "UNDERDOGS": 5}', true, true, 0.05), '22023', 'do not match the stored picks');
    perform pg_temp.refused2('check 5 (wrong informative flag)', pg_temp.sp(3, r, ok_scores, false, true, 0.05), '22023', 'flag does not match');
    perform pg_temp.refused2('check 5 (wrong portfolio flag)', pg_temp.sp(3, r, ok_scores, true, false, 0.05), '22023', 'flag does not match');
    perform pg_temp.refused2('check 5 (a leg missing)', pg_temp.sp(3, r - pg_temp.fid(3, 10)::text, ok_scores, true, true, 0.05), '22023', 'not exactly the slate');
    perform pg_temp.refused2('check 5 (an extra result)', pg_temp.sp(3, r || jsonb_build_object('00000000-0000-4000-8000-000000000999', jsonb_build_object('outcome', 'DRAW', 'result_id', 'x')), ok_scores, true, true, 0.05), '22023', 'not exactly the slate');
    perform pg_temp.refused2('check 5 (a bad outcome)', pg_temp.sp(3, jsonb_set(r, array[pg_temp.fid(3, 1)::text, 'outcome'], '"SIDEWAYS"'), ok_scores, true, true, 0.05), '22023', 'not exactly the slate');
    perform pg_temp.refused2('check 5 (an ineligible slate)', pg_temp.sp(2, pg_temp.res(2, outcomes_a), ok_scores, true, true, 0.05), '22023', 'only an eligible slate settles');
    perform pg_temp.refused2('check 5 (no such slate)', jsonb_set(pg_temp.sp(3, r, ok_scores, true, true, 0.05), '{slate_id}', '"00000000-0000-4000-8000-0000000fffff"'), '22023', 'only an eligible slate settles');
    perform pg_temp.refused2('check 5 (a null status)', jsonb_set(pg_temp.sp(3, r, ok_scores, true, true, 0.05), '{status}', 'null'::jsonb), '22023', 'needs a slate and a status');
    perform pg_temp.refused2('check 5 (A qualified, probability not 1)', pg_temp.sp(3, pg_temp.res(3, array['DRAW','DRAW','DRAW','HOME_WIN','HOME_WIN','HOME_WIN','HOME_WIN','HOME_WIN','HOME_WIN','AWAY_WIN']),
        '{"ORIGINAL": 6, "DRAWS": 9, "UNDERDOGS": 6}', false, true, 0.5), '22023', 'random probability is 1');
    perform pg_temp.refused2('check 5 (cutoff out of reach, probability not 0)', pg_temp.sp(3, pg_temp.res(3, array['AWAY_WIN','AWAY_WIN','AWAY_WIN','AWAY_WIN','AWAY_WIN','AWAY_WIN','AWAY_WIN','AWAY_WIN','AWAY_WIN','AWAY_WIN']),
        '{"ORIGINAL": 0, "DRAWS": 0, "UNDERDOGS": 3}', false, false, 0.5), '22023', 'out of reach');
    perform pg_temp.refused2('check 5 (an exclusion without a reason)', pg_temp.sp(3, null, null, null, null, null, 'EXCLUDED'), '22023', 'needs its reason');

    -- 6. An excluded slate is never re-admitted: the later settlement is EXISTS and adds no row.
    if pg_temp.sw(pg_temp.sp(3, null, null, null, null, null, 'EXCLUDED', 'a leg was cancelled')) <> 'CREATED' then raise exception 'check 6 failed: exclusion'; end if;
    if pg_temp.sw(pg_temp.sp(3, r, ok_scores, true, true, 0.05)) <> 'EXISTS' or pg_temp.rows_of(3) <> 1 then raise exception 'check 6 failed: re-admitted'; end if;
    if pg_temp.sw(pg_temp.sp(3, null, null, null, null, null, 'EXCLUDED', 'again')) <> 'EXISTS' or pg_temp.rows_of(3) <> 1 then raise exception 'check 6 failed: excluded twice'; end if;

    -- 7. The table constraints fire (for the constraint, not for another reason).
    failed := false;
    begin
        insert into proracle.experiment_settlements (slate_id, revision, status) select id, 99, 'SETTLED' from proracle.experiment_slates limit 1;
    exception when check_violation then failed := true; end;
    if not failed then raise exception 'check 7 failed: SETTLED without its fields'; end if;
    failed := false;
    begin
        insert into proracle.experiment_settlements (slate_id, revision, status) select id, 99, 'EXCLUDED' from proracle.experiment_slates limit 1;
    exception when check_violation then failed := true; end;
    if not failed then raise exception 'check 7 failed: EXCLUDED without a reason'; end if;
    failed := false;
    begin
        insert into proracle.experiment_settlements (slate_id, revision, status) select id, 1, 'PENDING' from proracle.experiment_slates where ticket_id = pg_temp.tid(1);
    exception when unique_violation then failed := true; end;
    if not failed then raise exception 'check 7 failed: a duplicate revision'; end if;

    -- 8. The message claim is unique per slate; the runtime role can call the function and insert, never update or delete.
    insert into proracle.experiment_slate_messages (slate_id, settlement_id)
    select t.slate_id, t.id from proracle.experiment_settlements t join proracle.experiment_slates s on s.id = t.slate_id
     where s.ticket_id = pg_temp.tid(1) order by t.revision desc limit 1;
    failed := false;
    begin
        insert into proracle.experiment_slate_messages (slate_id, settlement_id)
        select t.slate_id, t.id from proracle.experiment_settlements t join proracle.experiment_slates s on s.id = t.slate_id
         where s.ticket_id = pg_temp.tid(1) order by t.revision limit 1;
    exception when unique_violation then failed := true; end;
    if not failed then raise exception 'check 8 failed: a second claim for one slate'; end if;

    perform pg_temp.mk(4, 10, base + interval '3 hours');
    if pg_temp.w(pg_temp.payload(4, 10, base + interval '3 hours')) <> 'CREATED' then raise exception 'setup failed: slate 4'; end if;
    p := pg_temp.sp(4, pg_temp.res(4, outcomes_a), ok_scores, true, true, 0.05);
    execute 'set local role proracle_runtime';
    failed := false;
    begin update proracle.experiment_settlements set reason = 'x'; exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 8 failed: the runtime role updated a settlement'; end if;
    failed := false;
    begin delete from proracle.experiment_slate_messages; exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 8 failed: the runtime role deleted a claim'; end if;
    ans := proracle.write_experiment_settlement(p);
    execute 'reset role';
    if ans <> 'CREATED' then raise exception 'check 8 failed: the runtime role got %', ans; end if;

    raise notice 'verify_experiment_settlement: all checks passed';
end
$verify$;

rollback;
