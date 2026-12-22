"""Acesso à Binance com ccxt. Preços vêm do mercado real (dados públicos, sem chave).
Ordens vão SÓ para ambientes de saldo fictício: Spot Testnet ou Futuros do Demo Trading."""

import logging
import time
from dataclasses import dataclass
from datetime import datetime

import ccxt

from .strategy import Bar, from_klines

log = logging.getLogger(__name__)

SYMBOL = "BTCUSDT"
BASE, QUOTE = "BTC", "USDT"
ALIVE = ("NEW", "PARTIALLY_FILLED", "PENDING_NEW")

Refused = ccxt.ExchangeError  # a Binance respondeu que não
Uncertain = ccxt.NetworkError  # não sabemos se a ordem chegou


class MarketData:
    """Candles públicos do mercado real (Spot, o mais líquido; o de Futuros anda junto)."""

    def __init__(self, base_url: str):
        self.api = ccxt.binance({"enableRateLimit": True, "timeout": 15000})
        self.api.urls["api"]["public"] = f"{base_url}/api/v3"

    def klines(self, timeframe: str, limit: int = 1000, start_ms: int | None = None) -> list[Bar]:
        query = {"symbol": SYMBOL, "interval": timeframe, "limit": limit}
        if start_ms is not None:
            query["startTime"] = start_ms
        return from_klines(self.api.public_get_klines(query))


def funding_history(start_ms: int) -> list[list]:
    """[(horário em ms, taxa)] do contrato real, pela API pública de Futuros."""
    api = ccxt.binance({"enableRateLimit": True, "timeout": 15000})
    rows: list[list] = []
    while True:
        page = api.fapipublic_get_fundingrate({"symbol": SYMBOL, "startTime": start_ms, "limit": 1000})
        rows += [[int(r["fundingTime"]), float(r["fundingRate"])] for r in page]
        if len(page) < 1000:
            return rows
        start_ms = rows[-1][0] + 1


@dataclass(frozen=True)
class Fills:
    qty: float
    value: float  # USDT
    fee: float  # em USDT
    fee_base: float  # parte da taxa descontada em BTC


class Broker:
    """O que Spot e Futuros têm em comum. `leg` é uma ordem de stop ou de alvo."""

    name: str
    market: str  # símbolo no ccxt
    allowed: str  # único endereço para onde as ordens podem ir
    kind: str  # tipo de mercado no ccxt

    def __init__(self, key: str, secret: str):
        self.api = ccxt.binance(
            {
                "apiKey": key,
                "secret": secret,
                "enableRateLimit": True,
                "timeout": 15000,
                "options": {"fetchMarkets": {"types": [self.kind]}, "adjustForTimeDifference": True},
            }
        )
        self._practice()
        # Trava: este robô não opera dinheiro real. Não existe opção para desligar.
        for name in self._routes():
            if not self.api.urls["api"][name].startswith(self.allowed):
                raise RuntimeError(f"PARADO: o endereço de ordens não é o de saldo fictício ({name})")

    def round_qty(self, qty: float) -> float:
        """Arredonda para baixo, no passo do ativo. 0 se for menor que o mínimo."""
        try:
            return float(self.api.amount_to_precision(self.market, qty))
        except ccxt.InvalidOrder:
            return 0.0

    def min_value(self) -> float:
        """Menor posição aceita, em USDT."""
        return float(self.api.market(self.market)["limits"]["cost"]["min"] or self.default_min)

    def _qty(self, qty: float) -> str:
        return self.api.amount_to_precision(self.market, qty)

    def _price(self, price: float) -> str:
        return self.api.price_to_precision(self.market, price)

    @staticmethod
    def _found(call, params: dict) -> dict | None:
        """None se a Binance não conhece a ordem."""
        try:
            return call(params)
        except ccxt.OrderNotFound:
            return None

    def fills(self, order: dict, fee_rate: float) -> Fills:
        """Execuções da ordem. Uma taxa cobrada em outra moeda (BNB) é estimada por `fee_rate`."""
        executed = float(order["executedQty"])
        for _ in range(5):  # a lista de negócios pode demorar um instante
            rows = self._trades({"symbol": SYMBOL, "orderId": order["orderId"]})
            if sum(float(r["qty"]) for r in rows) >= executed * 0.999999:
                break
            time.sleep(1)
        else:
            raise ccxt.NetworkError("a lista de negócios da ordem ainda está incompleta")
        value = fee = fee_base = 0.0
        for r in rows:
            quote, commission = float(r["quoteQty"]), float(r["commission"])
            value += quote
            if r["commissionAsset"] == BASE:
                fee_base += commission
                fee += commission * float(r["price"])
            elif r["commissionAsset"] == QUOTE:
                fee += commission
            else:
                fee += quote * fee_rate
        return Fills(executed, value, fee, fee_base)


