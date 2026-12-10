-- Run via psql against a disposable local Supabase database after `supabase db reset --local`.
-- Verifies the experiment-freeze migration (20261211000000). Rolls back everything it writes.
-- Any failed expectation raises an exception and stops psql (use -v ON_ERROR_STOP=1).
--
-- Proves: the functions are SECURITY INVOKER with a pinned search_path and execute only for the two roles that
-- write tickets; the runtime roles can read the kill switch but cannot write it, and cannot update or delete any
-- experiment row; the switch defaults to OFF and is read as of the ticket's stored frozen_at (not now); a fault in
-- the middle of a write leaves nothing, and the retry creates exactly one slate; a repeat call returns EXISTS; a
-- payload that does not copy the stored arm A, moves the freeze time, names another prediction, drops the entries
-- or names a non-screenshot ticket is refused (each for the stated reason, not for an unrelated one); repeats,
-- alias-key repeats and repeats of a slate frozen while OFF are recorded but never eligible; overlapping slates
-- stay distinct and record their shared fixtures; an eligible slate frozen before activation is ineligible; an
-- ineligible slate keeps its legs and has no entries; the table constraints fire; the runtime role can call it.
-- The concurrent-run proof needs several sessions, so it is not in this single-session script
-- (proved separately by an end-to-end run with eight concurrent writers; see the pull request).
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

-- The call must fail with this SQLSTATE and a message containing this text, and must leave nothing behind.
create function pg_temp.refused(p_label text, p jsonb, p_state text, p_text text) returns void language plpgsql as $f$
declare
    before_rows bigint := (select count(*) from proracle.experiment_slates) + (select count(*) from proracle.experiment_slate_legs)
                          + (select count(*) from proracle.experiment_entries) + (select count(*) from proracle.experiment_entry_picks)
                          + (select count(*) from proracle.experiment_activation);
    after_rows bigint;
begin
    begin
        perform pg_temp.w(p);
    exception when others then
        if sqlstate <> p_state or position(p_text in sqlerrm) = 0 then
            raise exception '% failed for the wrong reason: % %', p_label, sqlstate, sqlerrm;
        end if;
        select (select count(*) from proracle.experiment_slates) + (select count(*) from proracle.experiment_slate_legs)
             + (select count(*) from proracle.experiment_entries) + (select count(*) from proracle.experiment_entry_picks)
             + (select count(*) from proracle.experiment_activation) into after_rows;
        if after_rows <> before_rows then
            raise exception '% left rows behind', p_label;
        end if;
        return;
    end;
    raise exception '% did not raise', p_label;
end
$f$;

do $verify$
declare
    base constant timestamptz := date_trunc('hour', now()) - interval '20 days';
    p jsonb; answer text; n int; failed boolean; rec record;
