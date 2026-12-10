-- Rolls back 20261212000000_proracle_experiment_settlement.sql: drops the settlement function and its two tables.
-- Nothing else changes: the experiment slates, entries and picks stay as they are.
-- Refuses when either table holds rows unless run with  -v allow_data_loss=1.
-- Run:  psql -v ON_ERROR_STOP=1 [-v allow_data_loss=1] -f supabase/tests/rollback_experiment_settlement.sql

\if :{?allow_data_loss}
select set_config('proracle.allow_data_loss', 'on', false);
\endif

begin;

do $guard$
declare
    t text;
    n bigint;
begin
    if coalesce(current_setting('proracle.allow_data_loss', true), '') = 'on' then
        return;
    end if;
    foreach t in array array['experiment_slate_messages', 'experiment_settlements'] loop
        if to_regclass('proracle.' || t) is not null then
            execute format('select count(*) from proracle.%I', t) into n;
            if n > 0 then
                raise exception 'rollback refused, proracle.% holds % row(s) (add -v allow_data_loss=1 to accept that)', t, n;
            end if;
        end if;
    end loop;
end
$guard$;

drop function if exists proracle.write_experiment_settlement(jsonb);
drop table if exists proracle.experiment_slate_messages;
drop table if exists proracle.experiment_settlements;

notify pgrst, 'reload schema';
commit;

select 'rollback_experiment_settlement: done' as result;
