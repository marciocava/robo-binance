"""Linha de comando do robô. Só opera na Binance Spot Testnet (saldo fictício).

robo-binance run                         robô no ar (é o que o Coolify executa)
robo-binance teste                       compra ~20 USDT, põe stop e alvo, cancela e vende
robo-binance status                      saldo, operação aberta e placar
robo-binance fechar                      vende agora a posição aberta pelo robô
robo-binance pausar / retomar            para ou libera novas compras
robo-binance backtest [--dias 1095]      testa as versões no histórico real
"""

import argparse
import logging
import signal
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import ccxt

from . import backtest, config
from .engine import Engine
from .exchange import BASE, QUOTE, MarketData, SpotTestnet
from .store import Store

log = logging.getLogger("robo_binance")


def run(cfg: config.Settings, store: Store, stop: threading.Event, every: float = 10) -> None:
    if not cfg.key or not cfg.secret:
        log.warning("sem BINANCE_TESTNET_KEY e BINANCE_TESTNET_SECRET: robô ocioso")
        stop.wait()
        return
    broker = SpotTestnet(cfg.key, cfg.secret)
    engine = Engine(cfg, store, MarketData(cfg.data_url), broker)
    connected, last_error = False, None
    while not stop.is_set():
        try:
            if not connected:
                broker.connect()
                log.info(
                    "no ar na Testnet: ROBO_AUTO=%s, candle de %s, saldo de %.2f USDT",
                    "on" if cfg.auto else "off",
                    cfg.timeframe,
                    broker.balance(QUOTE),
                )
                connected = True
            with store.lock():
                engine.step()
            last_error = None
        except ccxt.BaseError as e:
            text = f"{type(e).__name__}: {e}"
            if text != last_error:  # não repete a mesma falha a cada volta
                log.warning("Binance: %s", text)
            last_error = text
        stop.wait(every)


def test_trade(engine: Engine, store: Store, say=print, wait=time.sleep) -> bool:
    if store.open_trade():
        say("PARADO: o robô já tem uma operação aberta. Veja com: robo-binance status")
        return False
    price = engine.broker.price()
    say(f"Testnet: saldo de {engine.broker.balance(QUOTE):.2f} USDT, BTC a {price:.2f}")
    say("1/3 Comprando cerca de 20 USDT de BTC, com stop 2% abaixo e alvo 2% acima...")
    trade = engine.enter(datetime.now(UTC), "teste", price, 0.02, 0.02, 20)
    for _ in range(10):
        if trade is None or trade["state"] != "enviando":
            break
        wait(2)
        engine.manage(trade, datetime.now(UTC))
    if trade is None or trade["state"] != "protegida":
        say(f"NÃO DEU: {trade['reason'] or trade['state'] if trade else 'saldo insuficiente'}")
        return False
    say(f"    Comprado a {trade['entry_price']:.2f}; stop {trade['stop']:.2f} e alvo {trade['target']:.2f} na Binance")
    say("2/3 Esperando 5 segundos...")
    wait(5)
    say("3/3 Cancelando a proteção e vendendo...")
    return close_trade(engine, trade, say, wait)


def close_trade(engine: Engine, trade: dict, say=print, wait=time.sleep) -> bool:
    engine.close(trade, datetime.now(UTC), "fechada à mão")
    for _ in range(20):
        if trade["state"] not in ("enviando", "vendendo"):
            break
        wait(2)
        engine.manage(trade, datetime.now(UTC))
    if trade["state"] != "fechada":
        say(f"ATENÇÃO: não confirmei a venda (situação: {trade['state']}). O robô continua tentando.")
        return False
    say(f"FUNCIONOU: vendido. Resultado {trade['result']:+.2f} USDT, com taxas da conta real.")
    return True


def print_status(cfg: config.Settings, store: Store, broker: SpotTestnet) -> None:
    paused = ", pausado" if store.get("pausado") == "sim" else ""
    print(f"ROBO_AUTO={'on' if cfg.auto else 'off'}{paused}, candle de {cfg.timeframe}")
    print(f"Saldo livre na Testnet: {broker.balance(QUOTE):.2f} USDT e {broker.balance(BASE):.5f} BTC")
    s = store.summary()
    print(f"Placar: {s['result']:+.2f} USDT em {s['trades']} operações, {s['wins']} com lucro")
    for t in store.recent():
        result = "" if t["result"] is None else f" {t['result']:+.2f} USDT"
        print(f"  {t['created']} {t['strategy']} {t['state']}{result} {t['reason']}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        prog="robo-binance", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("run", "teste", "status", "fechar", "pausar", "retomar"):
        sub.add_parser(name)
    bt = sub.add_parser("backtest")
    bt.add_argument("--dias", type=int, default=1095)
    bt.add_argument("--arquivos", help="pasta com BTCUSDT-5m-*.zip, em vez de baixar pela API")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = config.load()

    if args.cmd == "backtest":
        end = datetime.now(UTC)
        print("Lendo candles e calculando, pode levar alguns minutos...", file=sys.stderr, flush=True)
        if args.arquivos:
            bars = backtest.read_files(args.arquivos)
        else:
            bars = backtest.download(MarketData(cfg.data_url), end - timedelta(days=args.dias), end)
        if not bars:
            sys.exit("Nenhum candle encontrado.")
        print(backtest.report(bars, cfg.params, cfg.risk, cfg.max_position))
        return

    store = Store(cfg.db_path)
    if args.cmd in ("pausar", "retomar"):
        store.put("pausado", "sim" if args.cmd == "pausar" else "nao")
        print("Robô pausado: nenhuma compra nova." if args.cmd == "pausar" else "Robô liberado.")
        return
    if args.cmd == "run":
        stop = threading.Event()
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: stop.set())
        run(cfg, store, stop)
        return

    if not cfg.key or not cfg.secret:
        sys.exit("Faltam BINANCE_TESTNET_KEY e BINANCE_TESTNET_SECRET.")
    broker = SpotTestnet(cfg.key, cfg.secret)
    engine = Engine(cfg, store, None, broker)  # estes comandos não leem candles
    try:
        broker.connect()
        if args.cmd == "status":
            print_status(cfg, store, broker)
            return
        with store.lock():
            if args.cmd == "teste":
                ok = test_trade(engine, store)
            else:
                trade = store.open_trade()
                ok = close_trade(engine, trade) if trade else print("Nenhuma posição aberta pelo robô.") is None
        sys.exit(0 if ok else 1)
    except ccxt.BaseError as e:
        sys.exit(f"NÃO DEU: {type(e).__name__}: {e}\nSe houver operação aberta, o robô no ar continua cuidando dela.")


if __name__ == "__main__":
    main()