begin
    -- 1. SECURITY INVOKER, pinned search_path, who may execute, who may write what.
    foreach answer in array array['proracle.write_experiment(jsonb,jsonb,jsonb,jsonb)', 'proracle.experiment_switch_state(timestamptz)'] loop
        if (select pr.prosecdef from pg_proc pr where pr.oid = answer::regprocedure) then
            raise exception 'check 1 failed: % is SECURITY DEFINER', answer;
        end if;
        if not exists (select 1 from pg_proc pr where pr.oid = answer::regprocedure and pr.proconfig @> array['search_path=pg_catalog, pg_temp']) then
            raise exception 'check 1 failed: search_path of % is not pinned', answer;
        end if;
        if has_function_privilege('anon', answer, 'execute') or has_function_privilege('authenticated', answer, 'execute')
           or has_function_privilege('public', answer, 'execute') then
            raise exception 'check 1 failed: anon, authenticated or PUBLIC can execute %', answer;
        end if;
        if not has_function_privilege('proracle_runtime', answer, 'execute') or not has_function_privilege('service_role', answer, 'execute') then
            raise exception 'check 1 failed: a runtime role cannot execute %', answer;
        end if;
    end loop;
    foreach answer in array array['proracle_runtime', 'service_role'] loop
        if has_table_privilege(answer, 'proracle.experiment_switch_log', 'insert') or has_table_privilege(answer, 'proracle.experiment_switch_log', 'update')
           or has_table_privilege(answer, 'proracle.experiment_switch_log', 'delete') or not has_table_privilege(answer, 'proracle.experiment_switch_log', 'select') then
            raise exception 'check 1 failed: % can write the kill switch or cannot read it', answer;
        end if;
    end loop;
    foreach answer in array array['experiment_activation', 'experiment_slates', 'experiment_slate_legs', 'experiment_entries', 'experiment_entry_picks'] loop
        if has_table_privilege('proracle_runtime', 'proracle.' || answer, 'update') or has_table_privilege('proracle_runtime', 'proracle.' || answer, 'delete')
           or has_table_privilege('proracle_runtime', 'proracle.' || answer, 'truncate') or not has_table_privilege('proracle_runtime', 'proracle.' || answer, 'insert')
           or has_table_privilege('anon', 'proracle.' || answer, 'select') or has_table_privilege('authenticated', 'proracle.' || answer, 'select') then
            raise exception 'check 1 failed: wrong privileges on %', answer;
        end if;
    end loop;

    -- 2. The switch defaults to OFF: nothing is written, nothing is back-filled.
    perform pg_temp.mk(1, 10, base + interval '1 hour');
    if proracle.experiment_switch_state(base + interval '1 hour') <> 'OFF' then raise exception 'check 2 failed: default is not OFF'; end if;
    if pg_temp.w(pg_temp.payload(1, 10, base + interval '1 hour')) <> 'SWITCH_OFF' then raise exception 'check 2 failed: OFF did not stop the write'; end if;
    if (select count(*) from proracle.experiment_slates) <> 0 then raise exception 'check 2 failed: a slate exists while the switch is OFF'; end if;

    -- The switch history: ON at base, OFF at base+10h, ON at base+20h.
    insert into proracle.experiment_switch_log (changed_at, state, note) values
        (base, 'ON', 'verify'), (base + interval '10 hours', 'OFF', 'verify'), (base + interval '20 hours', 'ON', 'verify');
    if proracle.experiment_switch_state(base - interval '1 second') <> 'OFF' or proracle.experiment_switch_state(base) <> 'ON'
       or proracle.experiment_switch_state(base + interval '9 hours') <> 'ON' or proracle.experiment_switch_state(base + interval '10 hours') <> 'OFF'
       or proracle.experiment_switch_state(base + interval '19 hours') <> 'OFF' or proracle.experiment_switch_state(base + interval '21 hours') <> 'ON' then
        raise exception 'check 2 failed: switch state at a time is wrong';
    end if;

    -- 3. State is read as of the stored frozen_at, never now (now() is long after the last ON row).
    perform pg_temp.mk(2, 10, base - interval '1 hour');
    perform pg_temp.mk(3, 10, base + interval '11 hours');
    if pg_temp.w(pg_temp.payload(2, 10, base - interval '1 hour')) <> 'SWITCH_OFF' then raise exception 'check 3 failed: a ticket frozen before ON was written'; end if;
    if pg_temp.w(pg_temp.payload(3, 10, base + interval '11 hours')) <> 'SWITCH_OFF' then raise exception 'check 3 failed: a ticket frozen while OFF was written'; end if;
    if (select count(*) from proracle.experiment_slates) <> 0 then raise exception 'check 3 failed: a slate exists for a ticket frozen while OFF'; end if;

    -- 4. A ticket frozen while ON is written, once. Activation is recorded. A repeat call is EXISTS.
    perform pg_temp.mk(4, 10, base + interval '2 hours');
    p := pg_temp.payload(4, 10, base + interval '2 hours');
    if pg_temp.w(p) <> 'CREATED' then raise exception 'check 4 failed: not CREATED'; end if;
    if (select count(*) from proracle.experiment_slate_legs) <> 10 then raise exception 'check 4 failed: legs'; end if;
    if (select count(*) from proracle.experiment_entries) <> 2 then raise exception 'check 4 failed: entries'; end if;
    if (select count(*) from proracle.experiment_entry_picks) <> 20 then raise exception 'check 4 failed: picks'; end if;
    if (select count(*) from proracle.experiment_activation where activated_at = base + interval '2 hours' and ticket_id = pg_temp.tid(4)) <> 1 then
        raise exception 'check 4 failed: activation';
    end if;
    if (select count(*) from proracle.experiment_slates
         where eligibility_status = 'ELIGIBLE' and kill_switch_state = 'ON' and activation_at = base + interval '2 hours'
           and original_count = 10 and covered_count = 10 and frozen_at = base + interval '2 hours') <> 1 then
        raise exception 'check 4 failed: slate row';
    end if;
    if pg_temp.w(p) <> 'EXISTS' then raise exception 'check 4 failed: second call is not EXISTS'; end if;
    if (select count(*) from proracle.experiment_entry_picks) <> 20 then raise exception 'check 4 failed: EXISTS changed rows'; end if;
    -- an existing slate is EXISTS even when the switch is OFF by now
    begin
        insert into proracle.experiment_switch_log (changed_at, state, note) values (clock_timestamp(), 'OFF', 'verify later');
        if pg_temp.w(p) <> 'EXISTS' then raise exception 'check 4 failed: EXISTS after the switch went OFF'; end if;
        raise exception 'undo' using errcode = 'ZZ999';  -- the log is append-only, so undo with a subtransaction
    exception when sqlstate 'ZZ999' then null;
    end;

    -- 5. A fault in the middle leaves nothing; the retry creates exactly one slate.
    perform pg_temp.mk(5, 10, base + interval '3 hours');
    p := pg_temp.payload(5, 10, base + interval '3 hours');
    perform pg_temp.refused('check 5 (a bad pick row)', jsonb_set(p, '{picks,17,pick}', '"SIDEWAYS"'), '23514', 'violates check constraint');
    if pg_temp.w(p) <> 'CREATED' then raise exception 'check 5 failed: the retry was not CREATED'; end if;
    if (select count(*) from proracle.experiment_slates) <> 2 then raise exception 'check 5 failed: retry did not give exactly one slate'; end if;
    if (select count(*) from proracle.experiment_activation) <> 1 then raise exception 'check 5 failed: activation changed'; end if;

    -- 6. A payload that does not copy the stored arm A, moves the freeze time, names another prediction, drops the
    --    entries or names a non-screenshot ticket is refused whole, for the stated reason.
    perform pg_temp.mk(6, 10, base + interval '4 hours');
    p := pg_temp.payload(6, 10, base + interval '4 hours');
    perform pg_temp.refused('check 6 (a pick that is not arm A)',
        jsonb_set(jsonb_set(p, '{picks,3,a_pick}', '"AWAY_WIN"'), '{picks,3,pick}', '"AWAY_WIN"'), '22023', 'does not copy the stored arm A');
    perform pg_temp.refused('check 6 (a moved freeze time)',
        jsonb_set(p, '{slate,frozen_at}', to_jsonb(pg_temp.z(base + interval '4 hours' + interval '1 second'))), '22023', 'stored frozen_at');
    perform pg_temp.refused('check 6 (another prediction)',
        jsonb_set(p, '{picks,2,source_prediction_id}', to_jsonb(pg_temp.fid(504, 4001)::text)), '22023', 'does not copy the stored arm A');
    perform pg_temp.refused('check 6 (no entries)', jsonb_set(p, '{entries}', '[]'::jsonb), '22023', 'exactly the DRAWS and UNDERDOGS entries');
    perform pg_temp.refused('check 6 (unknown ticket)',
        jsonb_set(p, '{slate,ticket_id}', to_jsonb(pg_temp.fid(8, 1)::text)), '22023', 'not a stored screenshot ticket');
    insert into proracle.tickets (id, ticket_date, ticket_kind, design_version, seed, pool_size, fixture_count, frozen_at)
    values (pg_temp.fid(9, 1), (base at time zone 'utc')::date, 'SIMULATED', 'sim-v9', 'vx-sim', 10, 10, base + interval '4 hours');
    perform pg_temp.refused('check 6 (a simulated ticket)',
        jsonb_set(p, '{slate,ticket_id}', to_jsonb(pg_temp.fid(9, 1)::text)), '22023', 'not a stored screenshot ticket');
    perform pg_temp.refused('check 6 (a status that is not allowed)',
        jsonb_set(p, '{slate,eligibility_status}', '"REPEAT"'), '22023', 'needs ticket_id');

    -- 7. A re-upload of the same slate (same fixtures, new ticket) is a REPEAT: kept with legs, no entries, never eligible.
    perform pg_temp.mk(10, 10, base + interval '5 hours', 4);
    if pg_temp.w(pg_temp.payload(10, 10, base + interval '5 hours', 4)) <> 'CREATED' then raise exception 'check 7 failed: repeat not recorded'; end if;
    select s.id, s.eligibility_status, s.eligibility_reason into rec from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(10);
    if rec.eligibility_status <> 'REPEAT' then raise exception 'check 7 failed: status % reason %', rec.eligibility_status, rec.eligibility_reason; end if;
    if exists (select 1 from proracle.experiment_entries where slate_id = rec.id) then raise exception 'check 7 failed: a repeat has entries'; end if;
    if (select count(*) from proracle.experiment_slate_legs where slate_id = rec.id) <> 10 then raise exception 'check 7 failed: a repeat lost its legs'; end if;

    -- 8. Overlapping slates stay distinct (both eligible) and the second records the shared fixtures.
    perform pg_temp.mk(11, 10, base + interval '6 hours');
    if pg_temp.w(pg_temp.payload(11, 10, base + interval '6 hours')) <> 'CREATED' then raise exception 'check 8 failed: first slate'; end if;
    perform pg_temp.mk(12, 10, base + interval '7 hours');
    p := pg_temp.payload(12, 10, base + interval '7 hours');
    -- legs 1 to 3 of the second slate name fixtures that the first slate also holds (the keys of the two slates stay different)
    p := jsonb_set(p, '{legs,0,fixture_id}', to_jsonb(pg_temp.fid(11, 1)::text));
    p := jsonb_set(p, '{legs,1,fixture_id}', to_jsonb(pg_temp.fid(11, 2)::text));
    p := jsonb_set(p, '{legs,2,fixture_id}', to_jsonb(pg_temp.fid(11, 3)::text));
    if pg_temp.w(p) <> 'CREATED' then raise exception 'check 8 failed: overlapping slate not written'; end if;
    select s.eligibility_status, s.shared_fixtures into rec from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(12);
    if rec.eligibility_status <> 'ELIGIBLE' or jsonb_array_length(rec.shared_fixtures) <> 1
       or (rec.shared_fixtures -> 0 ->> 'ticket_id')::uuid <> pg_temp.tid(11)
       or jsonb_array_length(rec.shared_fixtures -> 0 -> 'fixture_ids') <> 3 then
        raise exception 'check 8 failed: overlap %, shared %', rec.eligibility_status, rec.shared_fixtures;
    end if;

    -- 9. An ineligible slate (one leg did not map) keeps its legs and has no entries.
    perform pg_temp.mk(13, 10, base + interval '8 hours');
    p := pg_temp.payload(13, 10, base + interval '8 hours', null, 'INELIGIBLE', 'incomplete coverage 9/10', 9, true, base + interval '13 hours');
    if pg_temp.w(p) <> 'CREATED' then raise exception 'check 9 failed: ineligible slate not recorded'; end if;
    select s.id, s.eligibility_status, s.eligibility_reason, s.original_count, s.covered_count into rec from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(13);
    if (rec.eligibility_status, rec.eligibility_reason, rec.original_count, rec.covered_count) <> ('INELIGIBLE', 'incomplete coverage 9/10', 10, 9) then
        raise exception 'check 9 failed: row is %', rec;
    end if;
    if (select count(*) from proracle.experiment_slate_legs where slate_id = rec.id) <> 10 or exists (select 1 from proracle.experiment_entries where slate_id = rec.id) then
        raise exception 'check 9 failed: legs or entries wrong';
    end if;

    -- 10. A later, fully mapped upload of the same printed slate (same alias key, other dedup key) is ineligible.
    perform pg_temp.mk(14, 10, base + interval '9 hours', 13);
    if pg_temp.w(pg_temp.payload(14, 10, base + interval '9 hours', 13, 'ELIGIBLE', null, null, false, base + interval '13 hours')) <> 'CREATED' then raise exception 'check 10 failed'; end if;
    select s.eligibility_status, s.eligibility_reason into rec from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(14);
    if (rec.eligibility_status, rec.eligibility_reason) <> ('INELIGIBLE', 'repeat of an incomplete slate') then
        raise exception 'check 10 failed: % %', rec.eligibility_status, rec.eligibility_reason;
    end if;
    if exists (select 1 from proracle.experiment_entries e join proracle.experiment_slates s on s.id = e.slate_id where s.ticket_id = pg_temp.tid(14)) then
        raise exception 'check 10 failed: a repeat of an incomplete slate has entries';
    end if;

    -- 11. A slate already stored by a ticket frozen while OFF (it has no slate row) makes a later upload of it a repeat.
    perform pg_temp.mk(15, 10, base + interval '12 hours');
    perform pg_temp.mk(16, 10, base + interval '22 hours', 15);
    if pg_temp.w(pg_temp.payload(16, 10, base + interval '22 hours', 15)) <> 'CREATED' then raise exception 'check 11 failed'; end if;
    select s.eligibility_status, s.eligibility_reason into rec from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(16);
    if (rec.eligibility_status, rec.eligibility_reason) <> ('REPEAT', 'repeat of a slate frozen before activation') then
        raise exception 'check 11 failed: % %', rec.eligibility_status, rec.eligibility_reason;
    end if;

    -- 12. An eligible slate frozen before the activation instant (but while ON) is ineligible.
    perform pg_temp.mk(17, 10, base + interval '1 hour');
    if pg_temp.w(pg_temp.payload(17, 10, base + interval '1 hour')) <> 'CREATED' then raise exception 'check 12 failed'; end if;
    select s.eligibility_status, s.eligibility_reason into rec from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(17);
    if (rec.eligibility_status, rec.eligibility_reason) <> ('INELIGIBLE', 'frozen before activation') then
        raise exception 'check 12 failed: % %', rec.eligibility_status, rec.eligibility_reason;
    end if;

    -- 13. Table constraints fire (for the constraint named, not another reason).
    failed := false;
    begin
        insert into proracle.experiment_entries (slate_id, entry, changes_made, eligible_count)
        select s.id, 'DRAWS', 4, 10 from proracle.experiment_slates s limit 1;
    exception when check_violation then failed := position('changes_made' in sqlerrm) > 0; end;
    if not failed then raise exception 'check 13 failed: four changes were accepted'; end if;
    failed := false;
    begin
        insert into proracle.experiment_entry_picks (entry_id, position, fixture_id, pick, a_pick, changed, change_type, rank, in_eligible_set, source_prediction_id, p_home, p_draw, p_away, odds_received_at)
        select e.id, 11, pg_temp.fid(4, 1), 'HOME_WIN', 'HOME_WIN', true, 'team_to_draw', 1, true, pg_temp.fid(504, 4001), .5, .3, .2, now()
          from proracle.experiment_entries e limit 1;
    exception when check_violation then failed := position('experiment_entry_picks_check' in sqlerrm) > 0 or position('check constraint' in sqlerrm) > 0; end;
    if not failed then raise exception 'check 13 failed: a change that changes nothing was accepted'; end if;
    failed := false;
    begin
        insert into proracle.experiment_slates (ticket_id, intake_id, design_version, original_count, rejected_count, covered_count, frozen_at,
               eligibility_status, eligibility_reason, dedup_key, alias_key, normaliser_version, odds_received_at, kill_switch_state)
        values (pg_temp.tid(1), pg_temp.iid(1), 'lt-v1', 10, 0, 9, base, 'ELIGIBLE', null, 'k', 'a', 'lt-norm-v1', base, 'ON');
    exception when check_violation then failed := true; end;
    if not failed then raise exception 'check 13 failed: an eligible slate with incomplete coverage was accepted'; end if;
    failed := false;
    begin
        insert into proracle.experiment_slates (ticket_id, intake_id, design_version, original_count, rejected_count, covered_count, frozen_at,
               eligibility_status, eligibility_reason, dedup_key, alias_key, normaliser_version, odds_received_at, kill_switch_state)
        values (pg_temp.tid(1), pg_temp.iid(1), 'lt-v1', 10, 0, 10, base, 'ELIGIBLE', null, 'k', 'a', 'lt-norm-v1', base, 'OFF');
    exception when check_violation then failed := true; end;
    if not failed then raise exception 'check 13 failed: a slate written with the switch OFF was accepted'; end if;

    -- 15. An eligible slate needs every leg OK; a null status is refused for the stated reason; the switch log is append-only;
    --     the later of two uploads of one slate, written first because the earlier ticket's write failed, is still eligible
    --     (a ticket frozen while ON is owed a write, so it is not a repeat of "a slate frozen before activation").
    perform pg_temp.mk(21, 10, base + interval '24 hours');
    p := pg_temp.payload(21, 10, base + interval '24 hours');
    perform pg_temp.refused('check 15 (an eligible slate with a leg that is not OK)', jsonb_set(p, '{legs,0,leg_status}', '"UNMAPPED"'), '22023', 'every leg OK');
    perform pg_temp.refused('check 15 (a null status)', jsonb_set(p, '{slate,eligibility_status}', 'null'::jsonb), '22023', 'the slate needs');
    failed := false;
    begin update proracle.experiment_switch_log set note = 'edited'; exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 15 failed: the switch log was updated'; end if;
    failed := false;
    begin delete from proracle.experiment_switch_log; exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 15 failed: the switch log was deleted from'; end if;
    perform pg_temp.mk(22, 10, base + interval '25 hours');             -- frozen ON, its experiment write "failed"
    perform pg_temp.mk(23, 10, base + interval '26 hours', 22);          -- a later upload of the same fixtures
    if pg_temp.w(pg_temp.payload(23, 10, base + interval '26 hours', 22)) <> 'CREATED' then raise exception 'check 15 failed: later upload'; end if;
    select s.eligibility_status into rec from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(23);
    if rec.eligibility_status <> 'ELIGIBLE' then raise exception 'check 15 failed: a later upload written first is %', rec.eligibility_status; end if;
    if pg_temp.w(pg_temp.payload(22, 10, base + interval '25 hours')) <> 'CREATED' then raise exception 'check 15 failed: retried earlier ticket'; end if;
    select s.eligibility_status, s.eligibility_reason into rec from proracle.experiment_slates s where s.ticket_id = pg_temp.tid(22);
    if rec.eligibility_status <> 'REPEAT' then raise exception 'check 15 failed: the retried earlier ticket is % (one eligible slate per printed slate)', rec.eligibility_status; end if;

    -- 14. The runtime role can call the function and read the switch, and cannot write the switch or change a row.
    perform pg_temp.mk(18, 10, base + interval '23 hours');
    p := pg_temp.payload(18, 10, base + interval '23 hours');
    execute 'set local role proracle_runtime';
    failed := false;
    begin insert into proracle.experiment_switch_log (state, note) values ('ON', 'x'); exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 14 failed: the runtime role wrote the kill switch'; end if;
    failed := false;
    begin update proracle.experiment_slates set eligibility_reason = 'x'; exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 14 failed: the runtime role updated a slate'; end if;
    failed := false;
    begin delete from proracle.experiment_entry_picks; exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 14 failed: the runtime role deleted picks'; end if;
    if proracle.experiment_switch_state(base + interval '21 hours') <> 'ON' then raise exception 'check 14 failed: the runtime role cannot read the switch'; end if;
    answer := proracle.write_experiment(p -> 'slate', p -> 'legs', p -> 'entries', p -> 'picks');
    execute 'reset role';
    if answer <> 'CREATED' then raise exception 'check 14 failed: the runtime role got %', answer; end if;
    select count(*) into n from proracle.experiment_slates where eligibility_status = 'ELIGIBLE';
    if n <> 6 then raise exception 'check 14 failed: expected 6 eligible slates (tickets 4, 5, 11, 12, 23, 18), got %', n; end if;
    raise notice 'verify_experiment_freeze: all checks passed';
end
$verify$;

rollback;
