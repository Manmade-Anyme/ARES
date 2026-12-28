-- TASK-100: Single-row NIFTY market context (IV behavior & holistic non-cancelling OI walls).
-- Read via Relay BFF only. No Realtime publication needed.
begin;

create table if not exists public.nifty_market_context (
    id text primary key check (id = 'NIFTY'),
    symbol text not null check (symbol = 'NIFTY'),
    session_date date not null,
    expiry_date date,
    spot numeric not null check (spot > 0),
    iv_state jsonb not null check (
        jsonb_typeof(iv_state) = 'object'
        and octet_length(iv_state::text) <= 4096
    ),
    -- 385 1-minute points in Postgres jsonb::text (with spacing) stays under 44 KiB.
    iv_series jsonb not null check (
        jsonb_typeof(iv_series) = 'array'
        and octet_length(iv_series::text) <= 45056
    ),
    oi_walls jsonb not null check (
        jsonb_typeof(oi_walls) = 'object'
        and octet_length(oi_walls::text) <= 16384
    ),
    summary jsonb not null check (
        jsonb_typeof(summary) = 'object'
        and octet_length(summary::text) <= 4096
    ),
    updated_at timestamptz not null
);

-- Publisher-only recovery state, up to 375 minutes x 10 promotions.
alter table public.nifty_market_context
    add column if not exists wall_history jsonb not null default '[]'::jsonb
    check (
        jsonb_typeof(wall_history) = 'array'
        and jsonb_array_length(wall_history) <= 3750
        and octet_length(wall_history::text) <= 655360
    );

alter table public.nifty_market_context enable row level security;
revoke all on public.nifty_market_context from public, anon, authenticated;
grant select, insert, update on public.nifty_market_context to service_role;

-- Keep the first committed snapshot per minute, including during overlapping restarts.
create or replace function public.guard_nifty_market_context_observation()
returns trigger language plpgsql set search_path = '' as $$
begin
    if new.updated_at < date_trunc('minute', old.updated_at, 'Asia/Kolkata') + interval '1 minute' then
        -- A silent skip would leave the losing publisher with uncommitted history.
        raise exception using errcode = 'PT409', message = 'Market context minute already published';
    end if;
    return new;
end;
$$;

revoke all on function public.guard_nifty_market_context_observation() from public, anon, authenticated;
drop trigger if exists guard_nifty_market_context_observation on public.nifty_market_context;
create trigger guard_nifty_market_context_observation
before update on public.nifty_market_context
for each row execute function public.guard_nifty_market_context_observation();

notify pgrst, 'reload schema';
commit;

select table_name,
       has_table_privilege('anon', 'public.nifty_market_context', 'select') as anon_can_read,
       has_table_privilege('service_role', 'public.nifty_market_context', 'update') as service_can_update
from information_schema.tables
where table_schema = 'public' and table_name = 'nifty_market_context';
