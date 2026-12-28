import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const { PGlite } = await import(process.env.PGLITE_MODULE_URL || '@electric-sql/pglite');
const db = new PGlite();
try {
  await db.exec('create role anon; create role authenticated; create role service_role bypassrls');
  const migration = await readFile(new URL('../../migrations/20261228_nifty_market_context.sql', import.meta.url), 'utf8');
  await db.exec(migration);
  await db.exec(migration);
  await db.exec('set role service_role');
  const write = (time, spot) => db.query(`
    insert into public.nifty_market_context
      (id, symbol, session_date, spot, iv_state, iv_series, oi_walls, summary, updated_at)
    values ('NIFTY', 'NIFTY', '2026-12-28', $2, '{}', '[]', '{}', '{}', $1)
    on conflict (id) do update set spot = excluded.spot, updated_at = excluded.updated_at
    returning id`, [time, spot]);
  const spot = async () => (await db.query('select spot::int from public.nifty_market_context')).rows[0].spot;

  await write('2026-12-28T10:20:05+05:30', 24500);
  for (const time of ['04:50:59.999', '04:50:05', '04:49:59']) {
    await assert.rejects(write('2026-12-28T' + time + 'Z', 24600), { code: 'PT409' });
  }
  assert.equal(await spot(), 24500);
  await write('2026-12-28T10:21:00+05:30', 24550);
  assert.equal(await spot(), 24550);
  console.log('Market context keeps the first write per minute and accepts the next minute');
} finally {
  await db.close();
}
