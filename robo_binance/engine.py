"""O robô: uma operação por vez, sempre com stop e alvo guardados na Binance.

Cada passo é gravado ANTES de falar com a Binance. Se a rede cair no meio, a volta
seguinte consulta a ordem pelo identificador e continua de onde parou."""

import logging
import uuid
from datetime import UTC, datetime, timedelta, timezone

from .config import Settings
from .exchange import ALIVE, Broker, Refused
from .store import Store
from .strategy import HISTORY, STEPS, Bar, best_gain, evaluate, position_value, sign, trailing_gain

log = logging.getLogger(__name__)

OPPOSITE = {"buy": "sell", "sell": "buy"}
SIDE_NAME = {"buy": "compra", "sell": "venda"}

BRT = timezone(timedelta(hours=-3))
MAX_SIGNAL_AGE = timedelta(seconds=90)  # sinal velho não vale mais
# Depois deste tempo sem a Binance conhecer a ordem, ela não chega mais (a janela de envio é de 10 s).
SETTLE = timedelta(seconds=30)
STOP_STEP = 0.0005  # só move o stop se ele andar pelo menos isto


class Engine:
    def __init__(self, cfg: Settings, store: Store, data, broker: Broker):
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
        self.store.add_decision(end, d.side, d.price, d.volume_ratio, accepted, reason)
        log.info("sinal de %s em %.2f, volume %.1fx: %s", SIDE_NAME[d.side], d.price, d.volume_ratio, reason)
        if accepted:
            value = position_value(d.sl, self.cfg.params, self.cfg.risk, self.cfg.max_position)
            self.enter(now, "rompimento", d.side, d.price, d.sl, d.tp, value)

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

    def enter(
        self, now: datetime, strategy: str, side: str, ref: float, sl: float, tp: float, value: float
    ) -> dict | None:
        """Entra a mercado e protege. `ref` é o preço no mercado real."""
        price = self.broker.price()
        qty = self.broker.round_qty(min(value, self.broker.balance() * 0.99) / price)
        if qty <= 0 or qty * price < self.broker.min_value():
            log.warning("não entrei: %.2f USDT é menos que o mínimo da Binance", qty * price)
            return None
        trade = self.store.add_trade(now, uuid.uuid4().hex[:12], strategy, side, ref, sl, tp)
        try:
            self.broker.market_order(side, qty, self._id(trade, "e"))
        except Refused as e:
            self.store.update(trade, now, state="recusada", reason=str(e))
            log.warning("%s recusada: %s", SIDE_NAME[side], e)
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
                self.store.update(trade, now, state="recusada", reason="a ordem não chegou à Binance")
            return
        if order["status"] in ALIVE:
            return
        if float(order["executedQty"]) <= 0:
            self.store.update(trade, now, state="recusada", reason=f"ordem não executada ({order['status']})")
            return
        f = self.broker.fills(order, self.cfg.params.fee)
        entry, s = f.value / f.qty, sign(trade["side"])
        # O ambiente de teste tem preço próprio: stop e alvo seguem a mesma distância percentual do mercado real.
        self.store.update(
            trade,
            now,
            state="aberta",
            qty=self.broker.round_qty(f.qty - f.fee_base),
            entry_price=entry,
            cost=f.value,
            fees=f.fee,
            stop=entry * (1 - s * trade["sl"]),
            target=entry * (1 + s * trade["tp"]),
        )
        log.info("%s de %.5f BTC a %.2f", SIDE_NAME[trade["side"]], f.qty, entry)
        self._protect(trade, now)

    def _on_aberta(self, trade: dict, now: datetime) -> None:
        """Sem proteção confirmada: a última enviada pode ter chegado ou não."""
        n = trade["protections"]
        if n:
            stop = self.broker.leg(self._id(trade, f"s{n}"))
            if stop is not None and (stop["status"] in ALIVE or float(stop["executedQty"]) > 0):
                self.store.update(trade, now, state="protegida")
                self._on_protegida(trade, now)
                return
            if stop is None and self._settling(trade, now):
                return
        self._protect(trade, now)

    def _protect(self, trade: dict, now: datetime) -> None:
        self._unprotect(trade)
        left, price, s = self._left(trade), self.broker.price(), sign(trade["side"])
        if s * (price - trade["stop"]) <= 0:
            self._exit(trade, now, "stop")
            return
        if s * (trade["target"] - price) <= 0:
            self._exit(trade, now, "alvo")
            return
        n = trade["protections"] + 1
        self.store.update(trade, now, protections=n)
        ids = self._id(trade, f"s{n}"), self._id(trade, f"t{n}")
        try:
            self.broker.protect(OPPOSITE[trade["side"]], left, trade["stop"], trade["target"], *ids)
        except Refused as e:
            log.warning("a Binance recusou o stop e o alvo (%s): saindo para não ficar sem proteção", e)
            self._exit(trade, now, "sem proteção")
            return
        self.store.update(trade, now, state="protegida")
        log.info("protegida: stop %.2f, alvo %.2f", trade["stop"], trade["target"])

    def _unprotect(self, trade: dict) -> bool:
        """Cancela stop e alvo. False se o stop já não estava aberto."""
        n = trade["protections"]
        return bool(n) and self.broker.unprotect(self._id(trade, f"s{n}"), self._id(trade, f"t{n}"))

    def _on_protegida(self, trade: dict, now: datetime) -> None:
        n = trade["protections"]
        stop, target = (self.broker.leg(self._id(trade, f"{k}{n}")) for k in ("s", "t"))
        if stop and stop["status"] == "FILLED":
            s = sign(trade["side"])
            moved = s * (trade["stop"] / trade["entry_price"] - 1) > -trade["sl"] + 1e-6
            self._finish(trade, now, "stop móvel" if moved else "stop")
        elif target and target["status"] == "FILLED":
            self._finish(trade, now, "alvo")
        elif all(o and o["status"] in ALIVE for o in (stop, target)):
            if self.cfg.params.trail and trade["strategy"] != "teste":
                self._trail(trade, now)
        elif self._settling(trade, now):
            return  # em Futuros são duas ordens independentes: espera a situação assentar
        elif stop is None and target is None:
            # O ambiente de teste é zerado de tempos em tempos, e as ordens somem.
            reason = "a Binance não tem mais as ordens (conta de teste zerada?)"
            self.store.update(trade, now, state="perdida", reason=reason)
            log.warning("operação %s encerrada sem resultado: %s", trade["id"], reason)
        else:  # canceladas por fora, só uma chegou, ou o robô parou no meio de uma troca de stop
            self.store.update(trade, now, state="aberta")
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
        bars = [b for b in bars if b.ts + self.step_size > since]
        if not bars:
            return
        gain = trailing_gain(best_gain(trade["side"], trade["ref_price"], bars), trade["sl"])
        if gain is None:
            return
        s = sign(trade["side"])
        stop = trade["entry_price"] * (1 + s * gain)
        if s * (stop - trade["stop"]) < STOP_STEP * trade["stop"]:
            return
        # Cancela e recoloca. Se cair no meio, a próxima volta vê a ordem cancelada e protege de novo.
        if not self._unprotect(trade):
            return  # acabou de executar
        self.store.update(trade, now, state="aberta", stop=stop)
        log.info("movendo o stop para %.2f", stop)
        self._protect(trade, now)

    # ---------------- saída ----------------

    def close(self, trade: dict, now: datetime, reason: str) -> None:
        """Cancela a proteção e sai a mercado."""
        if trade["state"] == "enviando":
            self._on_enviando(trade, now)
        if trade["state"] in ("aberta", "protegida"):
            self._exit(trade, now, reason)

    def _exit(self, trade: dict, now: datetime, reason: str) -> None:
        self.store.update(trade, now, state="saindo", reason=reason)
        self._send_exit(trade, now)

    def _send_exit(self, trade: dict, now: datetime) -> None:
        self._unprotect(trade)
        left = self._left(trade)
        if left <= 0 or left * self.broker.price() < self.broker.min_exit():
            self._finish(trade, now, trade["reason"])
            return
        n = trade["sales"] + 1
        self.store.update(trade, now, sales=n)
        try:
            self.broker.market_order(OPPOSITE[trade["side"]], left, self._id(trade, f"x{n}"), closing=True)
        except Refused as e:
            log.error("saída recusada, tento de novo em %d s: %s", SETTLE.seconds, e)
            return
        self._on_saindo(trade, now)

    def _on_saindo(self, trade: dict, now: datetime) -> None:
        n = trade["sales"]
        order = self.broker.order(self._id(trade, f"x{n}")) if n else None
        if order is not None and order["status"] in ALIVE:
            return
        if order is None and n and self._settling(trade, now):
            return
        self._send_exit(trade, now)  # sai do que sobrou; se não sobrou nada, encerra

    def _exits(self, trade: dict) -> list[dict]:
        """Todas as ordens de saída desta operação que executaram algo."""
        legs = [f"{k}{n}" for n in range(1, trade["protections"] + 1) for k in ("s", "t")]
        orders = [self.broker.leg(self._id(trade, i)) for i in legs]
        orders += [self.broker.order(self._id(trade, f"x{n}")) for n in range(1, trade["sales"] + 1)]
        return [o for o in orders if o and float(o["executedQty"]) > 0]

    def _left(self, trade: dict) -> float:
        return self.broker.round_qty(trade["qty"] - sum(float(o["executedQty"]) for o in self._exits(trade)))

    def _finish(self, trade: dict, now: datetime, reason: str) -> None:
        self._unprotect(trade)  # em Futuros a outra ordem continuaria aberta e pegaria a próxima posição
        rate = self.cfg.params.fee
        exits = [self.broker.fills(o, rate) for o in self._exits(trade)]
        qty, value = sum(f.qty for f in exits), sum(f.value for f in exits)
        # Se o ambiente de teste cobrar menos que a conta real, desconta a taxa real: o placar não pode enganar.
        fees = max(trade["fees"] + sum(f.fee for f in exits), rate * (trade["cost"] + value))
        entered = trade["cost"] / trade["entry_price"]
        gross = sign(trade["side"]) * (value - trade["entry_price"] * min(qty, entered))
        result = gross - fees + self.broker.funding(datetime.fromisoformat(trade["created"]))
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
