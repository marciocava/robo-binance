"""Backtest com os preços reais do BTC/USDT, taxas e deslize.

Compra na abertura do candle seguinte ao sinal, uma operação por vez. Se stop e alvo
cabem no mesmo candle, conta o stop. O stop móvel só anda com o candle fechado, como ao vivo."""

import csv
import io
import zipfile
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .strategy import CHANNEL, STEPS, Bar, Params, evaluate, from_klines, position_value, trailing_gain

# As versões são comparadas antes desta data; dela em diante é a prova. Não mude para "fazer passar".
PROOF = datetime(2026, 1, 1, tzinfo=UTC)
MIN_TRADES = 30


@dataclass(frozen=True)
class Trade:
    entry_ts: datetime
    exit_ts: datetime
    entry: float
    exit: float
    reason: str
    result: float  # USDT, já com taxas


def simulate(bars: list[Bar], i: int, sl: float, tp: float, p: Params, value: float) -> tuple[Trade, int] | None:
    """Opera o sinal do candle i. Devolve a operação e o índice do candle de saída."""
    if i + 1 >= len(bars):
        return None
    entry = bars[i + 1].open * (1 + p.slippage)
    stop, target = entry * (1 - sl), entry * (1 + tp)
    reason, best = "stop", 0.0
    for k in range(i + 1, len(bars)):
        b = bars[k]
        if b.low <= stop:
            price = min(b.open, stop) * (1 - p.slippage)  # abriu abaixo do stop: sai na abertura
        elif b.high >= target:
            price, reason = target, "alvo"
        else:
            if p.trail:
                best = max(best, b.high / bars[i + 1].open - 1)
                gain = trailing_gain(best, sl)
                if gain is not None and entry * (1 + gain) > stop:
                    stop, reason = entry * (1 + gain), "stop móvel"
            continue
        qty = value / entry
        result = qty * (price - entry) - p.fee * qty * (price + entry)
        return Trade(bars[i + 1].ts, b.ts, entry, price, reason, result), k
    return None  # ainda aberta no fim dos dados


def run(bars: list[Bar], step: timedelta, p: Params, risk: float = 10, maximum: float = 1000) -> list[Trade]:
    trades, i = [], CHANNEL
    while i < len(bars):
        d = evaluate(bars, i, step, p)
        if d and d.accepted:
            done = simulate(bars, i, d.sl, d.tp, p, position_value(d.sl, p, risk, maximum))
            if done is None:
                break
            trades.append(done[0])
            i = done[1]  # o próximo sinal pode ser o do próprio candle da saída
        else:
            i += 1
    return trades


def stats(trades: list[Trade]) -> dict:
    results = [t.result for t in trades]
    equity = peak = drop = 0.0
    for r in results:
        equity += r
        peak = max(peak, equity)
        drop = max(drop, peak - equity)
    losses = -sum(r for r in results if r < 0)
    return {
        "trades": len(results),
        "wins": sum(r > 0 for r in results) / len(results) if results else 0.0,
        "result": sum(results),
        "drawdown": drop,
        "profit_factor": sum(r for r in results if r > 0) / losses if losses else None,
    }


def resample(bars: list[Bar], step: timedelta) -> list[Bar]:
    groups: dict[datetime, list[Bar]] = {}
    for b in bars:
        midnight = b.ts.replace(hour=0, minute=0, second=0, microsecond=0)
        groups.setdefault(b.ts - (b.ts - midnight) % step, []).append(b)
    return [
        Bar(ts, g[0].open, max(b.high for b in g), min(b.low for b in g), g[-1].close, sum(b.volume for b in g))
        for ts, g in groups.items()
    ]


def download(data, start: datetime, end: datetime) -> list[Bar]:
    """Candles de 5 min pela API pública."""
    bars: list[Bar] = []
    cursor = start
    while cursor < end:
        page = data.klines("5m", 1000, int(cursor.timestamp() * 1000))
        bars += [b for b in page if b.ts + STEPS["5m"] <= end]
        if len(page) < 1000:
            break
        cursor = page[-1].ts + STEPS["5m"]
    return bars


def read_files(folder: str) -> list[Bar]:
    """Arquivos BTCUSDT-5m-*.zip publicados pela Binance em data.binance.vision."""
    rows = []
    for path in sorted(Path(folder).glob("BTCUSDT-5m-*.zip")):
        with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as f:
            for r in csv.reader(io.TextIOWrapper(f, "utf-8")):
                if r and r[0].isdigit():
                    # A partir de 2025 os arquivos do Spot trazem o horário em microssegundos.
                    rows.append([int(r[0]) // 1000 if len(r[0]) > 13 else r[0], *r[1:6]])
    return sorted({b.ts: b for b in from_klines(rows)}.values(), key=lambda b: b.ts)


def variants(base: Params):
    for timeframe in STEPS:
        for levels in (True, False):
            for trail in (False, True):
                yield timeframe, replace(base, use_levels=levels, trail=trail)


def report(bars: list[Bar], base: Params, risk: float, maximum: float) -> str:
    def cell(s: dict) -> str:
        pf = "-" if s["profit_factor"] is None else f"{s['profit_factor']:.2f}"
        return f"{s['trades']} | {s['wins']:.0%} | {s['result']:+.0f} | {pf} | {s['drawdown']:.0f}"

    lines = [
        f"BTC/USDT de {bars[0].ts:%d/%m/%Y} a {bars[-1].ts:%d/%m/%Y}. Valores em USDT, com taxa de {base.fee:.2%}"
        f" por ordem. Risco de {risk:g} por operação, posição de até {maximum:g}.",
        f"Prova: de {PROOF:%d/%m/%Y} em diante.",
        "",
        "| Candle | Alvo na resistência | Stop móvel | Op. antes | Acerto | Resultado | Fator | Pior queda"
        " | Op. prova | Acerto | Resultado | Fator | Pior queda |",
        "|" + "---|" * 13,
    ]
    series = {tf: resample(bars, step) for tf, step in STEPS.items()}
    for timeframe, p in variants(base):
        trades = run(series[timeframe], STEPS[timeframe], p, risk, maximum)
        before = stats([t for t in trades if t.entry_ts < PROOF])
        proof = stats([t for t in trades if t.entry_ts >= PROOF])
        flags = f"{'sim' if p.use_levels else 'não'} | {'sim' if p.trail else 'não'}"
        lines.append(f"| {timeframe} | {flags} | {cell(before)} | {cell(proof)} |")
    lines += ["", "Fator: total ganho dividido pelo total perdido. Abaixo de 1, a estratégia perde dinheiro."]
    return "\n".join(lines)
