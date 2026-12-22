import sqlite3
from datetime import UTC, datetime, timedelta

import ccxt
import pytest

from robo_binance import config
from robo_binance.cli import test_trade as run_test_trade
from robo_binance.engine import Engine
from robo_binance.exchange import BROKERS, DemoFutures, MarketData, SpotTestnet
from robo_binance.store import Store
from robo_binance.strategy import H1, Bar

from .fake import FakeApi, FakeFuturesApi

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


def breakdown_bars(price=60000.0):
    return [
        Bar(b.ts, *(2 * price - x for x in (b.open, b.low, b.high, b.close)), b.volume) for b in breakout_bars(price)
    ]


# Cada teste roda em três cenários: compra no Spot, compra em Futuros e venda em Futuros.
@pytest.fixture(params=["spot", "futuros-compra", "futuros-venda"])
def scene(request):
    return request.param


@pytest.fixture
def side(scene):
    return "sell" if scene.endswith("venda") else "buy"


@pytest.fixture
def api(scene):
    return FakeApi() if scene == "spot" else FakeFuturesApi()


@pytest.fixture
def make(tmp_path, api, scene, side):
    def build(**env):
        cfg = config.load({"ROBO_AUTO": "on", "ROBO_MERCADO": scene.split("-")[0], **env})
        broker = BROKERS[cfg.market]("k", "s")
        broker.api = api
        data = Data()
        data.bars = breakout_bars() if side == "buy" else breakdown_bars()
        return Engine(cfg, Store(str(tmp_path / "robo.db"), cfg.market), data, broker)

    return build


@pytest.fixture
def names(scene, side):
    """Como o cenário chama a entrada, a primeira ordem de proteção e a saída."""
    protection = "OCO" if scene == "spot" else "STOP_MARKET"
    return ("BUY", protection, "SELL") if side == "buy" else ("SELL", protection, "BUY")


def protections(api):
    return [n for n in api.sent if n in ("OCO", "STOP_MARKET")]


def only(engine):
    rows = engine.store.recent()
    assert len(rows) == 1
    return rows[0]


def test_enters_with_stop_and_target_scaled_to_the_practice_price(make, api, side):
    e = make()
    e.step(NOW)
    t = only(e)
    s = 1 if side == "buy" else -1
    assert t["state"] == "protegida" and t["side"] == side
    assert t["entry_price"] == 50000 and t["ref_price"] == 60000 + 500 * s
    assert t["stop"] == pytest.approx(50000 * (1 - s * t["sl"]))
    assert t["target"] == pytest.approx(50000 * (1 + s * t["tp"]))
    assert len(api.alive()) == 2
    e.step(NOW + timedelta(seconds=10))
    assert only(e)["state"] == "protegida"


def test_spot_sells_only_what_the_fee_left():
    """No Spot a taxa da compra vem em BTC: não pode tocar no saldo que já existia."""
    api = FakeApi()
    broker = SpotTestnet("k", "s")
    broker.api = api
    broker.market_order("buy", 0.02, "e")
    f = broker.fills(broker.order("e"), 0.001)
    assert f.fee_base == pytest.approx(0.02 * 0.001) and broker.round_qty(f.qty - f.fee_base) == 0.01998


@pytest.mark.parametrize("win", [True, False])
def test_exit_result(make, api, side, win):
    e = make()
    e.step(NOW)
    t = only(e)
    direction = 1 if (side == "buy") == win else -1
    api.move((t["target"] if win else t["stop"]) + direction)
    e.step(NOW + LATER)
    t = only(e)
    assert t["state"] == "fechada" and t["reason"] == ("alvo" if win else "stop")
    # Perto do risco configurado (10 USDT) no stop; em Futuros o tamanho anda de 0,001 em 0,001 BTC.
    assert t["result"] > 5 if win else t["result"] == pytest.approx(-10, abs=1)
    assert not api.alive()  # nenhuma ordem sobra para atrapalhar a próxima posição
    assert getattr(api, "position", 0) == 0


def test_result_uses_real_fees_even_if_practice_is_free(make, api, side):
    api.fee = 0
    e = make()
    e.step(NOW)
    t = only(e)
    api.move(t["stop"] + (1 if side == "sell" else -1))
    e.step(NOW + LATER)
    t = only(e)
    gross = -abs(t["exit_price"] - t["entry_price"]) * t["cost"] / t["entry_price"]
    assert t["result"] == pytest.approx(gross - 2 * e.cfg.params.fee * t["cost"], abs=0.05)


def test_does_not_trade_when_off_paused_or_after_daily_loss(make, api):
    e = make(ROBO_AUTO="off")
    e.step(NOW)
    assert not api.sent and not e.store.recent()
    assert "desligado" in e.store.db.execute("SELECT reason FROM decisions").fetchone()[0]
    e = make()
    e.store.put("pausado", "sim")
    e.step(NOW)
    e.store.put("pausado", "nao")
    lost = e.store.add_trade(NOW, "x", "rompimento", "buy", 1, 0.1, 0.1)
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
    sent = list(api.sent)
    assert len(protections(api)) == 1
    other = make()
    other.store.update(only(other), NOW, state="fechada")
    other.step(NOW + timedelta(minutes=5))
    assert api.sent == sent


