-- Run via psql against a disposable local Supabase database after `supabase db reset --local`.
-- Verifies the luck snapshots migration (20261206000000): the table is append-only for every role (the
-- restricted runtime role reads and inserts; service_role reads only; anon and authenticated see nothing;
-- nobody updates, deletes or truncates), a second row with the same input_digest is refused, a payload that
-- is not an object or is over 30,000 characters is refused, a bad digest is refused, and the newest row is
-- found by computed_at. Rolls back everything it writes. Any failed expectation raises an exception and
-- stops psql (use -v ON_ERROR_STOP=1).
begin;

do $verify$
declare
    d1 constant text := repeat('a', 64);
    d2 constant text := repeat('b', 64);
    n int;
    refused boolean;
begin
    -- 1. Grants as intended ------------------------------------------------------------------------
    if has_any_column_privilege('anon', 'proracle.luck_snapshots', 'SELECT')
       or has_any_column_privilege('authenticated', 'proracle.luck_snapshots', 'SELECT')
       or has_any_column_privilege('anon', 'proracle.luck_snapshots', 'INSERT')
       or has_any_column_privilege('authenticated', 'proracle.luck_snapshots', 'INSERT') then
        raise exception 'anon or authenticated can reach proracle.luck_snapshots';
    end if;
    if not has_table_privilege('service_role', 'proracle.luck_snapshots', 'SELECT')
       or has_any_column_privilege('service_role', 'proracle.luck_snapshots', 'INSERT')
       or has_any_column_privilege('service_role', 'proracle.luck_snapshots', 'UPDATE')
       or has_table_privilege('service_role', 'proracle.luck_snapshots', 'DELETE')
       or has_table_privilege('service_role', 'proracle.luck_snapshots', 'TRUNCATE') then
        raise exception 'service_role must have select and nothing else on proracle.luck_snapshots';
    end if;
    if not has_table_privilege('proracle_runtime', 'proracle.luck_snapshots', 'SELECT')
       or not has_table_privilege('proracle_runtime', 'proracle.luck_snapshots', 'INSERT')
       or has_any_column_privilege('proracle_runtime', 'proracle.luck_snapshots', 'UPDATE')
       or has_table_privilege('proracle_runtime', 'proracle.luck_snapshots', 'DELETE')
       or has_table_privilege('proracle_runtime', 'proracle.luck_snapshots', 'TRUNCATE') then
        raise exception 'proracle_runtime must have select and insert only on proracle.luck_snapshots';
    end if;
    if not (select relrowsecurity from pg_class where oid = 'proracle.luck_snapshots'::regclass) then
        raise exception 'row level security is off on proracle.luck_snapshots';
    end if;

    -- 2. The runtime role inserts and reads; constraints fire ---------------------------------------
    execute 'set local role proracle_runtime';
    insert into proracle.luck_snapshots (input_digest, payload) values (d1, '{"version": 1}'::jsonb);
    if (select count(*) from proracle.luck_snapshots where input_digest = d1) <> 1 then
        raise exception 'runtime role cannot read its own snapshot';
    end if;

    refused := false;
    begin
        insert into proracle.luck_snapshots (input_digest, payload) values (d1, '{"version": 2}'::jsonb);
    exception when unique_violation then refused := true;
    end;
    if not refused then raise exception 'a second snapshot with the same input digest was accepted'; end if;

    refused := false;
    begin
        insert into proracle.luck_snapshots (input_digest, payload) values (d2, '[1, 2]'::jsonb);
    exception when check_violation then refused := true;
    end;
    if not refused then raise exception 'a payload that is not an object was accepted'; end if;

    refused := false;
    begin
        insert into proracle.luck_snapshots (input_digest, payload)
        values (d2, jsonb_build_object('text', repeat('x', 31000)));
    exception when check_violation then refused := true;
    end;
    if not refused then raise exception 'an oversize payload was accepted'; end if;

    refused := false;
    begin
        insert into proracle.luck_snapshots (input_digest, payload) values ('not-a-digest', '{}'::jsonb);
    exception when check_violation then refused := true;
    end;
    if not refused then raise exception 'a malformed input digest was accepted'; end if;

    refused := false;
    begin
        update proracle.luck_snapshots set payload = '{}'::jsonb where input_digest = d1;
    exception when insufficient_privilege then refused := true;
    end;
    if not refused then raise exception 'the runtime role could update a snapshot'; end if;

    refused := false;
    begin
        delete from proracle.luck_snapshots where input_digest = d1;
    exception when insufficient_privilege then refused := true;
    end;
    if not refused then raise exception 'the runtime role could delete a snapshot'; end if;
    execute 'reset role';

    -- 3. service_role reads the newest row and cannot write -----------------------------------------
    insert into proracle.luck_snapshots (input_digest, payload, computed_at)
    values (d2, '{"version": 1, "newest": true}'::jsonb, now() + interval '1 minute');
    execute 'set local role service_role';
    select count(*) into n from proracle.luck_snapshots;
    if n <> 2 then raise exception 'service_role sees % snapshots, expected 2', n; end if;
    if (select payload ->> 'newest' from proracle.luck_snapshots order by computed_at desc limit 1) <> 'true' then
        raise exception 'the newest snapshot is not found by computed_at';
    end if;
    refused := false;
    begin
        insert into proracle.luck_snapshots (input_digest, payload) values (repeat('c', 64), '{}'::jsonb);
    exception when insufficient_privilege then refused := true;
    end;
    if not refused then raise exception 'service_role could insert a snapshot'; end if;
    execute 'reset role';

    -- 4. anon sees nothing -------------------------------------------------------------------------
    execute 'set local role anon';
    refused := false;
    begin
        perform 1 from proracle.luck_snapshots;
    exception when insufficient_privilege then refused := true;
    end;
    if not refused then raise exception 'anon could read proracle.luck_snapshots'; end if;
    execute 'reset role';

    raise notice 'verify_luck_snapshots: all expectations met';
end
$verify$;

rollback;
select 'verify_luck_snapshots: done' as result;
