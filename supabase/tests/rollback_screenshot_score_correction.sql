-- Rolls back 20261226000000_proracle_screenshot_score_correction.sql: screenshot scores become insert-only again.
-- No data changes. Run:  psql -v ON_ERROR_STOP=1 -f supabase/tests/rollback_screenshot_score_correction.sql

begin;

drop policy if exists proracle_runtime_update_screenshot_results on proracle.jackpot_found_results;
revoke update (home_score, away_score, outcome, recorded_at) on table proracle.jackpot_found_results
    from proracle_runtime, service_role;

notify pgrst, 'reload schema';
commit;

select 'rollback_screenshot_score_correction: done' as result;
