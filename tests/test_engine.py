from datetime import UTC, datetime, timedelta

import ccxt
import pytest

from robo_binance import config
from robo_binance.cli import test_trade as run_test_trade
from robo_binance.engine import Engine
from robo_binance.exchange import MarketData, SpotTestnet
from robo_binance.store import Store
from robo_binance.strategy import H1, Bar

from .fake import FakeApi

NOW = datetime(2026, 12, 22, 15, 0, 5, tzinfo=UTC)
LATER = timedelta(seconds=40)


class Data:
    def __init__(self):
        self.bars = []

    def klines(self, _timeframe, limit=1000, _start=None):
        return self.bars[-limit:]


def breakout_bars(price=60000.0):
    end = NOW.replace(second=0)
    bars = [Bar(end - k * H1, price, price + 300, price - 300, price, 10) for k in range(63, 1, -1)]
    return [*bars, Bar(end - H1, price, price + 600, price - 100, price + 500, 30)]


@pytest.fixture
def api():
    return FakeApi()


@pytest.fixture
def make(tmp_path, api):
    def build(**env):
        cfg = config.load({"ROBO_AUTO": "on", **env})
        broker = SpotTestnet("k", "s")
        broker.api = api
        data = Data()
        data.bars = breakout_bars()
        return Engine(cfg, Store(str(tmp_path / "robo.db")), data, broker)

    return build


def only(engine):
    rows = engine.store.recent()
    assert len(rows) == 1
    return rows[0]


def test_enters_with_stop_and_target_scaled_to_the_testnet_price(make, api):
    e = make()
    e.step(NOW)
    t = only(e)
    assert t["state"] == "protegida" and t["entry_price"] == 50000 and t["ref_price"] == 60500
    assert t["stop"] == pytest.approx(50000 * (1 - t["sl"])) and t["target"] == pytest.approx(50000 * (1 + t["tp"]))
    # A taxa veio em BTC: vende só o que sobrou, sem tocar no saldo que já existia.
    assert float(api.alive()[0]["origQty"]) <= float(api.orders[f"rb-{t['id']}-e"]["origQty"]) * 0.999
    e.step(NOW + timedelta(seconds=10))
    assert only(e)["state"] == "protegida"


@pytest.mark.parametrize(("up", "reason"), [(True, "alvo"), (False, "stop")])
def test_exit_result(make, api, up, reason):
    e = make()
    e.step(NOW)
    t = only(e)
    api.move(t["target"] * 1.001 if up else t["stop"] * 0.999)
    e.step(NOW + LATER)
    t = only(e)
    assert t["state"] == "fechada" and t["reason"] == reason
    # Perto do risco configurado (10 USDT) no stop.
    assert t["result"] > 5 if up else t["result"] == pytest.approx(-10, abs=0.5)


def test_result_uses_real_fees_even_if_the_testnet_is_free(make, api):
    api.fee = 0
    e = make()
    e.step(NOW)
    t = only(e)
    api.move(t["stop"] - 1)
    e.step(NOW + LATER)
    t = only(e)
    gross = (t["exit_price"] - t["entry_price"]) * t["cost"] / t["entry_price"]
    assert t["result"] < gross - 0.0019 * t["cost"]


def test_does_not_trade_when_off_paused_or_after_daily_loss(make, api):
    e = make(ROBO_AUTO="off")
    e.step(NOW)
    assert not api.sent and not e.store.recent()
    assert "desligado" in e.store.db.execute("SELECT reason FROM decisions").fetchone()[0]
    e = make()
    e.store.put("pausado", "sim")
    e.step(NOW)
    e.store.put("pausado", "nao")
    lost = e.store.add_trade(NOW, "x", "rompimento", 1, 0.1, 0.1)
    e.store.update(lost, NOW, state="fechada", result=-31, closed="2026-12-22T14:00:00+00:00")
    e.seen = None
    e.step(NOW)
    assert not api.sent


def test_old_signal_is_ignored_and_a_late_candle_is_waited_for(make, api):
    e = make()
    bars, e.data.bars = e.data.bars, e.data.bars[:-1]
    e.step(NOW)
    assert not api.sent
    e.data.bars = bars
    e.step(NOW + timedelta(seconds=10))
    assert api.sent == ["BUY", "OCO"]
    other = make()
    other.store.update(only(other), NOW, state="fechada")
    other.step(NOW + timedelta(minutes=5))
    assert api.sent == ["BUY", "OCO"]


def test_buy_timeout_is_resolved_without_buying_twice(make, api):
    e = make()
    api.fail["BUY"] = [("depois", ccxt.RequestTimeout("caiu"))]
    with pytest.raises(ccxt.NetworkError):
        e.step(NOW)
    e.step(NOW + timedelta(seconds=10))
    assert api.sent.count("BUY") == 1 and only(e)["state"] == "protegida"


def test_buy_that_never_arrived(make, api):
    e = make()
    api.fail["BUY"] = [ccxt.RequestTimeout("caiu")]
    with pytest.raises(ccxt.NetworkError):
        e.step(NOW)
    e.step(NOW + timedelta(seconds=10))
    assert only(e)["state"] == "enviando"  # ainda pode chegar
    e.step(NOW + LATER)
    assert only(e)["state"] == "recusada" and api.sent == ["BUY"]


