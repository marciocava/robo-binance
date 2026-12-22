"""Imita as respostas da API da Binance usadas pelo robô, com um preço que o teste controla."""

import math

import ccxt


class FakeApi:
    def __init__(self, price=50000.0, fee=0.001):
        self.last, self.fee = price, fee
        self.orders: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.balances = {"USDT": 10000.0, "BTC": 1.0}
        self.fail: dict[str, list] = {}  # método -> exceções; ("depois", exc) executa e só então falha
        self.sent: list[str] = []

    def _maybe_fail(self, name, action):
        self.sent.append(name)
        queue = self.fail.get(name)
        exc = queue.pop(0) if queue else None
        if isinstance(exc, tuple):
            action()
            raise exc[1]
        if exc:
            raise exc
        return action()

    def amount_to_precision(self, _symbol, qty):
        value = math.floor(qty * 1e5 + 1e-6) / 1e5
        if value <= 0:
            raise ccxt.InvalidOrder("menor que o mínimo")
        return f"{value:.5f}"

    def price_to_precision(self, _symbol, price):
        return f"{price:.2f}"

    def market(self, _symbol):
        return {"limits": {"cost": {"min": 5.0}}}

    def public_get_ticker_price(self, _params):
        return {"price": str(self.last)}

    def private_get_account(self, _params):
        return {"balances": [{"asset": k, "free": str(v)} for k, v in self.balances.items()]}

    def _new(self, cid, side, kind, qty, **extra):
        assert cid not in self.orders, "identificador repetido"
        self.orders[cid] = {
            "orderId": len(self.orders) + 1,
            "side": side,
            "type": kind,
            "origQty": qty,
            "executedQty": "0",
            "status": "NEW",
            **extra,
        }
        return self.orders[cid]

    def _fill(self, order, price):
        qty = float(order["origQty"])
        order.update(status="FILLED", executedQty=order["origQty"])
        asset, commission = ("BTC", qty * self.fee) if order["side"] == "BUY" else ("USDT", qty * price * self.fee)
        self.trades.append(
            {
                "orderId": order["orderId"],
                "qty": str(qty),
                "price": str(price),
                "quoteQty": str(qty * price),
                "commission": str(commission),
                "commissionAsset": asset,
            }
        )

    def private_post_order(self, p):
        assert p["type"] == "MARKET"

        def go():
            self._fill(self._new(p["newClientOrderId"], p["side"], "MARKET", p["quantity"]), self.last)

        return self._maybe_fail(p["side"], go)

    def private_post_orderlist_oco(self, p):
        def go():
            if not float(p["belowStopPrice"]) < self.last < float(p["abovePrice"]):
                raise ccxt.InvalidOrder("preço além do stop ou do alvo")
            stop = self._new(p["belowClientOrderId"], "SELL", p["belowType"], p["quantity"], at=p["belowStopPrice"])
            target = self._new(p["aboveClientOrderId"], "SELL", "LIMIT_MAKER", p["quantity"], at=p["abovePrice"])
            stop["pair"], target["pair"] = target, stop

        return self._maybe_fail("OCO", go)

    def private_get_order(self, p):
        if p["origClientOrderId"] not in self.orders:
            raise ccxt.OrderNotFound("não existe")
        return self.orders[p["origClientOrderId"]]

    def private_delete_order(self, p):
        order = self.orders.get(p["origClientOrderId"])
        if order is None or order["status"] != "NEW":
            raise ccxt.OrderNotFound("não está aberta")
        order["status"] = order["pair"]["status"] = "CANCELED"

    def private_get_mytrades(self, p):
        return [t for t in self.trades if t["orderId"] == p["orderId"]]

    def move(self, price):
        self.last = price
        for o in list(self.orders.values()):
            if o["status"] == "NEW":
                hit = price >= float(o["at"]) if o["type"] == "LIMIT_MAKER" else price <= float(o["at"])
                if hit:
                    self._fill(o, float(o["at"]))
                    o["pair"]["status"] = "EXPIRED"

    def alive(self):
        return [o for o in self.orders.values() if o["status"] == "NEW"]