class SpotTestnet(Broker):
    name = "Spot Testnet"
    market, kind = "BTC/USDT", "spot"
    allowed = "https://testnet.binance.vision/"
    default_min = 5.0
    stop_type = "STOP_LOSS"

    def _practice(self) -> None:
        self.api.set_sandbox_mode(True)

    def _routes(self) -> list[str]:
        return ["public", "private"]

    def connect(self) -> None:
        info = self.api.load_markets()[self.market]["info"]
        # Stop a mercado garante a saída; o stop-limite é só o plano B.
        self.stop_type = "STOP_LOSS" if "STOP_LOSS" in info["orderTypes"] else "STOP_LOSS_LIMIT"

    def balance(self, asset: str = QUOTE) -> float:
        account = self.api.private_get_account({"omitZeroBalances": "true"})
        return next((float(b["free"]) for b in account["balances"] if b["asset"] == asset), 0.0)

    def price(self) -> float:
        return float(self.api.public_get_ticker_price({"symbol": SYMBOL})["price"])

    def min_exit(self) -> float:
        """Sobra menor que isto não pode ser vendida."""
        return self.min_value()

    def funding(self, _since: datetime) -> float:
        return 0.0

    def market_order(self, side: str, qty: float, client_id: str, closing: bool = False) -> None:
        self.api.private_post_order(
            {
                "symbol": SYMBOL,
                "side": side.upper(),
                "type": "MARKET",
                "quantity": self._qty(qty),
                "newClientOrderId": client_id,
            }
        )

    def protect(self, side: str, qty: float, stop: float, target: float, stop_id: str, target_id: str) -> None:
        """OCO de venda: alvo e stop ficam na Binance; quando um executa, o outro é cancelado."""
        order = {
            "symbol": SYMBOL,
            "side": side.upper(),
            "quantity": self._qty(qty),
            "aboveType": "LIMIT_MAKER",
            "abovePrice": self._price(target),
            "aboveClientOrderId": target_id,
            "belowType": self.stop_type,
            "belowStopPrice": self._price(stop),
            "belowClientOrderId": stop_id,
        }
        if self.stop_type == "STOP_LOSS_LIMIT":
            order["belowPrice"] = self._price(stop * 0.995)
            order["belowTimeInForce"] = "GTC"
        self.api.private_post_orderlist_oco(order)

    def order(self, client_id: str) -> dict | None:
        return self._found(self.api.private_get_order, {"symbol": SYMBOL, "origClientOrderId": client_id})

    leg = order

    def unprotect(self, stop_id: str, _target_id: str) -> bool:
        """Cancelar uma perna do OCO cancela as duas. False se o stop já não estava aberto."""
        params = {"symbol": SYMBOL, "origClientOrderId": stop_id}
        return self._found(self.api.private_delete_order, params) is not None

    def _trades(self, params: dict) -> list[dict]:
        return self.api.private_get_mytrades(params)