@pytest.mark.parametrize("arrived", [True, False])
def test_protection_timeout(make, api, arrived):
    e = make()
    exc = ccxt.RequestTimeout("caiu")
    api.fail["OCO"] = [("depois", exc) if arrived else exc]
    with pytest.raises(ccxt.NetworkError):
        e.step(NOW)
    e.step(NOW + LATER)
    assert only(e)["state"] == "protegida" and len(api.alive()) == 2
    assert api.sent.count("OCO") == (1 if arrived else 2)


def test_refused_protection_sells(make, api):
    e = make()
    api.fail["OCO"] = [ccxt.InvalidOrder("filtro")]
    e.step(NOW)
    t = only(e)
    assert t["state"] == "fechada" and t["reason"] == "sem proteção" and api.sent == ["BUY", "OCO", "SELL"]


def test_refused_sale_is_retried(make, api):
    e = make()
    api.fail["OCO"] = [ccxt.InvalidOrder("filtro")]
    api.fail["SELL"] = [ccxt.ExchangeError("não")]
    e.step(NOW)
    e.step(NOW + timedelta(seconds=10))
    assert only(e)["state"] == "vendendo"
    e.step(NOW + LATER)
    assert only(e)["state"] == "fechada" and api.sent.count("SELL") == 2


def test_sale_timeout_does_not_sell_twice(make, api):
    e = make()
    e.step(NOW)
    api.fail["SELL"] = [("depois", ccxt.RequestTimeout("caiu"))]
    with pytest.raises(ccxt.NetworkError):
        e.close(only(e), NOW, "fechada à mão")
    e.step(NOW + LATER)
    assert only(e)["state"] == "fechada" and api.sent.count("SELL") == 1 and not api.alive()


def test_cancelled_by_hand_is_protected_again_and_testnet_reset_is_noticed(make, api):
    e = make()
    e.step(NOW)
    for o in api.alive():
        o["status"] = "CANCELED"
    e.step(NOW + LATER)
    assert only(e)["state"] == "protegida" and len(api.alive()) == 2
    api.orders.clear()
    e.step(NOW + 2 * LATER)
    assert only(e)["state"] == "perdida" and e.store.open_trade() is None


def test_trailing_stop_moves_up_once_per_candle(make, api):
    e = make(ROBO_STOP_MOVEL="on")
    e.step(NOW)
    t = only(e)
    ref, end = t["ref_price"], NOW.replace(second=0)
    high = ref * (1 + 1.5 * t["sl"])
    e.data.bars.append(Bar(end, ref, high, ref, ref, 10))
    api.last = 50000 * (1 + 1.2 * t["sl"])
    e.step(NOW + H1)
    moved = only(e)
    assert moved["stop"] == pytest.approx(50000 * (1 + 0.5 * t["sl"])) and len(api.alive()) == 2
    e.step(NOW + H1 + timedelta(seconds=10))
    assert api.sent.count("OCO") == 2
    api.move(moved["stop"] - 1)
    e.step(NOW + H1 + LATER)
    t = only(e)
    assert t["reason"] == "stop móvel" and t["result"] > 0


def test_test_trade(make, api):
    e = make(ROBO_AUTO="off")
    said = []
    assert run_test_trade(e, e.store, said.append, lambda _s: None)
    assert api.sent == ["BUY", "OCO", "SELL"] and only(e)["state"] == "fechada" and not api.alive()
    assert e.store.summary()["trades"] == 0


# ---------------- pedidos de verdade, montados pelo ccxt ----------------


def test_orders_only_go_to_the_testnet(monkeypatch):
    calls = []
    broker = SpotTestnet("chave", "segredo")
    monkeypatch.setattr(
        broker.api,
        "fetch",
        lambda url, method="GET", headers=None, body=None: (
            calls.append((method, url, body)) or {"serverTime": 0, "orderId": 1}
        ),
    )
    broker.api.markets = {
        "BTC/USDT": {
            "id": "BTCUSDT",
            "symbol": "BTC/USDT",
            "precision": {"amount": 0.00001, "price": 0.01},
            "limits": {"amount": {"min": 0.00001}},
        }
    }
    broker.protect(0.0123456, 49000.129, 51000.129, "s", "t")
    broker.market_order("BUY", 0.01, "e")
    assert calls and all(url.startswith("https://testnet.binance.vision/api/v3/") for _, url, _ in calls)
    oco = next(f"{url}?{body}" for _, url, body in calls if "orderList/oco" in url)
    for part in (
        "quantity=0.01234&",
        "aboveType=LIMIT_MAKER",
        "belowType=STOP_LOSS&",
        "signature=",
        "abovePrice=51000.1",
    ):
        assert part in oco


def test_market_data_uses_the_configured_address(monkeypatch):
    data = MarketData("https://data-api.binance.vision")
    urls = []
    row = [1767225600000, "1", "2", "0.5", "1.5", "10", 0]
    monkeypatch.setattr(data.api, "fetch", lambda url, *a, **k: urls.append(url) or [row])
    assert data.klines("1h", 5)[0].close == 1.5
    assert urls[0].startswith("https://data-api.binance.vision/api/v3/klines?")
