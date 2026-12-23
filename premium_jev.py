"""One bounded System One assessment for a public NIFTY CE/PE snapshot."""
import json
import math
import os
from datetime import datetime, timedelta

from typesafe_sdk import Choice, Noul, RetryPolicy, Score, TypeSafeClient

from oi_watch_context import IST
from system_one import PINNED_JEV_MODEL

REGIMES = {
    'COMPRESSED': 'Subdued premium response and participation.',
    'BUILDING': 'Improving participation ahead of an established move.',
    'EXPANDING': 'Measured premium gains with participation.',
    'EXHAUSTING': 'Previous gains are slowing or facing opposing structure.',
    'INDETERMINATE': 'Evidence is insufficient or conflicting.',
}
AXES = {
    'release': 'release from recent premium compression',
    'pressure': 'spot pressure favourable to this option',
    'structure': 'support from nearby open interest (OI does not prove writer intent)',
    'participation': 'measured premium participation across the three strikes',
    'room': 'room before opposing OI concentrations within the supplied strikes',
}
UNAVAILABLE = {'inference_status': 'UNAVAILABLE'}


def now():
    return datetime.now(IST)


def questions():
    result = {}
    for side in ('CE', 'PE'):
        result[side] = Noul(instructions=(
            f'Using only this snapshot, will the frozen ATM {side} premium touch its upper '
            'price before its lower price in the next ten minutes? No touch means no. '
            'Keep strike and expiry fixed. Use midpoint or last trade if no bid/ask.'))
        result[side + '_regime'] = Choice(
            instructions=f'Classify the observed {side} premium regime independently.',
            criteria=REGIMES)
        for key, axis in AXES.items():
            result[side + '_' + key] = Score(
                instructions=f'For {side} premium expansion, assess {axis}. Do not assume missing evidence.',
                criteria=['Missing or opposing evidence', 'Weak support', 'Mixed evidence',
                          'Clear support', 'Strong consistent support across strikes'])
    return result


def bounded(value, maximum):
    if type(value) not in (float, int) or not 0 <= value <= maximum:
        raise ValueError('invalid typed assessment')
    return value


def comparable_quote(current, previous, leg):
    source = current[leg + '_source']
    return source != 'crossed' and source == previous[leg + '_source']


def assess(at, expiry, atm, spot, old_spot, prior_seconds, current, previous, chain, quality):
    points = float(os.getenv('JEV_PREMIUM_POINTS', '2'))
    fraction = float(os.getenv('JEV_PREMIUM_FRACTION', '.03'))
    if not (0 < points < math.inf and 0 < fraction < 1):
        raise ValueError('invalid research thresholds')
    strikes = []
    for strike, quote in current.items():
        row = {'strike': strike}
        for leg in ('ce', 'pe'):
            source = quote[leg + '_source']
            comparable = comparable_quote(quote, previous[strike], leg)
            if not comparable:
                flags = quality[leg.upper()]
                flags.update(favourable_movement=False, fallback_derived=True)
                if strike == atm:
                    flags['measured_movement'] = False
            row[leg] = dict(price=quote[leg + '_mid'], source=source,
                            prior=previous[strike][leg + '_mid'] if comparable else None,
                            oi=chain[strike].get(leg + '_oi'))
        strikes.append(row)
    state = dict(symbol='NIFTY', observed_at=at.isoformat(), expiry=str(expiry), atm=atm,
                 spot=spot, prior_spot=old_spot, prior_seconds=prior_seconds, strikes=strikes)
    for side in ('CE', 'PE'):
        price = current[atm][side.lower() + '_mid']
        move = max(points, price * fraction)
        state[side] = dict(reference=price, upper=price + move, lower=max(0, price - move))
    json.dumps(state, allow_nan=False)
    with TypeSafeClient(model=os.getenv('TYPESAFE_MODEL') or PINNED_JEV_MODEL,
                        retry=RetryPolicy(max_retries=0), timeout=6) as client:
        result = client.system_one(state=state, questions=questions(), timeout=6)
    predicted = now()
    end = at + timedelta(minutes=10)
    if not at <= predicted < end:
        raise ValueError('prediction outside observation window')
    has_oi = all(row[leg]['oi'] is not None for row in strikes for leg in ('ce', 'pe'))
    forecasts = {}
    for side in ('CE', 'PE'):
        try:
            probability = bounded(result.nouls[side].noul, 1)
            regime = result.choices[side + '_regime'].choice
            if regime not in REGIMES:
                raise ValueError('unknown regime')
            scores = [bounded(result.scores[side + '_' + key].score, 4) for key in AXES]
            key = side.lower() + '_mid'
            change = current[atm][key] - previous[atm][key]
            evidence = [f'NIFTY changed by {spot - old_spot:+.2f} points over {prior_seconds:.0f} seconds.']
            if quality[side]['measured_movement']:
                evidence.insert(0, f'ATM premium changed by {change:+.2f} points over {prior_seconds:.0f} seconds.')
            forecasts[side] = dict(
                inference_status='READY', forecast_source='DASHBOARD', observed_at=at.isoformat(),
                predicted_at=predicted.isoformat(), expires_at=end.isoformat(), horizon_minutes=10,
                reference_strike=atm, expiry=str(expiry), **state[side],
                expansion_probability=probability, regime=regime,
                readiness_score=round(sum(scores) * 25 / len(scores)) if has_oi else None,
                evidence=evidence, data_quality=quality[side])
        except (AttributeError, TypeError, KeyError, ValueError):
            forecasts[side] = UNAVAILABLE
    return forecasts
