-- Latest paired snapshot, read via Relay only. No Realtime publication needed.
create table if not exists public.option_expansion_state (
    id text primary key,
    symbol text not null,
    option_type text not null check (option_type in ('CE', 'PE')),
    score integer not null check (score between 0 and 100),
    status text not null check (status in ('EXPANSION', 'NEUTRAL', 'SUPPRESSED')),
    border_color text not null check (border_color in ('emerald', 'amber', 'rose')),
    best_strike text not null check (best_strike in ('ATM / ATM+1', 'ATM-1 ONLY', 'ATM', 'SKIP (SUPPRESSED)')),
    synth_sync numeric(5,2) not null,
    basket_chg_pct numeric not null,
    cap_itm1 numeric(5,2) not null,
    cap_atm numeric(5,2) not null,
    cap_otm1 numeric(5,2) not null,
    otm_accel numeric not null,
    updated_at timestamptz not null,
    check (id = symbol || ':' || option_type)
);
alter table public.option_expansion_state enable row level security;
revoke all on public.option_expansion_state from public, anon, authenticated;
grant select, insert, update on public.option_expansion_state to service_role;
