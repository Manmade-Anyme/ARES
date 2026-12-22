"""Read-only NIFTY chain observer. All times are exchange local (IST)."""
import asyncio
import logging
from collections import deque
from datetime import time, timedelta
from math import isfinite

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
            mid = (bid + ask) / 2 if _positive(bid) and _positive(ask) else row.get(leg + '_ltp')
            if not _positive(mid):
                return None
            quote[leg + '_mid'] = mid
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
        bucket = at.replace(second=0, microsecond=0) - timedelta(minutes=(at.minute - 5) % 10)
        if at - bucket >= timedelta(minutes=2) or self.attempts.count(bucket) >= 2:
            return
        if bucket == self.published or (self.pending and not self.pending.done()):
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
        pair = [dict(compute_3strike_expansion(
            'NIFTY', spot, three[1], atm, step, side, current, previous,
            _basket(current), _basket(baseline), (at - three[0]).total_seconds(),
        ), updated_at=at.isoformat()) for side in (1, -1)]
        self.attempts.append(bucket)
        self.pending = asyncio.create_task(self._publish(db, pair, bucket))

    async def _publish(self, db, pair, bucket):
        try:
            await asyncio.to_thread(lambda: db.table('option_expansion_state').upsert(pair).execute())
            self.published = bucket
        except Exception as exc:
            logger.warning("Option expansion publish failed (%s)", type(exc).__name__)
