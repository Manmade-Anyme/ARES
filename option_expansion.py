"""Read-only NIFTY chain observer. All times are exchange local (IST)."""
import asyncio
import logging
import os
from collections import deque
from datetime import time, timedelta
from math import isfinite
from postgrest.exceptions import APIError
from postgrest.types import ReturnMethod

import premium_jev

from options_math import compute_3strike_expansion

logger = logging.getLogger(__name__)


def _positive(value):
    return value is not None and isfinite(value) and value > 0


def _quotes(chain, strikes, *, basket_only=False):
    quotes = {}
    for strike in strikes:
        row = chain.get(strike)
        if not row:
            return None
        quote = {}
        for leg in ('ce', 'pe'):
            bid, ask = row.get(leg + '_bid'), row.get(leg + '_ask')
            has_book = _positive(bid) and _positive(ask)
            mid = (bid + ask) / 2 if has_book else row.get(leg + '_ltp')
            if not _positive(mid):
                return None
            quote[leg + '_mid'] = mid
            quote[leg + '_source'] = ('midpoint' if bid <= ask else 'crossed') if has_book else 'ltp'
            if not basket_only:
                delta = row.get(leg + '_delta')
                theta = row.get(leg + '_theta') or 0.0
                if delta is None or not isfinite(delta) or not isfinite(theta):
                    return None
                quote[leg + '_delta'] = delta
                quote[leg + '_theta'] = theta
        quotes[strike] = quote
    return quotes


def _basket(quotes):
    return sum(q['ce_mid'] + q['pe_mid'] for q in quotes.values())


class ExpansionPublisher:
    def __init__(self):
        self.history = deque(maxlen=360)
        self.published = None
        self.attempts = deque(maxlen=2)
        self.pending = None
        self.legacy = False
        self.inference_failed = False
        self.prepared = None

    def observe(self, at, rows, step, db):
        if not rows or not time(9, 15) <= at.time() < time(15, 30):
            return
        spot, expiry = rows[0].get('underlying_spot'), rows[0].get('expiry_date')
        if rows[0].get('spot_from_chain') is not True or not _positive(spot) or not expiry:
            return
        if self.history and at <= self.history[-1][0]:
            return
        while self.history and at - self.history[0][0] > timedelta(seconds=330):
            self.history.popleft()
        chain = {r['strike']: r for r in rows if r.get('expiry_date') == expiry}
        self.history.append((at, expiry, spot, chain))
        bucket = at.replace(minute=at.minute - at.minute % 5, second=0, microsecond=0)
        if at - bucket >= timedelta(minutes=2) or self.attempts.count(bucket) >= 2:
            return
        if bucket == self.published or (self.pending and not self.pending.done()):
            return
        if self.prepared and self.prepared[0] == bucket:
            self.attempts.append(bucket)
            self.pending = asyncio.create_task(self._publish(db, self.prepared[1], bucket))
            return

        def near(seconds):
            candidates = [(abs((at - t).total_seconds() - seconds), t, s, c)
                          for t, e, s, c in self.history if e == expiry]
            distance, t, s, c = min(candidates)
            return (t, s, c) if distance <= 30 else None

        three, five = near(180), near(300)
        if not three or not five:
            return
        atm = round(spot / step) * step
        strikes = (atm - step, atm, atm + step)
        current = _quotes(chain, strikes)
        previous = _quotes(three[2], strikes)
        baseline = _quotes(five[2], strikes, basket_only=True)
        if not current or not previous or not baseline:
            return
        quality = {'CE': {}, 'PE': {}}
        prior_seconds = (at - three[0]).total_seconds()
        pair = [dict(compute_3strike_expansion(
            'NIFTY', spot, three[1], atm, step, side, current, previous,
            _basket(current), _basket(baseline), prior_seconds,
            quality=quality['CE' if side == 1 else 'PE'],
        ), updated_at=at.isoformat()) for side in (1, -1)]
        # Both scores use the three-minute ATM synthetic and five-minute basket.
        # Keep direct premium measurements, but withhold directional copy if
        # either shared comparison mixes quote sources or uses a crossed book.
        if any(not premium_jev.comparable_quote(current[k], past[k], leg)
               for past, keys in ((previous, (atm,)), (baseline, strikes))
               for k in keys for leg in ('ce', 'pe')):
            for flags in quality.values():
                flags['fallback_derived'] = True
        self.attempts.append(bucket)
        snapshot = (at, expiry, atm, spot, three[1], prior_seconds, current, previous,
                    {k: {name: chain[k].get(name) for name in ('ce_oi', 'pe_oi')} for k in strikes}, quality)
        self.pending = asyncio.create_task(self._prepare(db, pair, bucket, snapshot))

    async def _prepare(self, db, pair, bucket, snapshot):
        at = snapshot[0]
        forecasts = {}
        if (not self.legacy and os.getenv('JEV_PREMIUM_ENABLED', '').lower() in ('1', 'true')
                and os.getenv('TYPESAFE_API_KEY', '').strip() and at.weekday() < 5
                and at.time() <= time(15, 20)):
            try:
                forecasts = await asyncio.wait_for(
                    asyncio.to_thread(premium_jev.assess, *snapshot), timeout=8)
                self.inference_failed = False
            except Exception as exc:
                if not self.inference_failed:
                    logger.warning('Premium forecast unavailable (%s)', type(exc).__name__)
                self.inference_failed = True
        for row in pair:
            row['forecast'] = forecasts.get(row['option_type'], premium_jev.UNAVAILABLE)
        self.prepared = (bucket, pair)
        await self._publish(db, pair, bucket)

    def _write(self, db, pair):
        table = db.table('option_expansion_state')
        if not self.legacy:
            try:
                table.upsert(pair, returning=ReturnMethod.minimal).execute()
                return
            except APIError as exc:
                if exc.code not in ('PGRST204', '42703') or 'forecast' not in str(exc):
                    raise
                self.legacy = True
                logger.warning('Premium forecast column unavailable until migration and restart')
        math = [{k: v for k, v in row.items() if k != 'forecast'} for row in pair]
        table.upsert(math, returning=ReturnMethod.minimal).execute()

    async def _publish(self, db, pair, bucket):
        try:
            await asyncio.to_thread(self._write, db, pair)
            self.published = bucket
        except Exception as exc:
            logger.warning("Option expansion publish failed (%s)", type(exc).__name__)
