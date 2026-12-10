-- Rollback for the write-ticket migration (20261210000000): removes the function only. No table, column, view,
-- grant or row is touched, so no data can be lost. After it, the adapter's fallback keeps writing tickets with
-- the old three requests. Run against a DATABASE COPY first, never straight against production.
--
--   psql -X -v ON_ERROR_STOP=1 -f supabase/tests/rollback_write_ticket.sql
begin;

drop function if exists proracle.write_ticket(jsonb, jsonb, jsonb);

notify pgrst, 'reload schema';

commit;
