"""Estado do robô em SQLite, num volume próprio. Sobrevive a reinício e a novo deploy."""

import fcntl
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  id          TEXT PRIMARY KEY,
  strategy    TEXT NOT NULL,             -- rompimento ou teste
  -- enviando > aberta > protegida > (saindo) > fechada; ou recusada, perdida
  state       TEXT NOT NULL,
  created     TEXT NOT NULL,
  updated     TEXT NOT NULL,
  ref_price   REAL NOT NULL,             -- preço no mercado real, na hora do sinal
  sl          REAL NOT NULL,             -- frações do preço de entrada
  tp          REAL NOT NULL,
  qty         REAL NOT NULL DEFAULT 0,   -- tamanho da posição, em BTC
  entry_price REAL,
  cost        REAL NOT NULL DEFAULT 0,   -- USDT da entrada
  fees        REAL NOT NULL DEFAULT 0,   -- taxa da entrada, em USDT
  stop        REAL,
  target      REAL,
  protections INTEGER NOT NULL DEFAULT 0,  -- quantas proteções já foram enviadas
  sales       INTEGER NOT NULL DEFAULT 0,  -- quantas saídas a mercado já foram enviadas
  exit_price  REAL,
  result      REAL,                      -- USDT, já com taxas
  reason      TEXT NOT NULL DEFAULT '',
  closed      TEXT,
  market      TEXT NOT NULL DEFAULT 'spot',
  side        TEXT NOT NULL DEFAULT 'buy'
);
CREATE TABLE IF NOT EXISTS decisions (
  ts TEXT PRIMARY KEY, price REAL, volume_ratio REAL, accepted INTEGER NOT NULL, reason TEXT NOT NULL,
  side TEXT NOT NULL DEFAULT 'buy'
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
OPEN = ("enviando", "aberta", "protegida", "saindo")
RENAMED = {"comprada": "aberta", "vendendo": "saindo"}  # bancos da primeira versão, que só comprava
ADDED = {
    "trades": {"market": "TEXT NOT NULL DEFAULT 'spot'", "side": "TEXT NOT NULL DEFAULT 'buy'"},
    "decisions": {"side": "TEXT NOT NULL DEFAULT 'buy'"},
}


def stamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat(timespec="seconds")


class Store:
    """`market` separa as operações de Spot e de Futuros: um mercado não mexe nas do outro."""

    def __init__(self, path: str, market: str = "spot"):
        self.path, self.market = path, market
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        for table, columns in ADDED.items():
            present = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for name, kind in columns.items():
                if name not in present:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        for old, new in RENAMED.items():
            self.db.execute("UPDATE trades SET state = ? WHERE state = ?", (new, old))

    @contextmanager
    def lock(self):
        """Um processo por vez mexe em ordens: o robô no ar e os comandos do terminal."""
        with open(f"{self.path}.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def open_trade(self, market: str | None = None) -> dict | None:
        marks = ",".join("?" * len(OPEN))
        row = self.db.execute(
            f"SELECT * FROM trades WHERE market = ? AND state IN ({marks}) ORDER BY created",
            (market or self.market, *OPEN),
        ).fetchone()
        return dict(row) if row else None

    def trade(self, trade_id: str) -> dict:
        return dict(self.db.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone())

    def add_trade(
        self, now: datetime, trade_id: str, strategy: str, side: str, ref: float, sl: float, tp: float
    ) -> dict:
        self.db.execute(
            "INSERT INTO trades (id, strategy, state, created, updated, ref_price, sl, tp, market, side)"
            " VALUES (?, ?, 'enviando', ?, ?, ?, ?, ?, ?, ?)",
            (trade_id, strategy, stamp(now), stamp(now), ref, sl, tp, self.market, side),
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
            "SELECT coalesce(sum(result), 0) FROM trades WHERE market = ? AND closed >= ?", (self.market, stamp(start))
        ).fetchone()[0]

    def summary(self) -> dict:
        return dict(
            self.db.execute(
                "SELECT count(*) AS trades, coalesce(sum(result > 0), 0) AS wins, coalesce(sum(result), 0) AS result"
                " FROM trades WHERE market = ? AND state = 'fechada' AND strategy <> 'teste'",
                (self.market,),
            ).fetchone()
        )

    def recent(self, n: int = 10) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM trades ORDER BY created DESC LIMIT ?", (n,))]

    def add_decision(self, ts: datetime, side: str, price: float, ratio: float, accepted: bool, reason: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO decisions (ts, side, price, volume_ratio, accepted, reason)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (stamp(ts), side, price, ratio, accepted, reason),
        )

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, value))
