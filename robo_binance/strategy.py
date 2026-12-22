"""Rompimento com volume: compra acima do topo e, em Futuros, vende abaixo do fundo.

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
    short: bool = False  # vende a descoberto na condição inversa (só em Futuros)
    market_target: bool = False  # em Futuros o alvo também sai a mercado, com deslize
    slippage: float = 0.0002  # deslize estimado nas ordens a mercado
    min_ratio: float = 1.0  # ganho líquido mínimo no alvo, em relação à perda líquida no stop

    @property
    def win_cost(self) -> float:
        """Custo de ida e volta quando sai no alvo, em fração do preço."""
        return 2 * self.fee + self.slippage * (2 if self.market_target else 1)

    @property
    def loss_cost(self) -> float:
        return 2 * self.fee + 2 * self.slippage


SPOT = Params()
FUTURES = Params(fee=0.0005, short=True, market_target=True)


@dataclass(frozen=True)
class Decision:
    """O que fazer diante de um rompimento, e por quê. sl e tp são frações do preço."""

    side: str  # buy ou sell
    accepted: bool
    reason: str
    price: float
    volume_ratio: float
    sl: float = 0.0
    tp: float = 0.0


def sign(side: str) -> int:
    return 1 if side == "buy" else -1


def levels(bars: list[Bar], i: int, step: timedelta, side: str) -> list[float]:
    """Resistências (para compra) ou suportes (para venda) do H1 nas últimas 60 horas já fechadas:
    topo é a máxima maior que a dos dois vizinhos; fundo, a mínima menor.
    O vizinho seguinte também precisa ter fechado; senão seria ver o futuro."""
    now = bars[i].ts + step
    start = now - HISTORY
    s = sign(side)
    hours: dict[datetime, float] = {}  # extremo da hora, com o sinal trocado para a venda
    k = i
    while k >= 0 and bars[k].ts >= start:
        hour = bars[k].ts.replace(minute=0, second=0, microsecond=0)
        if hour + H1 <= now:
            extreme = bars[k].high if s > 0 else -bars[k].low
            hours[hour] = max(hours.get(hour, extreme), extreme)
        k -= 1
    part = [hours[h] for h in sorted(hours)][-SR_HOURS:]
    return [s * b for a, b, c in zip(part, part[1:], part[2:], strict=False) if b > a and b > c]


def evaluate(bars: list[Bar], i: int, step: timedelta, p: Params) -> Decision | None:
    """None se o candle i ficou dentro do canal dos 20 anteriores; senão, a decisão."""
    if i < CHANNEL:
        return None
    price = bars[i].close
    prev = bars[i - CHANNEL : i]
    if price > max(b.high for b in prev):
        side = "buy"
    elif p.short and price < min(b.low for b in prev):
        side = "sell"
    else:
        return None
    average = statistics.fmean(b.volume for b in prev)
    ratio = bars[i].volume / average if average > 0 else 0.0
    if ratio < p.volume:
        return Decision(side, False, f"volume baixo (mínimo {p.volume:g}x)", price, ratio)
    pairs = zip(prev[-ATR_BARS - 1 :], prev[-ATR_BARS:], strict=False)
    atr = statistics.fmean(max(b.high, a.close) - min(b.low, a.close) for a, b in pairs)
    sl = p.stop_atr * atr / price
    if not 0 < sl < 0.2:
        return Decision(side, False, "oscilação fora do normal", price, ratio)
    tp, note, s = p.reward * sl, "entrada", sign(side)
    if p.use_levels:
        ahead = [x for x in levels(bars, i, step, side) if s * (x - price) > 0]
        if ahead:
            level = min(ahead, key=lambda x: abs(x - price))
            limit = s * (level * (1 - s * p.level_buffer) / price - 1)
            if limit < tp:
                kind = "da resistência" if s > 0 else "do suporte"
                tp, note = limit, f"entrada, alvo puxado para antes {kind} de {level:.2f}"
    # As taxas pesam: um alvo curto pode acertar e mesmo assim perder dinheiro.
    gain, loss = tp - p.win_cost, sl + p.loss_cost
    if gain < p.min_ratio * loss:
        reason = f"alvo não compensa as taxas ({gain:+.2%} contra {-loss:.2%})"
        return Decision(side, False, reason, price, ratio, sl, tp)
    return Decision(side, True, note, price, ratio, sl, tp)


def best_gain(side: str, ref: float, bars: list[Bar]) -> float:
    """Melhor ganho dos candles, em fração sobre `ref`."""
    return max(b.high for b in bars) / ref - 1 if side == "buy" else 1 - min(b.low for b in bars) / ref


def trailing_gain(best: float, sl: float) -> float | None:
    """Onde o stop móvel deve ficar, em fração a favor da entrada (0 = preço de entrada).
    None enquanto o melhor ganho não chegou ao tamanho do risco."""
    return best - sl if best >= sl else None


def position_value(sl: float, p: Params, risk: float, maximum: float) -> float:
    """Tamanho da posição em USDT para perder cerca de `risk` no stop, já com as taxas."""
    return min(risk / (sl + p.loss_cost), maximum)


def from_klines(rows: list[list]) -> list[Bar]:
    return [Bar(datetime.fromtimestamp(int(r[0]) / 1000, UTC), *(float(x) for x in r[1:6])) for r in rows]
