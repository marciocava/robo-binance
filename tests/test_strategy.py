from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from robo_binance import backtest, config
from robo_binance.strategy import H1, Bar, Params, evaluate, levels, position_value

T0 = datetime(2026, 12, 1, tzinfo=UTC)
FREE = Params(fee=0, slippage=0)
BOTH = replace(FREE, short=True)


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
    assert levels(bars, 30, step, "buy") == []  # a terceira hora ainda não fechou
    assert levels(bars, 35, step, "buy") == [110]


def test_decision_ignores_the_future():
    bars = [*flat(), bar(30, close=102, volume=20)]
    future = [*bars, bar(31, close=500, high=900), bar(32)]
    assert evaluate(bars, 30, H1, FREE) == evaluate(future, 30, H1, FREE)


def mirror(bars):
    """O mesmo desenho de cabeça para baixo, em torno de 100."""
    return [Bar(b.ts, 200 - b.open, 200 - b.low, 200 - b.high, 200 - b.close, b.volume) for b in bars]


def test_sell_is_the_mirror_of_the_buy():
    bars = [bar(0), bar(1, high=106), *(bar(i) for i in range(2, 30)), bar(30, close=102, volume=20)]
    up, down = evaluate(bars, 30, H1, BOTH), evaluate(mirror(bars), 30, H1, BOTH)
    assert (up.side, down.side) == ("buy", "sell") and up.accepted and down.accepted
    assert down.sl * 98 == pytest.approx(up.sl * 102)  # mesma distância em pontos
    assert 98 * (1 - down.tp) == pytest.approx(94 * 1.0005)  # sai antes do suporte
    assert "suporte" in down.reason
    assert evaluate(mirror(bars), 30, H1, FREE) is None  # no Spot não vende


def test_position_size_counts_fees_and_respects_the_maximum():
    p = Params()
    value = position_value(0.01, p, 10, 1000)
    assert value * (0.01 + 2 * p.fee + 2 * p.slippage) == pytest.approx(10)
    assert position_value(0.001, p, 10, 1000) == 1000


# ---------------- backtest ----------------


def sim(after, p=FREE, sl=0.02, tp=0.04, side="buy"):
    return backtest.simulate([bar(0), *after], 0, side, sl, tp, p, 100)[0]


def test_backtest_exits():
    assert sim([bar(1, high=105, low=97)]).reason == "stop"  # os dois no mesmo candle: conta o stop
    win = sim([bar(1, high=101, low=99), bar(2, high=105, low=99)])
    assert win.reason == "alvo" and win.result == pytest.approx(4)
    gap = sim([bar(1, high=101, low=99), bar(2, open_=95, high=96, low=94, close=95)])
    assert gap.exit == 95 and gap.result == pytest.approx(-5)
    assert backtest.simulate([bar(0), bar(1)], 0, "buy", 0.5, 0.5, FREE, 100) is None  # não fechou: não conta


def test_backtest_charges_fees():
    t = sim([bar(1, high=105, low=99)], replace(FREE, fee=0.001))
    assert t.result == pytest.approx(4 - 0.1 - 0.104)


def test_backtest_trailing_only_moves_after_the_candle_closes():
    p = replace(FREE, trail=True)
    t = sim([bar(1, high=103, low=99), bar(2, open_=102, high=103, low=100.5)], p)
    assert t.reason == "stop móvel" and t.exit == pytest.approx(101) and t.exit_ts == T0 + 2 * H1


def test_backtest_short():
    lose = sim([bar(1, high=103, low=95)], side="sell")
    assert lose.reason == "stop" and lose.result == pytest.approx(-2)
    win = sim([bar(1, high=101, low=99), bar(2, high=101, low=95)], side="sell")
    assert win.reason == "alvo" and win.result == pytest.approx(4)
    gap = sim([bar(1, high=101, low=99), bar(2, open_=105, high=106, low=104, close=105)], side="sell")
    assert gap.exit == 105
    p = replace(FREE, trail=True)
    t = sim([bar(1, high=101, low=97), bar(2, open_=98, high=99.5, low=97, close=98)], p, side="sell")
    assert t.reason == "stop móvel" and t.exit == pytest.approx(99)


def test_funding_is_paid_by_the_buyer_and_received_by_the_seller():
    funding = backtest.Funding([(T0 + H1, 0.5), (T0 + 2 * H1, 0.01), (T0 + 9 * H1, 0.5)])
    after = [bar(1), bar(2), bar(3, high=105, low=95)]
    for side, sign in (("buy", 1), ("sell", -1)):
        args = [bar(0), *after], 0, side, 0.02, 0.04, FREE, 100
        # Só conta o que caiu depois da entrada (T0 + 1h) e até a saída.
        assert backtest.simulate(*args)[0].result - backtest.simulate(*args, funding)[0].result == pytest.approx(sign)


def test_fill_funding():
    known = [(T0 + timedelta(days=1), 0.0003)]
    f = backtest.fill_funding(known, T0, T0 + timedelta(days=2))
    assert f.total[-1] == pytest.approx(0.0003 + 5 * 0.0001)


def test_resample():
    bars = [bar(i, step=timedelta(minutes=5), volume=1) for i in range(24)]
    hours = backtest.resample(bars, H1)
    assert [b.volume for b in hours] == [12, 12] and hours[1].ts == T0 + H1


# ---------------- configuração ----------------


def test_config():
    cfg = config.load({})
    assert not cfg.auto and cfg.timeframe == "1h" and cfg.params.use_levels
    assert config.load({"ROBO_AUTO": "on"}).auto
    cfg = config.load({"ROBO_MERCADO": "futuros", "BINANCE_DEMO_KEY": "d", "BINANCE_TESTNET_KEY": "s"})
    assert cfg.key == "d" and cfg.params.short and cfg.params.fee == 0.0005
    assert not config.load({}).params.short
    for bad in (
        {"ROBO_MERCADO": "real"},
        {"ROBO_AUTO": "talvez"},
        {"ROBO_TIMEFRAME": "3m"},
        {"ROBO_RISCO_USDT": "-1"},
        {"ROBO_RISCO_USDT": "nan"},
    ):
        with pytest.raises(ValueError):
            config.load(bad)