class DemoFutures(Broker):
    """Futuros USDT-M do Binance Demo Trading: compra e vende a descoberto, sem alavancar (1x)."""

    name = "Futuros do Demo Trading"
    market, kind = "BTC/USDT:USDT", "linear"
    allowed = "https://demo-fapi.binance.com/"
    default_min = 100.0

    def _practice(self) -> None:
        self.api.enable_demo_trading(True)

    def _routes(self) -> list[str]:
        return [n for n in self.api.urls["api"] if n.startswith("fapiPublic") or n.startswith("fapiPrivate")]

    def connect(self) -> None:
        self.api.load_markets()
        # Uma posição só por vez no contrato, sem alavancagem e com margem isolada.
        if str(self.api.fapiprivate_get_positionside_dual()["dualSidePosition"]).lower() == "true":
            self.api.fapiprivate_post_positionside_dual({"dualSidePosition": "false"})
        self.api.fapiprivate_post_leverage({"symbol": SYMBOL, "leverage": 1})
        position = self.api.fapiprivatev3_get_positionrisk({"symbol": SYMBOL})
        if not any(float(p["positionAmt"]) for p in position):
            try:
                self.api.fapiprivate_post_margintype({"symbol": SYMBOL, "marginType": "ISOLATED"})
            except ccxt.ExchangeError as e:
                if "-4046" not in str(e):  # -4046: já estava isolada
                    log.warning("segue com margem cruzada (1x, com stop): %s", e)

    def balance(self, asset: str = QUOTE) -> float:
        rows = self.api.fapiprivatev3_get_balance()
        return next((float(b["availableBalance"]) for b in rows if b["asset"] == asset), 0.0)

    def price(self) -> float:
        return float(self.api.fapipublic_get_ticker_price({"symbol": SYMBOL})["price"])

    def min_exit(self) -> float:
        return 0.0  # reduzir posição não tem valor mínimo

    def funding(self, since: datetime) -> float:
        """Funding recebido (ou pago, se negativo) desde a entrada, em USDT."""
        rows = self.api.fapiprivate_get_income(
            {"symbol": SYMBOL, "incomeType": "FUNDING_FEE", "startTime": int(since.timestamp() * 1000), "limit": 1000}
        )
        return sum(float(r["income"]) for r in rows)

    def market_order(self, side: str, qty: float, client_id: str, closing: bool = False) -> None:
        order = {
            "symbol": SYMBOL,
            "side": side.upper(),
            "type": "MARKET",
            "quantity": self._qty(qty),
            "newClientOrderId": client_id,
        }
        if closing:
            order["reduceOnly"] = "true"  # nunca abre posição do lado contrário
        self.api.fapiprivate_post_order(order)

    def protect(self, side: str, qty: float, stop: float, target: float, stop_id: str, target_id: str) -> None:
        """Futuros não tem OCO: são duas ordens que só reduzem a posição. O stop vai primeiro.
        Quando uma executa, o robô cancela a outra."""
        for kind, price, client_id in (("STOP_MARKET", stop, stop_id), ("TAKE_PROFIT_MARKET", target, target_id)):
            self.api.fapiprivate_post_algoorder(
                {
                    "algoType": "CONDITIONAL",
                    "symbol": SYMBOL,
                    "side": side.upper(),
                    "type": kind,
                    "quantity": self._qty(qty),
                    "triggerPrice": self._price(price),
                    "workingType": "CONTRACT_PRICE",
                    "reduceOnly": "true",
                    "clientAlgoId": client_id,
                }
            )

    def order(self, client_id: str) -> dict | None:
        return self._found(self.api.fapiprivate_get_order, {"symbol": SYMBOL, "origClientOrderId": client_id})

    def leg(self, client_id: str) -> dict | None:
        """Enquanto não dispara é uma ordem condicional; ao disparar vira uma ordem comum."""
        algo = self._found(self.api.fapiprivate_get_algoorder, {"clientAlgoId": client_id})
        if algo is None:
            return None
        if algo.get("actualOrderId"):
            params = {"symbol": SYMBOL, "orderId": algo["actualOrderId"]}
            order = self._found(self.api.fapiprivate_get_order, params)
            # Acabou de disparar e a ordem ainda não aparece: continua valendo.
            return order or {"status": "NEW", "executedQty": "0"}
        status = "NEW" if algo["algoStatus"] in ("NEW", "TRIGGERING", "TRIGGERED") else algo["algoStatus"]
        return {"status": status, "executedQty": "0"}

    def unprotect(self, stop_id: str, target_id: str) -> bool:
        """Cancela as duas ordens. False se o stop já não estava aberto."""
        self._cancel(target_id)
        return self._cancel(stop_id)

    def _cancel(self, client_id: str) -> bool:
        leg = self.leg(client_id)
        if leg is None or leg["status"] not in ALIVE:
            return False
        return self._found(self.api.fapiprivate_delete_algoorder, {"clientAlgoId": client_id}) is not None

    def _trades(self, params: dict) -> list[dict]:
        return self.api.fapiprivate_get_usertrades(params)


BROKERS = {"spot": SpotTestnet, "futuros": DemoFutures}
