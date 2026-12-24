"""Coletor do painel (Grafana). Só lê: não envia, não cancela e não altera ordens.

A cada minuto copia para o Postgres do painel as operações do robô (SQLite aberto só para
leitura), o saldo e os preços. Se ele parar, o robô continua operando normalmente."""

import logging
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import ccxt
import psycopg

from .config import Settings
from .exchange import BASE, BROKERS, QUOTE, SYMBOL, Broker, MarketData
from .strategy import Bar, from_klines

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  id text PRIMARY KEY, market text NOT NULL, strategy text NOT NULL, side text NOT NULL, state text NOT NULL,
  created timestamptz NOT NULL, closed timestamptz, qty float8 NOT NULL, entry_price float8, cost float8 NOT NULL,
  stop float8, target float8, exit_price float8, result float8, reason text NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
  ts timestamptz PRIMARY KEY, side text NOT NULL, price float8, volume_ratio float8,
  accepted boolean NOT NULL, reason text NOT NULL
);
-- Fechamento dos candles de 5 min. source: robo (ambiente onde o robô opera) ou real (mercado).
CREATE TABLE IF NOT EXISTS prices (
  source text NOT NULL, ts timestamptz NOT NULL, price float8 NOT NULL, PRIMARY KEY (source, ts)
);
-- Uma linha por minuto. Vazio quando a Binance não respondeu.
CREATE TABLE IF NOT EXISTS readings (
  ts timestamptz PRIMARY KEY, robot_price float8, real_price float8, usdt float8, btc float8
);
CREATE TABLE IF NOT EXISTS status (
  id int PRIMARY KEY CHECK (id = 1), updated timestamptz NOT NULL, market text NOT NULL, auto boolean NOT NULL,
  paused boolean NOT NULL, timeframe text NOT NULL, fee float8 NOT NULL,
  robot_seen timestamptz  -- última volta do robô
);
"""
TRADES = (
    "id, market, strategy, side, state, created, closed, qty, entry_price, cost, stop, target, exit_price, result,"
    " reason"
)
DECISIONS = "ts, side, price, volume_ratio, accepted, reason"
STEP = timedelta(minutes=5)
BACKFILL = timedelta(days=30)
PAGE = 1000


def read_robot(path: str) -> tuple[list[tuple], list[tuple], bool]:
    """(operações, sinais, pausado), sem nunca escrever no banco do robô."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        trades = db.execute(f"SELECT {TRADES} FROM trades").fetchall()
        rows = db.execute(f"SELECT {DECISIONS} FROM decisions").fetchall()
        paused = db.execute("SELECT value FROM state WHERE key = 'pausado'").fetchone()
    finally:
        db.close()
    decisions = [(*r[:4], bool(r[4]), r[5]) for r in rows]
    return trades, decisions, paused is not None and paused[0] == "sim"


def robot_seen(path: str) -> datetime | None:
    """O robô abre o arquivo de trava a cada volta (10 s): a data dele mostra se está vivo."""
    try:
        return datetime.fromtimestamp(os.path.getmtime(f"{path}.lock"), UTC)
    except FileNotFoundError:
        return None


class Reader:
    """Consultas à Binance. Todas são de leitura."""

    def __init__(self, cfg: Settings, broker: Broker, data: MarketData):
        self.cfg, self.broker, self.data = cfg, broker, data
        self.synced = False

    def balances(self) -> tuple[float | None, float | None]:
        """Saldo total em USDT e em BTC, contando o que está preso no stop e no alvo."""
        if not self.cfg.key or not self.cfg.secret:
            return None, None
        if not self.synced:  # acerta a diferença de relógio com a Binance
            self.broker.api.load_time_difference()
            self.synced = True
        if self.cfg.market == "futuros":
            rows = self.broker.api.fapiprivatev3_get_balance()
            return next((float(b["balance"]) for b in rows if b["asset"] == QUOTE), 0.0), None
        account = self.broker.api.private_get_account({"omitZeroBalances": "true"})
        total = {b["asset"]: float(b["free"]) + float(b["locked"]) for b in account["balances"]}
        return total.get(QUOTE, 0.0), total.get(BASE, 0.0)

    def real_price(self) -> float:
        return float(self.data.api.public_get_ticker_price({"symbol": SYMBOL})["price"])

    def klines(self, source: str, start: datetime) -> list[Bar]:
        start_ms = int(start.timestamp() * 1000)
        if source == "real":
            return self.data.klines("5m", PAGE, start_ms)
        api = self.broker.api
        call = api.fapipublic_get_klines if self.cfg.market == "futuros" else api.public_get_klines
        return from_klines(call({"symbol": SYMBOL, "interval": "5m", "limit": PAGE, "startTime": start_ms}))


