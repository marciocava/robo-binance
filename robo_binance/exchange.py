"""Acesso à Binance com ccxt. Preços vêm do mercado real (dados públicos, sem chave);
ordens vão SÓ para a Spot Testnet, que tem saldo fictício e um livro de ofertas próprio."""

import time
from dataclasses import dataclass

import ccxt

from .strategy import Bar, from_klines

SYMBOL, MARKET = "BTCUSDT", "BTC/USDT"
BASE, QUOTE = "BTC", "USDT"
TESTNET = "https://testnet.binance.vision/"
ALIVE = ("NEW", "PARTIALLY_FILLED", "PENDING_NEW")

Refused = ccxt.ExchangeError  # a Binance respondeu que não
Uncertain = ccxt.NetworkError  # não sabemos se a ordem chegou


class MarketData:
    """Candles públicos do mercado real."""

    def __init__(self, base_url: str):
        self.api = ccxt.binance({"enableRateLimit": True, "timeout": 15000})
        self.api.urls["api"]["public"] = f"{base_url}/api/v3"

    def klines(self, timeframe: str, limit: int = 1000, start_ms: int | None = None) -> list[Bar]:
        query = {"symbol": SYMBOL, "interval": timeframe, "limit": limit}
        if start_ms is not None:
            query["startTime"] = start_ms
        return from_klines(self.api.public_get_klines(query))


@dataclass(frozen=True)
class Fills:
    qty: float
    value: float  # USDT
    fee: float  # em USDT
    fee_base: float  # parte da taxa descontada em BTC


class SpotTestnet:
    def __init__(self, key: str, secret: str):
        self.api = ccxt.binance(
            {
                "apiKey": key,
                "secret": secret,
                "enableRateLimit": True,
                "timeout": 15000,
                "options": {
                    "defaultType": "spot",
                    "fetchMarkets": {"types": ["spot"]},
                    "adjustForTimeDifference": True,
                },
            }
        )
        self.api.set_sandbox_mode(True)
        # Trava: este robô não opera dinheiro real. Não existe opção para desligar.
        for name in ("public", "private"):
            if not self.api.urls["api"][name].startswith(TESTNET):
                raise RuntimeError("PARADO: o endereço de ordens não é o da Testnet")
        self.stop_type = "STOP_LOSS"

    def connect(self) -> None:
        info = self.api.load_markets()[MARKET]["info"]
        # Stop a mercado garante a saída; o stop-limite é só o plano B.
        self.stop_type = "STOP_LOSS" if "STOP_LOSS" in info["orderTypes"] else "STOP_LOSS_LIMIT"

    def balance(self, asset: str) -> float:
        account = self.api.private_get_account({"omitZeroBalances": "true"})
        return next((float(b["free"]) for b in account["balances"] if b["asset"] == asset), 0.0)

    def price(self) -> float:
        return float(self.api.public_get_ticker_price({"symbol": SYMBOL})["price"])

    def round_qty(self, qty: float) -> float:
        """Arredonda para baixo, no passo do ativo. 0 se for menor que o mínimo."""
        try:
            return float(self.api.amount_to_precision(MARKET, qty))
        except ccxt.InvalidOrder:
            return 0.0

    def min_value(self) -> float:
        return float(self.api.market(MARKET)["limits"]["cost"]["min"] or 5)

    def market_order(self, side: str, qty: float, client_id: str) -> None:
        self.api.private_post_order(
            {
                "symbol": SYMBOL,
                "side": side,
                "type": "MARKET",
                "quantity": self.api.amount_to_precision(MARKET, qty),
                "newClientOrderId": client_id,
            }
        )

    def protect(self, qty: float, stop: float, target: float, stop_id: str, target_id: str) -> None:
        """OCO de venda: alvo e stop ficam na Binance; quando um executa, o outro é cancelado."""
        order = {
            "symbol": SYMBOL,
            "side": "SELL",
            "quantity": self.api.amount_to_precision(MARKET, qty),
            "aboveType": "LIMIT_MAKER",
            "abovePrice": self.api.price_to_precision(MARKET, target),
            "aboveClientOrderId": target_id,
            "belowType": self.stop_type,
            "belowStopPrice": self.api.price_to_precision(MARKET, stop),
            "belowClientOrderId": stop_id,
        }
        if self.stop_type == "STOP_LOSS_LIMIT":
            order["belowPrice"] = self.api.price_to_precision(MARKET, stop * 0.995)
            order["belowTimeInForce"] = "GTC"
        self.api.private_post_orderlist_oco(order)

    def order(self, client_id: str) -> dict | None:
        """None se a Binance não conhece a ordem."""
        try:
            return self.api.private_get_order({"symbol": SYMBOL, "origClientOrderId": client_id})
        except ccxt.OrderNotFound:
            return None

    def cancel(self, client_id: str) -> bool:
        """Cancelar uma perna do OCO cancela as duas. False se já não estava aberta."""
        try:
            self.api.private_delete_order({"symbol": SYMBOL, "origClientOrderId": client_id})
            return True
        except ccxt.OrderNotFound:
            return False

    def fills(self, order: dict, fee_rate: float) -> Fills:
        """Execuções da ordem. Uma taxa cobrada em outra moeda (BNB) é estimada por `fee_rate`."""
        executed = float(order["executedQty"])
        for _ in range(5):  # a lista de negócios pode demorar um instante
            rows = self.api.private_get_mytrades({"symbol": SYMBOL, "orderId": order["orderId"]})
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
