-- Follow-up to 20261223_option_expansion_jev.sql. No row rewrites.
-- If existing READY data is invalid, validation aborts the transaction.
begin;
alter table public.option_expansion_state
    drop constraint if exists option_expansion_ready_payload;
alter table public.option_expansion_state
    add constraint option_expansion_ready_payload check (
      forecast is null or forecast->>'inference_status' <> 'READY' or (
        forecast->>'forecast_source' = 'DASHBOARD'
        and forecast->'horizon_minutes' = '10'::jsonb
        and forecast->>'regime' in ('COMPRESSED','BUILDING','EXPANDING','EXHAUSTING','INDETERMINATE')
        and jsonb_typeof(forecast->'expansion_probability') = 'number'
        and (forecast->>'expansion_probability')::numeric between 0 and 1
        and (forecast->>'readiness_score' is null or (
            jsonb_typeof(forecast->'readiness_score') = 'number'
            and (forecast->>'readiness_score')::numeric between 0 and 100
        ))
        and forecast->>'observed_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]{1,6})?(Z|[+-][0-9]{2}:[0-5][0-9])$'
        and forecast->>'predicted_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]{1,6})?(Z|[+-][0-9]{2}:[0-5][0-9])$'
        and forecast->>'expires_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]{1,6})?(Z|[+-][0-9]{2}:[0-5][0-9])$'
        and (forecast->>'observed_at')::timestamptz = updated_at
        and (forecast->>'expires_at')::timestamptz = updated_at + interval '10 minutes'
        and (forecast->>'predicted_at')::timestamptz >= updated_at
        and (forecast->>'predicted_at')::timestamptz < updated_at + interval '10 minutes'
      ) is true
    );
commit;

select conname, convalidated
from pg_constraint
where conrelid = 'public.option_expansion_state'::regclass
  and conname = 'option_expansion_ready_payload';
