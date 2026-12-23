-- Run once in the trading project after 20261222_option_expansion_state.sql.
-- The existing primary key, RLS and service-role permissions cover the new column.
begin;
alter table public.option_expansion_state
    add column if not exists forecast jsonb;
alter table public.option_expansion_state
    drop constraint if exists option_expansion_forecast_shape;
alter table public.option_expansion_state
    add constraint option_expansion_forecast_shape check (
      forecast is null or (
        jsonb_typeof(forecast) = 'object'
        and octet_length(forecast::text) <= 2048
        and coalesce(forecast->>'inference_status','') in
          ('PENDING','PROCESSING','READY','UNAVAILABLE','EXPIRED')
      )
    );
alter table public.option_expansion_state enable row level security;
revoke all on public.option_expansion_state from public, anon, authenticated;
grant select, insert, update on public.option_expansion_state to service_role;

-- Never replace a more recent pair with a delayed write. A legacy writer
-- that advances the observation must not carry a previous forecast forward.
create or replace function public.guard_expansion_observation()
returns trigger language plpgsql set search_path = '' as $$
begin
    if new.updated_at < old.updated_at then
        return null;
    end if;
    if new.updated_at > old.updated_at and new.forecast = old.forecast
       and old.forecast->>'inference_status' <> 'UNAVAILABLE' then
        new.forecast := null;
    end if;
    return new;
end;
$$;
revoke all on function public.guard_expansion_observation() from public, anon, authenticated;
drop trigger if exists guard_expansion_observation on public.option_expansion_state;
create trigger guard_expansion_observation before update on public.option_expansion_state
for each row execute function public.guard_expansion_observation();
notify pgrst, 'reload schema';
commit;

select column_name, data_type,
       has_table_privilege('anon', 'public.option_expansion_state', 'select') as anon_can_read,
       has_table_privilege('service_role', 'public.option_expansion_state', 'update') as service_can_update
from information_schema.columns
where table_schema='public' and table_name='option_expansion_state' and column_name='forecast';
