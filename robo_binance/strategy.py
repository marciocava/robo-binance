"""Rompimento de topo com volume, para comprar no Spot (que não permite vender a descoberto).

Só usa candles já fechados. A mesma função decide no backtest e ao vivo."""

import statistics
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

CHANNEL = 20  # candles anteriores que formam o topo e a média de volume
ATR_BARS = 14
H1 = timedelta(hours=1)
SR_HOURS = 60  # horas fechadas onde procurar resistências
HISTORY = timedelta(hours=SR_HOURS + 1)
STEPS = {"5m": timedelta(minutes=5), "15m": timedelta(minutes=15), "1h": H1}


@dataclass(frozen=True, slots=True)
class Bar:
    ts: datetime  # abertura, UTC
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Params:
    volume: float = 1.5  # volume mínimo do candle, em múltiplos da média
    stop_atr: float = 1.5  # distância do stop, em ATRs
    reward: float = 2.0  # alvo, em múltiplos do stop
    use_levels: bool = True  # puxa o alvo para antes da resistência do H1
    level_buffer: float = 0.0005  # sai antes da resistência (fração do preço)
    trail: bool = False  # ao ganhar 1x o risco, o stop passa a seguir o preço
    fee: float = 0.001  # taxa por ordem (0,1% no Spot)
    slippage: float = 0.0002  # deslize estimado nas ordens a mercado
    min_ratio: float = 1.0  # ganho líquido mínimo no alvo, em relação à perda líquida no stop


@dataclass(frozen=True)
class Decision:
    """O que fazer diante de um rompimento, e por quê. sl e tp são frações do preço."""

    accepted: bool
    reason: str
    price: float
    volume_ratio: float
    sl: float = 0.0
    tp: float = 0.0


def resistances(bars: list[Bar], i: int, step: timedelta) -> list[float]:
    """Topos do H1 (máxima maior que a dos dois vizinhos) nas últimas 60 horas já fechadas.
    O vizinho seguinte também precisa ter fechado; senão seria ver o futuro."""
    now = bars[i].ts + step
    start = now - HISTORY
    hours: dict[datetime, float] = {}
    k = i
    while k >= 0 and bars[k].ts >= start:
        hour = bars[k].ts.replace(minute=0, second=0, microsecond=0)
        if hour + H1 <= now:
            hours[hour] = max(hours.get(hour, 0.0), bars[k].high)
        k -= 1
    highs = [hours[h] for h in sorted(hours)][-SR_HOURS:]
    return [b for a, b, c in zip(highs, highs[1:], highs[2:], strict=False) if b > a and b > c]


def evaluate(bars: list[Bar], i: int, step: timedelta, p: Params) -> Decision | None:
    """None se o candle i não rompeu o topo dos 20 anteriores; senão, a decisão."""
    if i < CHANNEL:
        return None
    price = bars[i].close
    prev = bars[i - CHANNEL : i]
    if price <= max(b.high for b in prev):
        return None
    average = statistics.fmean(b.volume for b in prev)
    ratio = bars[i].volume / average if average > 0 else 0.0
    if ratio < p.volume:
        return Decision(False, f"volume baixo (mínimo {p.volume:g}x)", price, ratio)
    pairs = zip(prev[-ATR_BARS - 1 :], prev[-ATR_BARS:], strict=False)
    atr = statistics.fmean(max(b.high, a.close) - min(b.low, a.close) for a, b in pairs)
    sl = p.stop_atr * atr / price
    if not 0 < sl < 0.2:
        return Decision(False, "oscilação fora do normal", price, ratio)
    tp, note = p.reward * sl, "entrada"
    if p.use_levels:
        ahead = [x for x in resistances(bars, i, step) if x > price]
        if ahead:
            level = min(ahead)
            limit = level * (1 - p.level_buffer) / price - 1
            if limit < tp:
                tp, note = limit, f"entrada, alvo puxado para antes da resistência de {level:.2f}"
    # As taxas pesam: um alvo curto pode acertar e mesmo assim perder dinheiro.
    gain = tp - 2 * p.fee - p.slippage
    loss = sl + 2 * p.fee + 2 * p.slippage
    if gain < p.min_ratio * loss:
        return Decision(False, f"alvo não compensa as taxas ({gain:+.2%} contra {-loss:.2%})", price, ratio, sl, tp)
    return Decision(True, note, price, ratio, sl, tp)


def trailing_gain(best_gain: float, sl: float) -> float | None:
    """Onde o stop móvel deve ficar, em fração sobre a entrada (0 = preço de entrada).
    None enquanto o melhor ganho não chegou ao tamanho do risco."""
    return best_gain - sl if best_gain >= sl else None


def position_value(sl: float, p: Params, risk: float, maximum: float) -> float:
    """Quantos USDT comprar para perder cerca de `risk` no stop, já com as taxas."""
    return min(risk / (sl + 2 * p.fee + 2 * p.slippage), maximum)


def from_klines(rows: list[list]) -> list[Bar]:
    return [Bar(datetime.fromtimestamp(int(r[0]) / 1000, UTC), *(float(x) for x in r[1:6])) for r in rows]