def test_entry_timeout_is_resolved_without_entering_twice(make, api, names):
    e = make()
    api.fail[names[0]] = [("depois", ccxt.RequestTimeout("caiu"))]
    with pytest.raises(ccxt.NetworkError):
        e.step(NOW)
    e.step(NOW + timedelta(seconds=10))
    assert api.sent.count(names[0]) == 1 and only(e)["state"] == "protegida"


def test_entry_that_never_arrived(make, api, names):
    e = make()
    api.fail[names[0]] = [ccxt.RequestTimeout("caiu")]
    with pytest.raises(ccxt.NetworkError):
        e.step(NOW)
    e.step(NOW + timedelta(seconds=10))
    assert only(e)["state"] == "enviando"  # ainda pode chegar
    e.step(NOW + LATER)
    assert only(e)["state"] == "recusada" and api.sent == [names[0]]


@pytest.mark.parametrize("arrived", [True, False])
@pytest.mark.parametrize("which", ["OCO", "STOP_MARKET", "TAKE_PROFIT_MARKET"])
def test_protection_timeout_always_ends_with_stop_and_target(make, api, scene, which, arrived):
    if (which == "OCO") != (scene == "spot"):
        pytest.skip("ordem do outro mercado")
    e = make()
    exc = ccxt.RequestTimeout("caiu")
    api.fail[which] = [("depois", exc) if arrived else exc]
    with pytest.raises(ccxt.NetworkError):
        e.step(NOW)
    for k in range(1, 4):
        e.step(NOW + k * LATER)
    assert only(e)["state"] == "protegida" and len(api.alive()) == 2


def test_refused_protection_exits(make, api, names):
    e = make()
    api.fail[names[1]] = [ccxt.InvalidOrder("filtro")]
    e.step(NOW)
    t = only(e)
    assert t["state"] == "fechada" and t["reason"] == "sem proteção" and api.sent == list(names)


def test_refused_target_cancels_the_stop_too(make, api, scene):
    if scene == "spot":
        pytest.skip("no Spot as duas ordens vão juntas")
    e = make()
    api.fail["TAKE_PROFIT_MARKET"] = [ccxt.InvalidOrder("filtro")]
    e.step(NOW)
    assert only(e)["state"] == "fechada" and not api.alive() and api.position == 0


def test_refused_exit_is_retried(make, api, names):
    e = make()
    api.fail[names[1]] = [ccxt.InvalidOrder("filtro")]
    api.fail[names[2]] = [ccxt.ExchangeError("não")]
    e.step(NOW)
    e.step(NOW + timedelta(seconds=10))
    assert only(e)["state"] == "saindo"
    e.step(NOW + LATER)
    assert only(e)["state"] == "fechada" and api.sent.count(names[2]) == 2


def test_exit_timeout_does_not_exit_twice(make, api, names):
    e = make()
    e.step(NOW)
    api.fail[names[2]] = [("depois", ccxt.RequestTimeout("caiu"))]
    with pytest.raises(ccxt.NetworkError):
        e.close(only(e), NOW, "fechada à mão")
    e.step(NOW + LATER)
    assert only(e)["state"] == "fechada" and api.sent.count(names[2]) == 1 and not api.alive()


def test_cancelled_by_hand_is_protected_again_and_reset_is_noticed(make, api, scene):
    e = make()
    e.step(NOW)
    for o in api.alive():
        o["status" if scene == "spot" else "algoStatus"] = "CANCELED"
    e.step(NOW + LATER)
    assert only(e)["state"] == "protegida" and len(api.alive()) == 2
    api.orders.clear()
    if scene != "spot":
        api.algos.clear()
    e.step(NOW + 2 * LATER)
    assert only(e)["state"] == "perdida" and e.store.open_trade() is None


def test_trailing_stop_follows_once_per_candle(make, api, side):
    e = make(ROBO_STOP_MOVEL="on")
    e.step(NOW)
    t = only(e)
    s = 1 if side == "buy" else -1
    ref, end = t["ref_price"], NOW.replace(second=0)
    far = ref * (1 + s * 1.5 * t["sl"])
    e.data.bars.append(Bar(end, ref, max(ref, far), min(ref, far), ref, 10))
    api.last = 50000 * (1 + s * 1.2 * t["sl"])
    e.step(NOW + H1)
    moved = only(e)
    assert moved["stop"] == pytest.approx(50000 * (1 + s * 0.5 * t["sl"])) and len(api.alive()) == 2
    e.step(NOW + H1 + timedelta(seconds=10))
    assert len(protections(api)) == 2
    api.move(moved["stop"] - s)
    e.step(NOW + H1 + LATER)
    t = only(e)
    assert t["reason"] == "stop móvel" and t["result"] > 0