class Collector:
    def __init__(self, cfg: Settings, reader: Reader):
        self.cfg, self.reader = cfg, reader
        self.copied: tuple | None = None
        self.paused = False
        self.errors: dict[str, str] = {}

    def _try(self, name: str, call, default=None):
        """Uma fonte fora do ar não impede as outras. Não repete a mesma falha a cada volta."""
        try:
            value = call()
        except (ccxt.BaseError, sqlite3.Error) as e:
            text = f"{type(e).__name__}: {e}"
            if self.errors.get(name) != text:
                log.warning("painel, %s: %s", name, text)
            self.errors[name] = text
            return default
        self.errors.pop(name, None)
        return value

    def step(self, pg: psycopg.Connection, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        robot = self._try("banco do robô", lambda: read_robot(self.cfg.db_path))
        if robot:
            self.paused = robot[2]
            self._copy(pg, robot[:2])
        self._status(pg, now)
        usdt, btc = self._try("saldo", self.reader.balances, (None, None))
        robot_price = self._try("preço do robô", self.reader.broker.price)
        real_price = self._try("preço real", self.reader.real_price)
        pg.execute(
            "INSERT INTO readings VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (now, robot_price, real_price, usdt, btc),
        )
        for source in ("robo", "real"):
            self._try(f"histórico ({source})", lambda s=source: self._prices(pg, s, now))

    def _copy(self, pg: psycopg.Connection, rows: tuple) -> None:
        """São poucas linhas: quando algo muda, troca tudo de uma vez."""
        if rows == self.copied:
            return
        with pg.transaction(), pg.cursor() as cur:
            for table, columns, values in zip(("trades", "decisions"), (TRADES, DECISIONS), rows, strict=True):
                cur.execute(f"DELETE FROM {table}")
                marks = ", ".join(["%s"] * len(columns.split(",")))
                cur.executemany(f"INSERT INTO {table} ({columns}) VALUES ({marks})", values)
        self.copied = rows

    def _status(self, pg: psycopg.Connection, now: datetime) -> None:
        c = self.cfg
        pg.execute(
            "INSERT INTO status VALUES (1, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO UPDATE SET"
            " updated = excluded.updated, market = excluded.market, auto = excluded.auto, paused = excluded.paused,"
            " timeframe = excluded.timeframe, fee = excluded.fee, robot_seen = excluded.robot_seen",
            (now, c.market, c.auto, self.paused, c.timeframe, c.params.fee, robot_seen(c.db_path)),
        )

    def _prices(self, pg: psycopg.Connection, source: str, now: datetime) -> None:
        """Completa os candles que faltam. Na primeira vez, traz os últimos 30 dias."""
        last = pg.execute("SELECT max(ts) FROM prices WHERE source = %s", (source,)).fetchone()[0]
        start = max(last or now - BACKFILL, now - BACKFILL)
        while now - start >= STEP:
            bars = self.reader.klines(source, start)
            rows = [(source, b.ts + STEP, b.close) for b in bars if b.ts + STEP <= now]
            with pg.cursor() as cur:
                cur.executemany("INSERT INTO prices VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", rows)
            if len(bars) < PAGE:
                return
            start = bars[-1].ts + STEP


def run(cfg: Settings, stop: threading.Event, every: float = 60) -> None:
    broker = BROKERS[cfg.market](cfg.key, cfg.secret)
    collector = Collector(cfg, Reader(cfg, broker, MarketData(cfg.data_url)))
    log.info("coletor do painel no ar: lê %s e o mercado real, sem enviar ordens", broker.name)
    ready = False
    while not stop.is_set():
        try:
            # O endereço e a senha vêm de PGHOST, PGUSER, PGPASSWORD e PGDATABASE.
            with psycopg.connect(autocommit=True, connect_timeout=10) as pg:
                if not ready:
                    pg.execute(SCHEMA)
                    log.info("banco do painel pronto")
                    ready = True
                collector.step(pg)
        except psycopg.Error as e:
            log.warning("banco do painel: %s: %s", type(e).__name__, e)
            ready, collector.copied = False, None
        stop.wait(every if ready else 5)
