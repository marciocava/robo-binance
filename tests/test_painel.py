import importlib.util
import json
import os
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import ccxt
import pytest

from robo_binance import config, painel
from robo_binance.exchange import BROKERS, MarketData
from robo_binance.store import Store

from .fake import FakeApi

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime.now(UTC)
needs_postgres = pytest.mark.skipif(not os.environ.get("PGHOST"), reason="precisa de um Postgres (PGHOST)")


def builder():
    spec = importlib.util.spec_from_file_location("build_dashboard", ROOT / "grafana" / "build_dashboard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Api(FakeApi):
    """Só as consultas do painel. Candles de 5 min sem fim, como na Binance."""

    def load_time_difference(self):
        return 0

    def private_get_account(self, _params):
        return {
            "balances": [
                {"asset": "USDT", "free": "9200.79", "locked": "0"},
                {"asset": "BTC", "free": "1.0", "locked": "0.02"},
            ]
        }

    def public_get_klines(self, p):
        step = 300_000
        first = -(-p["startTime"] // step) * step
        now = int(NOW.timestamp() * 1000)
        return [[t, 0, 0, 0, str(self.last), 1] for t in range(first, now, step)][: p["limit"]]


@pytest.fixture
def cfg(tmp_path):
    return config.load(
        {"ROBO_DB": str(tmp_path / "robo.db"), "BINANCE_TESTNET_KEY": "k", "BINANCE_TESTNET_SECRET": "s"}
    )


@pytest.fixture
def collector(cfg):
    broker, data = BROKERS[cfg.market]("k", "s"), MarketData(cfg.data_url)
    broker.api, data.api = Api(40000.0), Api(50000.0)
    return painel.Collector(cfg, painel.Reader(cfg, broker, data))


@pytest.fixture
def store(cfg):
    """Os números do `robo-binance status` de 24/12/2026: dois alvos, um teste à mão e uma compra aberta."""
    s = Store(cfg.db_path)
    rows = [("teste", -0.10), ("rompimento", 16.28), ("rompimento", 16.65), ("rompimento", None)]
    for i, (strategy, result) in enumerate(rows):
        start = NOW - timedelta(hours=8 - 2 * i)
        t = s.add_trade(start, str(i), strategy, "buy", 50000, 0.02, 0.04)
        s.update(t, start, state="protegida", qty=0.02, entry_price=39000, cost=780, stop=38220, target=40560)
        if result is not None:
            end = start + timedelta(hours=1)
            s.update(t, end, state="fechada", exit_price=40560, result=result, closed=end.isoformat(), reason="alvo")
    s.add_decision(NOW - timedelta(hours=2), "buy", 50000, 2.1, True, "entrada")
    return s


@pytest.fixture
def pg():
    import psycopg

    with psycopg.connect(autocommit=True) as conn:
        for table in ("trades", "decisions", "prices", "readings", "status"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute(painel.SCHEMA)
        yield conn


def test_robot_database_is_never_written(cfg, store):
    before = Path(cfg.db_path).read_bytes()
    trades, decisions, paused = painel.read_robot(cfg.db_path)
    assert (len(trades), len(decisions), paused) == (4, 1, False)
    assert Path(cfg.db_path).read_bytes() == before
    store.put("pausado", "sim")
    assert painel.read_robot(cfg.db_path)[2] is True


def test_robot_seen_moves_with_each_lap(cfg, store):
    assert painel.robot_seen(cfg.db_path) is None
    with store.lock():
        pass
    os.utime(f"{cfg.db_path}.lock", (0, 0))
    with store.lock():
        pass
    assert datetime.now(UTC) - painel.robot_seen(cfg.db_path) < timedelta(seconds=5)


def test_committed_dashboard_is_up_to_date():
    committed = (ROOT / "grafana" / "dashboards" / "robo-binance.json").read_text(encoding="utf-8")
    assert committed == builder().render(), "rode: python grafana/build_dashboard.py"


@needs_postgres
def test_reads_everything_without_sending_orders(collector, store, pg):
    with store.lock():
        collector.step(pg, NOW)
    assert pg.execute("SELECT robot_price, real_price, usdt, btc FROM readings").fetchone() == (
        40000,
        50000,
        9200.79,
        1.02,  # conta o que está preso no stop e no alvo
    )
    # 30 dias de candles fechados de cada fonte, e só os novos na volta seguinte
    counts = dict(pg.execute("SELECT source, count(*) FROM prices GROUP BY 1").fetchall())
    assert set(counts) == {"robo", "real"} and all(8600 < n <= 8640 for n in counts.values())
    calls = []
    klines = collector.reader.klines
    collector.reader.klines = lambda *a: calls.append(a) or klines(*a)
    collector.step(pg, NOW + timedelta(minutes=1))
    assert len(calls) <= 2  # não baixa os 30 dias de novo
    assert collector.reader.broker.api.sent == []


@needs_postgres
def test_one_source_down_does_not_stop_the_others(collector, store, pg):
    def down(*_):
        raise ccxt.NetworkError("fora do ar")

    collector.reader.broker.api.private_get_account = down
    collector.reader.data.api.public_get_klines = down
    collector.step(pg, NOW)
    assert pg.execute("SELECT robot_price, usdt FROM readings").fetchone() == (40000, None)
    assert pg.execute("SELECT DISTINCT source FROM prices").fetchall() == [("robo",)]
    assert pg.execute("SELECT count(*) FROM trades").fetchone() == (4,)


@needs_postgres
def test_starts_before_the_robot_creates_its_database(collector, pg):
    collector.step(pg, NOW)
    assert pg.execute("SELECT robot_seen FROM status").fetchone() == (None,)


@needs_postgres
def test_closed_trade_is_updated(collector, store, pg):
    collector.step(pg, NOW)
    store.update(store.open_trade(), NOW, state="fechada", result=-10.0)
    collector.step(pg, NOW + timedelta(minutes=1))
    assert pg.execute("SELECT state, result FROM trades WHERE id = '3'").fetchone() == ("fechada", -10)


def results(pg) -> dict[str, list]:
    """Roda todas as consultas do painel, trocando o filtro de período do Grafana."""
    found = {}
    for p in json.loads(builder().render())["panels"]:
        rows = []
        for t in p["targets"]:
            sql = re.sub(r"\$__timeFilter\((\w+)\)", r"\1 > now() - INTERVAL '7 days'", t["rawSql"])
            rows.append(pg.execute(sql).fetchall())
        found[p["title"]] = rows[0] if len(rows) == 1 else rows
    return found


@needs_postgres
def test_dashboard_matches_the_robot(collector, store, pg, cfg):
    with store.lock():
        collector.step(pg)
    r, score = results(pg), store.summary()
    assert r["Resultado total"] == [(pytest.approx(score["result"]),)] == [(pytest.approx(32.93),)]
    assert r["Operações fechadas"] == [(score["trades"],)] and int(r["Acerto"][0][0]) == 100
    assert r["Robô"] == [("Só observando",)]
    side, *_, gain = r["Operação aberta"][0]
    assert side == "Compra" and gain == pytest.approx(1000 * 0.02 - 0.001 * (780 + 800))
    assert r["Preço do BTC agora"][0] == (40000, 50000, pytest.approx(-20))
    _, buys, sells, stops, targets = r["BTC no ambiente de teste, com as compras e vendas do robô"]
    assert [len(x) for x in (buys, sells, stops, targets)] == [3, 2, 2, 2]
    assert len(r["Operações"]) == 4 and len(r["Sinais do robô"]) == 1


@needs_postgres
def test_dashboard_works_empty(pg):
    r = results(pg)
    assert r["Robô"] == [] and r["Operação aberta"] == [] and r["Resultado total"] == [(0,)]


@needs_postgres
def test_run_creates_tables_and_stops(cfg, monkeypatch):
    stop = threading.Event()
    monkeypatch.setattr(painel.Collector, "step", lambda self, pg: stop.set())
    painel.run(cfg, stop, every=0)
