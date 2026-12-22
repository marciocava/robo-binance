from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from robo_binance import backtest, config
from robo_binance.strategy import H1, Bar, Params, evaluate, position_value, resistances

T0 = datetime(2026, 12, 1, tzinfo=UTC)
FREE = Params(fee=0, slippage=0)


def bar(i, close=100.0, high=None, low=None, volume=10.0, open_=100.0, step=H1):
    high = max(open_, close) + 1 if high is None else high
    low = min(open_, close) - 1 if low is None else low
    return Bar(T0 + i * step, open_, high, low, close, volume)


def flat(n=30):
    return [bar(i) for i in range(n)]


def test_breakout_with_volume_enters():
    bars = [*flat(), bar(30, close=102, volume=20)]
    d = evaluate(bars, 30, H1, FREE)
    assert d.accepted and d.volume_ratio == 2
    assert d.sl == pytest.approx(1.5 * 2 / 102) and d.tp == pytest.approx(2 * d.sl)


def test_no_breakout_and_low_volume():
    assert evaluate([*flat(), bar(30, close=100.9, volume=99)], 30, H1, FREE) is None
    d = evaluate([*flat(), bar(30, close=102, volume=14)], 30, H1, FREE)
    assert not d.accepted and "volume baixo" in d.reason


def test_target_goes_before_the_nearest_resistance():
    old_top = [bar(0), bar(1, high=106), *(bar(i) for i in range(2, 30))]
    d = evaluate([*old_top, bar(30, close=102, volume=20)], 30, H1, FREE)
    assert d.accepted and 102 * (1 + d.tp) == pytest.approx(106 * 0.9995)
    free = evaluate([*old_top, bar(30, close=102, volume=20)], 30, H1, replace(FREE, use_levels=False))
    assert free.tp == pytest.approx(2 * free.sl)


def test_fees_can_make_the_trade_not_worth_it():
    bars = [*flat(), bar(30, close=102, volume=20)]
    d = evaluate(bars, 30, H1, Params(fee=0.01))
    assert not d.accepted and "não compensa" in d.reason


def test_resistance_needs_the_next_hour_closed():
    step = timedelta(minutes=5)
    bars = [bar(i, step=step) for i in range(48)]
    bars[18] = replace(bars[18], high=110)  # topo na segunda hora
    assert resistances(bars, 30, step) == []  # a terceira hora ainda não fechou
    assert resistances(bars, 35, step) == [110]


def test_decision_ignores_the_future():
    bars = [*flat(), bar(30, close=102, volume=20)]
    future = [*bars, bar(31, close=500, high=900), bar(32)]
    assert evaluate(bars, 30, H1, FREE) == evaluate(future, 30, H1, FREE)


def test_position_size_counts_fees_and_respects_the_maximum():
    p = Params()
    value = position_value(0.01, p, 10, 1000)
    assert value * (0.01 + 2 * p.fee + 2 * p.slippage) == pytest.approx(10)
    assert position_value(0.001, p, 10, 1000) == 1000


# ---------------- backtest ----------------


def sim(after, p=FREE, sl=0.02, tp=0.04):
    return backtest.simulate([bar(0), *after], 0, sl, tp, p, 100)[0]


def test_backtest_exits():
    assert sim([bar(1, high=105, low=97)]).reason == "stop"  # os dois no mesmo candle: conta o stop
    win = sim([bar(1, high=101, low=99), bar(2, high=105, low=99)])
    assert win.reason == "alvo" and win.result == pytest.approx(4)
    gap = sim([bar(1, high=101, low=99), bar(2, open_=95, high=96, low=94, close=95)])
    assert gap.exit == 95 and gap.result == pytest.approx(-5)
    assert backtest.simulate([bar(0), bar(1)], 0, 0.5, 0.5, FREE, 100) is None  # não fechou: não conta


def test_backtest_charges_fees():
    t = sim([bar(1, high=105, low=99)], replace(FREE, fee=0.001))
    assert t.result == pytest.approx(4 - 0.1 - 0.104)


def test_backtest_trailing_only_moves_after_the_candle_closes():
    p = replace(FREE, trail=True)
    t = sim([bar(1, high=103, low=99), bar(2, open_=102, high=103, low=100.5)], p)
    assert t.reason == "stop móvel" and t.exit == pytest.approx(101) and t.exit_ts == T0 + 2 * H1


def test_resample():
    bars = [bar(i, step=timedelta(minutes=5), volume=1) for i in range(24)]
    hours = backtest.resample(bars, H1)
    assert [b.volume for b in hours] == [12, 12] and hours[1].ts == T0 + H1


# ---------------- configuração ----------------


def test_config():
    cfg = config.load({})
    assert not cfg.auto and cfg.timeframe == "1h" and cfg.params.use_levels
    assert config.load({"ROBO_AUTO": "on"}).auto
    for bad in (
        {"ROBO_AUTO": "talvez"},
        {"ROBO_TIMEFRAME": "3m"},
        {"ROBO_RISCO_USDT": "-1"},
        {"ROBO_RISCO_USDT": "nan"},
    ):
        with pytest.raises(ValueError):
            config.load(bad)
