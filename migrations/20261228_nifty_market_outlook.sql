-- TASK-108: Versioned, service-role-only NIFTY 15-minute Jev Market Outlook.
-- Read via Relay BFF admin-only GET /api/ares?scope=market-outlook.
-- Shadow rows (shadow = true, released = false) must never be exposed to clients.
begin;

create table if not exists public.nifty_market_outlook (
    id bigint generated always as identity primary key,
    model_version text not null,
    symbol text not null default 'NIFTY' check (symbol = 'NIFTY'),
    observed_at timestamptz not null,
    spot_at timestamptz not null,
    chain_received_at timestamptz not null,
    predicted_at timestamptz not null,
    deadline timestamptz not null check (deadline = observed_at + interval '15 minutes'),
    spot numeric not null check (spot > 0),
    distance_points numeric not null check (distance_points > 0),
    down numeric not null check (down >= 0 and down <= 1),
    middle numeric not null check (middle >= 0 and middle <= 1),
    up numeric not null check (up >= 0 and up <= 1),
    stage text not null check (stage in ('QUIET', 'EARLY', 'BUILDING', 'UNDERWAY')),
    highlight boolean not null default false,
    range jsonb check (
        range is null
        or (jsonb_typeof(range) = 'object' and octet_length(range::text) <= 512)
    ),
    reason text check (reason is null or char_length(reason) <= 500),
    released boolean not null default false,
    shadow boolean not null default true,
    inference_status text not null default 'READY' check (
        inference_status in ('READY', 'COMPLETED', 'SUCCEEDED', 'RELEASED')
    ),
    features jsonb check (
        features is null
        or (jsonb_typeof(features) = 'object' and octet_length(features::text) <= 32768)
    ),
    endpoint_spot numeric check (endpoint_spot is null or endpoint_spot > 0),
    endpoint_outcome text check (
        endpoint_outcome is null or endpoint_outcome in ('DOWN', 'MIDDLE', 'UP', 'UNRESOLVED')
    ),
    created_at timestamptz not null default now(),
    constraint nifty_market_outlook_model_obs_unique unique (model_version, observed_at),
    constraint nifty_market_outlook_no_released_shadow check (not (released and shadow)),
    constraint nifty_market_outlook_valid_prediction_window check (
        predicted_at >= observed_at and predicted_at < deadline
    )
);

create index if not exists idx_nifty_market_outlook_observed_at
    on public.nifty_market_outlook (observed_at desc);

create index if not exists idx_nifty_market_outlook_latest_released
    on public.nifty_market_outlook (observed_at desc)
    where released = true and shadow = false;

alter table public.nifty_market_outlook enable row level security;
revoke all on public.nifty_market_outlook from public, anon, authenticated;
grant select, insert, update on public.nifty_market_outlook to service_role;
grant usage, select on sequence public.nifty_market_outlook_id_seq to service_role;

notify pgrst, 'reload schema';
commit;

select table_name,
       has_table_privilege('anon', 'public.nifty_market_outlook', 'select') as anon_can_read,
       has_table_privilege('service_role', 'public.nifty_market_outlook', 'insert') as service_can_insert
from information_schema.tables
where table_schema = 'public' and table_name = 'nifty_market_outlook';
