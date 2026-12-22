"""Estado do robô em SQLite, num volume próprio. Sobrevive a reinício e a novo deploy."""

import fcntl
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  id          TEXT PRIMARY KEY,
  strategy    TEXT NOT NULL,             -- rompimento ou teste
  -- enviando > comprada > protegida > (vendendo) > fechada; ou recusada, perdida
  state       TEXT NOT NULL,
  created     TEXT NOT NULL,
  updated     TEXT NOT NULL,
  ref_price   REAL NOT NULL,             -- preço no mercado real, na hora do sinal
  sl          REAL NOT NULL,             -- frações do preço de entrada
  tp          REAL NOT NULL,
  qty         REAL NOT NULL DEFAULT 0,   -- BTC a vender
  entry_price REAL,
  cost        REAL NOT NULL DEFAULT 0,   -- USDT gastos na compra
  fees        REAL NOT NULL DEFAULT 0,   -- taxa da compra, em USDT
  stop        REAL,
  target      REAL,
  protections INTEGER NOT NULL DEFAULT 0,  -- quantos OCO já foram enviados
  sales       INTEGER NOT NULL DEFAULT 0,  -- quantas vendas a mercado já foram enviadas
  exit_price  REAL,
  result      REAL,                      -- USDT, já com taxas
  reason      TEXT NOT NULL DEFAULT '',
  closed      TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
  ts TEXT PRIMARY KEY, price REAL, volume_ratio REAL, accepted INTEGER NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
OPEN = ("enviando", "comprada", "protegida", "vendendo")


def stamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    @contextmanager
    def lock(self):
        """Um processo por vez mexe em ordens: o robô no ar e os comandos do terminal."""
        with open(f"{self.path}.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def open_trade(self) -> dict | None:
        marks = ",".join("?" * len(OPEN))
        row = self.db.execute(f"SELECT * FROM trades WHERE state IN ({marks}) ORDER BY created", OPEN).fetchone()
        return dict(row) if row else None

    def trade(self, trade_id: str) -> dict:
        return dict(self.db.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone())

    def add_trade(self, now: datetime, trade_id: str, strategy: str, ref: float, sl: float, tp: float) -> dict:
        self.db.execute(
            "INSERT INTO trades (id, strategy, state, created, updated, ref_price, sl, tp)"
            " VALUES (?, ?, 'enviando', ?, ?, ?, ?, ?)",
            (trade_id, strategy, stamp(now), stamp(now), ref, sl, tp),
        )
        return self.trade(trade_id)

    def update(self, trade: dict, now: datetime, **fields) -> None:
        """Grava e reflete no próprio dicionário."""
        fields["updated"] = stamp(now)
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE trades SET {sets} WHERE id = ?", (*fields.values(), trade["id"]))
        trade.update(fields)

    def result_since(self, start: datetime) -> float:
        return self.db.execute(
            "SELECT coalesce(sum(result), 0) FROM trades WHERE closed >= ?", (stamp(start),)
        ).fetchone()[0]

    def summary(self) -> dict:
        return dict(
            self.db.execute(
                "SELECT count(*) AS trades, coalesce(sum(result > 0), 0) AS wins, coalesce(sum(result), 0) AS result"
                " FROM trades WHERE state = 'fechada' AND strategy <> 'teste'"
            ).fetchone()
        )

    def recent(self, n: int = 10) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM trades ORDER BY created DESC LIMIT ?", (n,))]

    def add_decision(self, ts: datetime, price: float, ratio: float, accepted: bool, reason: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO decisions VALUES (?, ?, ?, ?, ?)", (stamp(ts), price, ratio, accepted, reason)
        )

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, value))
