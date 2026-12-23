import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
const { PGlite } = await import(process.env.PGLITE_MODULE_URL || '@electric-sql/pglite');
const db = new PGlite();
try {
  await db.exec('create role anon; create role authenticated; create role service_role bypassrls');
  for (const name of ['20261222_option_expansion_state', '20261223_option_expansion_jev', '20261223_option_expansion_jev']) {
    await db.exec(await readFile(new URL('../../migrations/' + name + '.sql', import.meta.url), 'utf8'));
  }
  await db.exec('set role anon');
  await assert.rejects(db.query('select forecast from option_expansion_state'), /permission denied/);
  await db.exec('reset role; set role service_role');
  await db.exec(`insert into option_expansion_state values
    ('NIFTY:CE','NIFTY','CE',88,'EXPANSION','emerald','ATM',1,0,.7,.7,.7,1,'2026-12-22 04:05Z','{"inference_status":"READY"}')`);
  await assert.rejects(db.exec("update option_expansion_state set forecast = '{}'"), /constraint/);
  await db.exec("update option_expansion_state set updated_at = '2026-12-22 04:00Z', forecast=null");
  const read = async () => (await db.query('select forecast from option_expansion_state')).rows[0].forecast;
  assert.equal((await read()).inference_status, 'READY');
  await db.exec("update option_expansion_state set updated_at = '2026-12-22 04:10Z'");
  assert.equal(await read(), null);
} finally {
  await db.close();
}
