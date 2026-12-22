import pytest

from options_math import compute_3strike_expansion


def calculate(side=1, gains=(0, 0, 0), spot_move=0, synth_move=0, dt=180, basket=600, theta=0):
    old = {k: dict(ce_mid=100, pe_mid=100, ce_delta=.5, pe_delta=-.5)
           for k in (24950, 25000, 25050)}
    now = {k: row.copy() for k, row in old.items()}
    leg, opposite = ('ce', 'pe') if side == 1 else ('pe', 'ce')
    for index, gain in zip((-1, 0, 1), gains):
        now[25000 + side * 50 * index][leg + '_mid'] += gain
    now[25000][leg + '_theta'] = theta
    now[25000][opposite + '_mid'] += gains[1] - synth_move
    return compute_3strike_expansion(
        'NIFTY', 25000 + side * spot_move, 25000, 25000, 50, side,
        now, old, basket, 600, dt,
    )


@pytest.mark.parametrize('side, option', [(1, 'CE'), (-1, 'PE')])
def test_flat_defaults_are_expansion(side, option):
    row = calculate(side)
    assert row['id'] == f'NIFTY:{option}'
    assert (row['score'], row['status'], row['best_strike']) == (88, 'EXPANSION', 'ATM-1 ONLY')


@pytest.mark.parametrize('side', [1, -1])
def test_mirrored_otm_acceleration(side):
    row = calculate(side, (8, 10, 12), 20, 20)
    assert (row['cap_itm1'], row['cap_atm'], row['cap_otm1']) == (.8, 1, 1.2)
    assert row['otm_accel'] == 1.5
    assert row['score'] == 100
    assert row['best_strike'] == 'ATM / ATM+1'


@pytest.mark.parametrize('move, status', [
    (69.9, 'SUPPRESSED'), (70, 'NEUTRAL'), (84.9, 'NEUTRAL'), (85, 'EXPANSION'),
])
def test_raw_sync_thresholds_before_rounding(move, status):
    row = calculate(1, (40, 45, 50), 100, move)
    assert row['score'] >= 75
    assert row['status'] == status


def test_compression_overrides_neutral_score():
    row = calculate(1, (4, 5, 6), 20, 12, basket=579)
    assert 45 <= row['score'] < 75
    assert row['basket_chg_pct'] == -3.5
    assert row['best_strike'] == 'SKIP (SUPPRESSED)'


def test_elapsed_time_only_scales_spot_guard():
    assert calculate(spot_move=5, synth_move=3, dt=210)['synth_sync'] == 1
    assert calculate(spot_move=5, synth_move=3, dt=150)['synth_sync'] == .6


def test_theta_uses_three_minutes_of_daily_cost():
    row = calculate(gains=(2, 2, 2), spot_move=5, synth_move=5, theta=-240)
    assert row['cap_atm'] == 1.0
    assert row['cap_otm1'] == .8


@pytest.mark.parametrize('gain, score, status', [
    (2, 44, 'SUPPRESSED'), (3, 45, 'NEUTRAL'),
    (44, 74, 'NEUTRAL'), (46, 75, 'EXPANSION'),
])
def test_score_boundaries(gain, score, status):
    row = calculate(gains=(gain, gain, gain), spot_move=100, synth_move=100, basket=577)
    assert (row['score'], row['status']) == (score, status)
