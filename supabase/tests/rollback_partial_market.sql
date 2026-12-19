-- DRAFT rollback: refuse data loss. Execute only after independent validation.
begin;
do $$ begin
 if exists(select 1 from proracle.partial_market_portfolios) or
    exists(select 1 from proracle.partial_market_settlements) or
    exists(select 1 from proracle.partial_market_messages) then
   raise exception 'partial market data exists; rollback refused';
 end if;
 if exists(select 1 from proracle.intake_ticket_rows where source_position is not null)
    or exists(select 1 from proracle.intake_tickets where kind='TICKET' and (rows_kept>20 or rows_matched>20))
    or exists(select 1 from proracle.intake_ticket_rows where read_kind='TICKET' and position>20)
    or exists(select 1 from proracle.tickets where fixture_count>20)
    or exists(select 1 from proracle.ticket_fixtures where position>20) then
   raise exception 'new positions or expanded tickets exist; rollback refused';
 end if;
end $$;
drop trigger if exists guard_market_intake_cohort on proracle.market_portfolios;
drop trigger if exists guard_market_intake_cohort on proracle.partial_market_portfolios;
drop function if exists proracle.guard_market_intake_cohort();
drop function proracle.write_partial_market_portfolio(jsonb);
drop table proracle.partial_market_messages;
drop table proracle.partial_market_settlements;
drop table proracle.partial_market_portfolios;
drop index if exists proracle.intake_ticket_rows_source_position_idx;
alter table proracle.intake_ticket_rows drop constraint if exists intake_ticket_rows_source_position_check;
alter table proracle.intake_ticket_rows drop column if exists source_position;
alter table proracle.intake_ticket_rows add constraint intake_ticket_rows_ticket_position_check
 check (read_kind='SLATE' or position<=20);
alter table proracle.intake_tickets drop constraint if exists intake_tickets_ticket_limits_check;
alter table proracle.intake_tickets add constraint intake_tickets_ticket_limits_check
 check (kind='SLATE' or (rows_kept<=20 and rows_matched<=20));
alter table proracle.tickets drop constraint if exists tickets_fixture_count_check;
alter table proracle.tickets add constraint tickets_fixture_count_check check (fixture_count between 1 and 20);
alter table proracle.ticket_fixtures drop constraint if exists ticket_fixtures_position_check;
alter table proracle.ticket_fixtures add constraint ticket_fixtures_position_check check (position between 1 and 20);
notify pgrst, 'reload schema';
commit;
