-- PRORACLE: let a later results screenshot replace a misread score.
-- jackpot_found_results stays insert-only for web rows. The score columns (never the card, match number or source)
-- become updatable, and the runtime role's policy covers screenshot rows only. service_role bypasses row level
-- security, so the bot also filters its update on source = 'screenshot'. Nothing is deleted.
-- Rollback: supabase/tests/rollback_screenshot_score_correction.sql

grant update (home_score, away_score, outcome, recorded_at) on table proracle.jackpot_found_results
    to proracle_runtime, service_role;

drop policy if exists proracle_runtime_update_screenshot_results on proracle.jackpot_found_results;
create policy proracle_runtime_update_screenshot_results on proracle.jackpot_found_results
    for update to proracle_runtime using (source = 'screenshot') with check (source = 'screenshot');

notify pgrst, 'reload schema';
