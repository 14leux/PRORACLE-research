-- Run only to remove this migration. Refuse to discard captured data.
begin;
do $$
begin
 if exists(select 1 from proracle.market_configs) or exists(select 1 from proracle.market_portfolios)
    or exists(select 1 from proracle.market_settlements) or exists(select 1 from proracle.market_messages) then
  raise exception 'market tables contain data; rollback refused';
 end if;
end $$;
drop function if exists proracle.write_market_portfolio(jsonb);
drop table if exists proracle.market_messages;
drop table if exists proracle.market_settlements;
drop table if exists proracle.market_portfolios;
drop table if exists proracle.market_configs;
drop function if exists proracle.market_config_guard();
notify pgrst, 'reload schema';
commit;
