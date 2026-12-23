import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
const { PGlite } = await import(process.env.PGLITE_MODULE_URL || '@electric-sql/pglite');
const db = new PGlite();
try {
  await db.exec('create role anon; create role authenticated; create role service_role bypassrls');
  for (const name of ['20261222_option_expansion_state', '20261223_option_expansion_jev', '20261223_option_expansion_jev',
    '20261224_option_expansion_ready', '20261224_option_expansion_ready']) {
    await db.exec(await readFile(new URL('../../migrations/' + name + '.sql', import.meta.url), 'utf8'));
  }
  await db.exec('set role anon');
  await assert.rejects(db.query('select forecast from option_expansion_state'), /permission denied/);
  await db.exec('reset role; set role service_role');
  await db.exec(`insert into option_expansion_state values
    ('NIFTY:CE','NIFTY','CE',88,'EXPANSION','emerald','ATM',1,0,.7,.7,.7,1,'2026-12-22 04:05Z',null)`);
  const ready = {
    inference_status: 'READY', forecast_source: 'DASHBOARD', regime: 'BUILDING',
    observed_at: '2026-12-22T09:35:00+05:30', predicted_at: '2026-12-22T04:05:01Z',
    expires_at: '2026-12-22T04:15:00Z', horizon_minutes: 10, expansion_probability: .8, readiness_score: 75,
  };
  const write = forecast => db.query('update option_expansion_state set forecast=$1::jsonb', [JSON.stringify(forecast)]);
  for (const invalid of [
    {expansion_probability:12}, {expansion_probability:-.1}, {expansion_probability:'0.7'},
    {expansion_probability:null}, {regime:'UNKNOWN'}, {regime:undefined}, {horizon_minutes:5},
    {forecast_source:'SIGNAL'}, {readiness_score:-1}, {readiness_score:101}, {readiness_score:'60'},
    {observed_at:'2026-12-22T04:05:01Z'}, {predicted_at:undefined}, {predicted_at:ready.expires_at},
    {predicted_at:'2026-12-22T04:04:59Z'}, {predicted_at:'2026-12-22T04:05:01'},
    {predicted_at:'2026-02-30T04:05:01Z'}, {expires_at:ready.predicted_at},
  ]) await assert.rejects(write({...ready, ...invalid}), /constraint|date\/time|timestamp/);
  await write({inference_status:'UNAVAILABLE'});
  await write({...ready, expansion_probability:0, readiness_score:null});
  await write({...ready, expansion_probability:1, readiness_score:100});
  await write(ready);
  await assert.rejects(db.exec("update option_expansion_state set forecast = '{}'"), /constraint/);
  await db.exec("update option_expansion_state set updated_at = '2026-12-22 04:00Z', forecast=null");
  const read = async () => (await db.query('select forecast from option_expansion_state')).rows[0].forecast;
  assert.equal((await read()).inference_status, 'READY');
  await db.exec("update option_expansion_state set updated_at = '2026-12-22 04:10Z'");
  assert.equal(await read(), null);
} finally {
  await db.close();
}
