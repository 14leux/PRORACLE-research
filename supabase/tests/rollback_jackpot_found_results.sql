-- Rolls back 20261225000000_proracle_jackpot_found_results.sql: drops the found results and their log.
-- Nothing else changes. Refuses when a table holds rows unless run with  -v allow_data_loss=1.
-- Run:  psql -v ON_ERROR_STOP=1 [-v allow_data_loss=1] -f supabase/tests/rollback_jackpot_found_results.sql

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
    foreach t in array array['jackpot_found_results', 'jackpot_result_log'] loop
        if to_regclass('proracle.' || t) is not null then
            execute format('select count(*) from proracle.%I', t) into n;
            if n > 0 then
                raise exception 'rollback refused, proracle.% holds % row(s) (add -v allow_data_loss=1 to accept that)', t, n;
            end if;
        end if;
    end loop;
end
$guard$;

drop table if exists proracle.jackpot_found_results;
drop table if exists proracle.jackpot_result_log;

notify pgrst, 'reload schema';
commit;

select 'rollback_jackpot_found_results: done' as result;
