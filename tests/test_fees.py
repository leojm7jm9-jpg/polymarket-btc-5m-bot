from poly_btc5m.fees import calculate_fee, taker_fee_per_share
from poly_btc5m.models import FeeSchedule


def test_taker_fee_peaks_at_half():
    sched = FeeSchedule(rate=0.05, exponent=1.0, taker_only=True)
    fee_50 = taker_fee_per_share(0.50, sched)
    fee_10 = taker_fee_per_share(0.10, sched)
    fee_90 = taker_fee_per_share(0.90, sched)
    assert abs(fee_50 - 0.0125) < 1e-9
    assert abs(fee_10 - 0.0045) < 1e-9
    assert abs(fee_10 - fee_90) < 1e-9
    assert fee_50 > fee_10


def test_maker_fee_is_zero_when_taker_only():
    sched = FeeSchedule(rate=0.05, exponent=1.0, taker_only=True)
    assert calculate_fee(10.0, 0.50, is_maker=True, schedule=sched) == 0.0
    assert abs(calculate_fee(10.0, 0.50, is_maker=False, schedule=sched) - 0.125) < 1e-9
