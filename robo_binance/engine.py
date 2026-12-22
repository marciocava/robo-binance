"""O robô: uma operação por vez, sempre com stop e alvo guardados na Binance.

Cada passo é gravado ANTES de falar com a Binance. Se a rede cair no meio, a volta
seguinte consulta a ordem pelo identificador e continua de onde parou."""

import logging
import uuid
from datetime import UTC, datetime, timedelta, timezone

from .config import Settings
from .exchange import ALIVE, QUOTE, Refused, SpotTestnet
from .store import Store
from .strategy import HISTORY, STEPS, Bar, evaluate, position_value, trailing_gain

log = logging.getLogger(__name__)

BRT = timezone(timedelta(hours=-3))
MAX_SIGNAL_AGE = timedelta(seconds=90)  # sinal velho não vale mais
# Depois deste tempo sem a Binance conhecer a ordem, ela não chega mais (a janela de envio é de 10 s).
SETTLE = timedelta(seconds=30)
STOP_STEP = 0.0005  # só move o stop se ele andar pelo menos isto


class Engine:
    def __init__(self, cfg: Settings, store: Store, data, broker: SpotTestnet):
        self.cfg, self.store, self.data, self.broker = cfg, store, data, broker
        self.step_size = STEPS[cfg.timeframe]
        self.seen: datetime | None = None
        self.trailed: datetime | None = None

    # ---------------- ciclo ----------------

    def step(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        trade = self.store.open_trade()
        if trade:
            self.manage(trade, now)
        else:
            self.look_for_entry(now)

    def _boundary(self, now: datetime) -> datetime:
        """Fechamento do último candle."""
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return now - (now - midnight) % self.step_size

    def _closed_bars(self, now: datetime, since: datetime | None = None) -> list[Bar]:
        wanted = HISTORY + 2 * self.step_size if since is None else now - since + 2 * self.step_size
        bars = self.data.klines(self.cfg.timeframe, min(1000, int(wanted / self.step_size) + 2))
        return [b for b in bars if b.ts + self.step_size <= now]

    def look_for_entry(self, now: datetime) -> None:
        end = self._boundary(now)
        if self.seen == end or now - end > MAX_SIGNAL_AGE:
            return
        bars = self._closed_bars(now)
        if not bars or bars[-1].ts + self.step_size != end:
            return  # o candle ainda não apareceu; tenta na próxima volta
        self.seen = end
        d = evaluate(bars, len(bars) - 1, self.step_size, self.cfg.params)
        if d is None:
            return
        accepted, reason = d.accepted, d.reason
        if accepted:
            blocked = self._blocked(now)
            if blocked:
                accepted, reason = False, blocked
        self.store.add_decision(end, d.price, d.volume_ratio, accepted, reason)
        log.info("rompimento em %.2f, volume %.1fx: %s", d.price, d.volume_ratio, reason)
        if accepted:
            value = position_value(d.sl, self.cfg.params, self.cfg.risk, self.cfg.max_position)
            self.enter(now, "rompimento", d.price, d.sl, d.tp, value)

    def _blocked(self, now: datetime) -> str | None:
        if not self.cfg.auto:
            return "teria entrado, mas ROBO_AUTO está desligado"
        if self.store.get("pausado") == "sim":
            return "teria entrado, mas o robô está pausado"
        midnight = now.astimezone(BRT).replace(hour=0, minute=0, second=0, microsecond=0)
        if self.store.result_since(midnight) <= -self.cfg.daily_loss:
            return "teria entrado, mas o limite de perda do dia foi atingido"
        return None

    # ---------------- entrada ----------------

    def enter(self, now: datetime, strategy: str, ref: float, sl: float, tp: float, value: float) -> dict | None:
        """Compra a mercado e protege. `ref` é o preço no mercado real."""
        value = min(value, self.broker.balance(QUOTE) * 0.99)
        qty = self.broker.round_qty(value / self.broker.price())
        if value < self.broker.min_value() or qty <= 0:
            log.warning("não entrei: %.2f USDT é menos que o mínimo da Binance", value)
            return None
        trade = self.store.add_trade(now, uuid.uuid4().hex[:12], strategy, ref, sl, tp)
        try:
            self.broker.market_order("BUY", qty, self._id(trade, "e"))
        except Refused as e:
            self.store.update(trade, now, state="recusada", reason=str(e))
            log.warning("compra recusada: %s", e)
            return trade
        self.manage(trade, now)
        return trade

    @staticmethod
    def _id(trade: dict, suffix: str) -> str:
        return f"rb-{trade['id']}-{suffix}"

    # ---------------- acompanhamento ----------------

    def manage(self, trade: dict, now: datetime) -> None:
        getattr(self, f"_on_{trade['state']}")(trade, now)

    def _settling(self, trade: dict, now: datetime) -> bool:
        return now - datetime.fromisoformat(trade["updated"]) < SETTLE

    def _on_enviando(self, trade: dict, now: datetime) -> None:
        order = self.broker.order(self._id(trade, "e"))
        if order is None:
            if not self._settling(trade, now):
                self.store.update(trade, now, state="recusada", reason="a compra não chegou à Binance")
            return
        if order["status"] in ALIVE:
            return
        if float(order["executedQty"]) <= 0:
            self.store.update(trade, now, state="recusada", reason=f"compra não executada ({order['status']})")
            return
        f = self.broker.fills(order, self.cfg.params.fee)
        entry = f.value / f.qty
        # A Testnet tem preço próprio: stop e alvo seguem a mesma distância percentual do mercado real.
        self.store.update(
            trade,
            now,
            state="comprada",
            qty=self.broker.round_qty(f.qty - f.fee_base),
            entry_price=entry,
            cost=f.value,
            fees=f.fee,
            stop=entry * (1 - trade["sl"]),
            target=entry * (1 + trade["tp"]),
        )
        log.info("comprei %.5f BTC a %.2f", f.qty, entry)
        self._protect(trade, now)

    def _on_comprada(self, trade: dict, now: datetime) -> None:
        """Sem proteção confirmada: o último OCO pode ter chegado ou não."""
        n = trade["protections"]
        if n:
            order = self.broker.order(self._id(trade, f"s{n}"))
            if order is not None and (order["status"] in ALIVE or float(order["executedQty"]) > 0):
                self.store.update(trade, now, state="protegida")
                self._on_protegida(trade, now)
                return
            if order is None and self._settling(trade, now):
                return
        self._protect(trade, now)

    def _protect(self, trade: dict, now: datetime) -> None:
        left = self._left(trade)
        price = self.broker.price()
        if not trade["stop"] < price < trade["target"]:
            self._sell(trade, now, "stop" if price <= trade["stop"] else "alvo")
            return
        n = trade["protections"] + 1
        self.store.update(trade, now, protections=n)
        try:
            self.broker.protect(
                left, trade["stop"], trade["target"], self._id(trade, f"s{n}"), self._id(trade, f"t{n}")
            )
        except Refused as e:
            log.warning("a Binance recusou o stop e o alvo (%s): vendendo para não ficar sem proteção", e)
            self._sell(trade, now, "sem proteção")
            return
        self.store.update(trade, now, state="protegida")
        log.info("protegida: stop %.2f, alvo %.2f", trade["stop"], trade["target"])

    def _on_protegida(self, trade: dict, now: datetime) -> None:
        n = trade["protections"]
        legs = {k: self.broker.order(self._id(trade, f"{k}{n}")) for k in ("s", "t")}
        if not any(legs.values()):
            # A Testnet é zerada cerca de uma vez por mês, e as ordens somem.
            self.store.update(trade, now, state="perdida", reason="a Binance não tem mais as ordens (Testnet zerada?)")
            log.warning("operação %s encerrada sem resultado: a Binance não tem mais as ordens", trade["id"])
            return
        if legs["s"] and legs["s"]["status"] == "FILLED":
            moved = trade["stop"] > trade["entry_price"] * (1 - trade["sl"]) * 1.000001
            self._finish(trade, now, "stop móvel" if moved else "stop")
        elif legs["t"] and legs["t"]["status"] == "FILLED":
            self._finish(trade, now, "alvo")
        elif any(o and o["status"] in ALIVE for o in legs.values()):
            if self.cfg.params.trail and trade["strategy"] != "teste":
                self._trail(trade, now)
        else:  # canceladas por fora, ou o robô parou no meio de uma troca de stop
            self.store.update(trade, now, state="comprada")
            self._protect(trade, now)

    def _trail(self, trade: dict, now: datetime) -> None:
        end = self._boundary(now)
        if self.trailed == end:
            return
        since = datetime.fromisoformat(trade["created"])
        bars = self._closed_bars(now, since)
        if not bars or bars[-1].ts + self.step_size != end:
            return
        self.trailed = end
        highs = [b.high for b in bars if b.ts + self.step_size > since]
        gain = trailing_gain(max(highs) / trade["ref_price"] - 1, trade["sl"]) if highs else None
        if gain is None:
            return
        stop = trade["entry_price"] * (1 + gain)
        if stop < trade["stop"] * (1 + STOP_STEP):
            return
        # Cancela e recoloca. Se cair no meio, a próxima volta vê a ordem cancelada e protege de novo.
        if not self.broker.cancel(self._id(trade, f"s{trade['protections']}")):
            return  # acabou de executar
        self.store.update(trade, now, state="comprada", stop=stop)
        log.info("movendo o stop para %.2f", stop)
        self._protect(trade, now)

    # ---------------- saída ----------------

    def close(self, trade: dict, now: datetime, reason: str) -> None:
        """Cancela a proteção e vende a mercado."""
        if trade["state"] == "enviando":
            self._on_enviando(trade, now)
        if trade["state"] in ("comprada", "protegida"):
            self._sell(trade, now, reason)

    def _sell(self, trade: dict, now: datetime, reason: str) -> None:
        self.store.update(trade, now, state="vendendo", reason=reason)
        self._send_sale(trade, now)

    def _send_sale(self, trade: dict, now: datetime) -> None:
        if trade["protections"]:
            self.broker.cancel(self._id(trade, f"s{trade['protections']}"))
        left = self._left(trade)
        if left * self.broker.price() < self.broker.min_value():
            self._finish(trade, now, trade["reason"])
            return
        n = trade["sales"] + 1
        self.store.update(trade, now, sales=n)
        try:
            self.broker.market_order("SELL", left, self._id(trade, f"x{n}"))
        except Refused as e:
            log.error("venda recusada, tento de novo em %d s: %s", SETTLE.seconds, e)
            return
        self._on_vendendo(trade, now)

    def _on_vendendo(self, trade: dict, now: datetime) -> None:
        n = trade["sales"]
        order = self.broker.order(self._id(trade, f"x{n}")) if n else None
        if order is not None and order["status"] in ALIVE:
            return
        if order is None and n and self._settling(trade, now):
            return
        self._send_sale(trade, now)  # vende o que sobrou; se não sobrou nada, encerra

    def _sales(self, trade: dict) -> list[dict]:
        """Todas as ordens de venda desta operação que executaram algo."""
        ids = [f"{k}{n}" for n in range(1, trade["protections"] + 1) for k in ("s", "t")]
        ids += [f"x{n}" for n in range(1, trade["sales"] + 1)]
        orders = [self.broker.order(self._id(trade, i)) for i in ids]
        return [o for o in orders if o and float(o["executedQty"]) > 0]

    def _left(self, trade: dict) -> float:
        return self.broker.round_qty(trade["qty"] - sum(float(o["executedQty"]) for o in self._sales(trade)))

    def _finish(self, trade: dict, now: datetime, reason: str) -> None:
        rate = self.cfg.params.fee
        sales = [self.broker.fills(o, rate) for o in self._sales(trade)]
        qty, value = sum(f.qty for f in sales), sum(f.value for f in sales)
        # Se a Testnet cobrar menos que a conta real, desconta a taxa real: o placar não pode enganar.
        fees = max(trade["fees"] + sum(f.fee for f in sales), rate * (trade["cost"] + value))
        bought = trade["cost"] / trade["entry_price"]
        result = value - trade["entry_price"] * min(qty, bought) - fees
        self.store.update(
            trade,
            now,
            state="fechada",
            exit_price=value / qty if qty else None,
            result=round(result, 4),
            reason=reason,
            closed=now.astimezone(UTC).isoformat(timespec="seconds"),
        )
        log.info("fechada por %s: resultado %+.2f USDT", reason, result)
