"""Backtest com os preços reais do BTC/USDT, taxas, deslize e, em Futuros, o funding.

Entra na abertura do candle seguinte ao sinal, uma operação por vez. Se stop e alvo
cabem no mesmo candle, conta o stop. O stop móvel só anda com o candle fechado, como ao vivo."""

import csv
import io
import zipfile
from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .strategy import CHANNEL, STEPS, Bar, Params, best_gain, evaluate, from_klines, position_value, sign, trailing_gain

# As versões são comparadas antes desta data; dela em diante é a prova. Não mude para "fazer passar".
PROOF = datetime(2026, 1, 1, tzinfo=UTC)
MIN_TRADES = 30


@dataclass(frozen=True)
class Trade:
    side: str
    entry_ts: datetime
    exit_ts: datetime
    entry: float
    exit: float
    reason: str
    result: float  # USDT, já com taxas


class Funding:
    """Taxa que comprados pagam a vendidos (ou o contrário, se negativa), em geral a cada 8 horas."""

    def __init__(self, rates: list[tuple[datetime, float]]):
        self.ts = [t for t, _ in rates]
        self.total = [0.0]
        for _, rate in rates:
            self.total.append(self.total[-1] + rate)

    def between(self, start: datetime, end: datetime) -> float:
        """Soma das taxas cobradas depois de `start` e até `end`."""
        return self.total[bisect_right(self.ts, end)] - self.total[bisect_right(self.ts, start)]


NO_FUNDING = Funding([])


def simulate(
    bars: list[Bar], i: int, side: str, sl: float, tp: float, p: Params, value: float, funding: Funding = NO_FUNDING
) -> tuple[Trade, int] | None:
    """Opera o sinal do candle i. Devolve a operação e o índice do candle de saída."""
    if i + 1 >= len(bars):
        return None
    s = sign(side)
    start = bars[i + 1]
    entry = start.open * (1 + s * p.slippage)
    stop, target = entry * (1 - s * sl), entry * (1 + s * tp)
    reason, best = "stop", 0.0
    for k in range(i + 1, len(bars)):
        b = bars[k]
        worst, top = (b.low, b.high) if s > 0 else (b.high, b.low)
        if s * (worst - stop) <= 0:
            price = min(b.open, stop) if s > 0 else max(b.open, stop)  # abriu além do stop: sai na abertura
            price *= 1 - s * p.slippage
        elif s * (top - target) >= 0:
            price, reason = target * (1 - s * p.slippage if p.market_target else 1), "alvo"
        else:
            if p.trail:
                best = max(best, best_gain(side, start.open, [b]))
                gain = trailing_gain(best, sl)
                if gain is not None and s * (entry * (1 + s * gain) - stop) > 0:
                    stop, reason = entry * (1 + s * gain), "stop móvel"
            continue
        qty = value / entry
        result = s * qty * (price - entry) - p.fee * qty * (price + entry)
        result -= s * value * funding.between(start.ts, b.ts)
        return Trade(side, start.ts, b.ts, entry, price, reason, result), k
    return None  # ainda aberta no fim dos dados


def run(
    bars: list[Bar],
    step: timedelta,
    p: Params,
    risk: float = 10,
    maximum: float = 1000,
    funding: Funding = NO_FUNDING,
) -> list[Trade]:
    trades, i = [], CHANNEL
    while i < len(bars):
        d = evaluate(bars, i, step, p)
        if d and d.accepted:
            value = position_value(d.sl, p, risk, maximum)
            done = simulate(bars, i, d.side, d.sl, d.tp, p, value, funding)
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


def read_funding(folder: str) -> list[tuple[datetime, float]]:
    """Arquivos BTCUSDT-fundingRate-*.zip publicados pela Binance."""
    rows = []
    for path in sorted(Path(folder).glob("BTCUSDT-fundingRate-*.zip")):
        with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as f:
            for r in csv.reader(io.TextIOWrapper(f, "utf-8")):
                if r and r[0].isdigit():
                    rows.append((datetime.fromtimestamp(int(r[0]) / 1000, UTC), float(r[2])))
    return sorted(rows)


def fill_funding(rates: list[tuple[datetime, float]], start: datetime, end: datetime) -> Funding:
    """Completa os períodos sem dado com 0,01% a cada 8 horas, o valor de base da Binance."""
    first = rates[0][0] if rates else end
    last = rates[-1][0] if rates else end
    gaps, t = [], start.replace(hour=0, minute=0, second=0, microsecond=0)
    while t < end:
        if t < first - timedelta(hours=1) or t > last + timedelta(hours=1):
            gaps.append((t, 0.0001))
        t += timedelta(hours=8)
    return Funding(sorted([*rates, *gaps]))


def variants(base: Params):
    for timeframe in STEPS:
        for levels in (True, False):
            for trail in (False, True):
                yield timeframe, replace(base, use_levels=levels, trail=trail)


def report(bars: list[Bar], base: Params, risk: float, maximum: float, funding: Funding = NO_FUNDING) -> str:
    def cell(trades: list[Trade]) -> str:
        s = stats(trades)
        pf = "-" if s["profit_factor"] is None else f"{s['profit_factor']:.2f}"
        return f"{s['result']:+.0f} em {s['trades']} (fator {pf})"

    sides = [("buy", "Compras")] + ([("sell", "Vendas")] if base.short else [])
    columns = ["Candle", "Alvo no nível", "Stop móvel"]
    columns += [f"{name} {period}" for _, name in sides for period in ("antes", "na prova")]
    if base.short:
        columns += ["Tudo antes", "Tudo na prova"]
    lines = [
        f"BTC/USDT {'Futuros' if base.short else 'Spot'}, de {bars[0].ts:%d/%m/%Y} a {bars[-1].ts:%d/%m/%Y}."
        f" Resultado em USDT, com taxa de {base.fee:.2%} por ordem{' e funding' if base.short else ''}."
        f" Risco de {risk:g} por operação, posição de até {maximum:g}. Prova: de {PROOF:%d/%m/%Y} em diante.",
        "",
        f"| {' | '.join(columns)} |",
        "|" + "---|" * len(columns),
    ]
    series = {tf: resample(bars, step) for tf, step in STEPS.items()}
    for timeframe, p in variants(base):
        trades = run(series[timeframe], STEPS[timeframe], p, risk, maximum, funding)
        before = [t for t in trades if t.entry_ts < PROOF]
        proof = [t for t in trades if t.entry_ts >= PROOF]
        cells = [timeframe, "sim" if p.use_levels else "não", "sim" if p.trail else "não"]
        cells += [cell([t for t in part if t.side == side]) for side, _ in sides for part in (before, proof)]
        if base.short:
            cells += [cell(before), cell(proof)]
        lines.append(f"| {' | '.join(cells)} |")
    lines += ["", "Fator: total ganho dividido pelo total perdido. Abaixo de 1, perde dinheiro."]
    return "\n".join(lines)