def test_test_trade(make, api, scene):
    e = make(ROBO_AUTO="off")
    said = []
    assert run_test_trade(e, e.store, said.append, lambda _s: None), said
    assert only(e)["state"] == "fechada" and not api.alive()
    assert only(e)["side"] == ("buy" if scene == "spot" else "sell")
    assert e.store.summary()["trades"] == 0


def test_funding_enters_the_result():
    api = FakeFuturesApi()
    api.income = -0.7
    broker = DemoFutures("k", "s")
    broker.api = api
    assert broker.funding(NOW) == -0.7


# ---------------- banco da primeira versão ----------------


def test_first_version_database_keeps_working(tmp_path):
    path = str(tmp_path / "antigo.db")
    db = sqlite3.connect(path)
    db.executescript(
        """CREATE TABLE trades (id TEXT PRIMARY KEY, strategy TEXT NOT NULL, state TEXT NOT NULL, created TEXT NOT NULL,
        updated TEXT NOT NULL, ref_price REAL NOT NULL, sl REAL NOT NULL, tp REAL NOT NULL, qty REAL NOT NULL DEFAULT 0,
        entry_price REAL, cost REAL NOT NULL DEFAULT 0, fees REAL NOT NULL DEFAULT 0, stop REAL, target REAL,
        protections INTEGER NOT NULL DEFAULT 0, sales INTEGER NOT NULL DEFAULT 0, exit_price REAL, result REAL,
        reason TEXT NOT NULL DEFAULT '', closed TEXT);
        CREATE TABLE decisions (ts TEXT PRIMARY KEY, price REAL, volume_ratio REAL, accepted INTEGER NOT NULL,
        reason TEXT NOT NULL);
        INSERT INTO trades (id, strategy, state, created, updated, ref_price, sl, tp)
        VALUES
        ('a', 'rompimento', 'comprada', '2026-12-22T00:00:00+00:00', '2026-12-22T00:00:00+00:00', 1, 0.1, 0.1);"""
    )
    db.commit()
    db.close()
    spot = Store(path)
    t = spot.open_trade()
    assert t["state"] == "aberta" and t["side"] == "buy" and t["market"] == "spot"
    futures = Store(path, "futuros")  # abrir de novo não migra duas vezes
    assert futures.open_trade() is None and futures.open_trade("spot")["id"] == "a"
    futures.add_decision(NOW, "sell", 1, 1, True, "x")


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
    broker.protect("sell", 0.0123456, 49000.129, 51000.129, "s", "t")
    broker.market_order("buy", 0.01, "e")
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


def test_futures_orders_only_go_to_demo_trading(monkeypatch):
    calls = []

    def fetch(url, method="GET", headers=None, body=None):
        calls.append((method, url, body))
        if "marginType" in url:
            raise ccxt.OperationRejected("-4046 No need to change margin type.")
        if "positionRisk" in url:
            return []
        return {"serverTime": 0, "algoStatus": "NEW", "price": "1", "dualSidePosition": True}

    broker = DemoFutures("chave", "segredo")
    monkeypatch.setattr(broker.api, "fetch", fetch)
    broker.api.markets = {
        "BTC/USDT:USDT": {
            "id": "BTCUSDT",
            "symbol": "BTC/USDT:USDT",
            "precision": {"amount": 0.001, "price": 0.1},
            "limits": {"amount": {"min": 0.001}},
        }
    }
    broker.api.load_markets = lambda: broker.api.markets
    broker.connect()
    setup = [f"{url}?{body}" for method, url, body in calls if method == "POST"]
    assert "dualSidePosition=false" in setup[0] and "leverage=1&" in setup[1] and "marginType=ISOLATED" in setup[2]
    assert all(url.startswith("https://demo-fapi.binance.com/fapi/") for _, url, _ in calls)
    calls.clear()
    broker.market_order("sell", 0.0129, "e")
    broker.protect("buy", 0.012, 51000.16, 49000.12, "s", "t")
    broker.market_order("buy", 0.012, "x", closing=True)
    broker.leg("s")
    broker.price()
    assert all(url.startswith("https://demo-fapi.binance.com/fapi/") for _, url, _ in calls)
    sent = [f"{url}?{body}" for method, url, body in calls if method == "POST"]
    entry, stop, target, close = sent
    assert "side=SELL" in entry and "quantity=0.012&" in entry and "reduceOnly" not in entry
    assert "/algoOrder" in stop and "type=STOP_MARKET" in stop and "triggerPrice=51000.2&" in stop
    assert "type=TAKE_PROFIT_MARKET" in target and "triggerPrice=49000.1&" in target
    assert all("reduceOnly=true" in x and "side=BUY" in x and "signature=" in x for x in (stop, target, close))
