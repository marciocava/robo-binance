"""Linha de comando do robô. Só opera com saldo fictício (Spot Testnet ou Futuros do Demo Trading).

robo-binance run                         robô no ar (é o que o Coolify executa)
robo-binance teste                       abre uma posição pequena, põe stop e alvo, cancela e fecha
robo-binance status                      saldo, operação aberta e placar
robo-binance fechar                      fecha agora a posição aberta pelo robô
robo-binance pausar / retomar            para ou libera novas entradas
robo-binance backtest [--dias 1095]      testa as versões no histórico real
robo-binance painel                      coletor do painel do Grafana (só leitura)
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
from .engine import SIDE_NAME, Engine
from .exchange import BROKERS, Broker, MarketData, funding_history
from .store import Store

log = logging.getLogger("robo_binance")


def run(cfg: config.Settings, store: Store, stop: threading.Event, every: float = 10) -> None:
    if not cfg.key or not cfg.secret:
        log.warning("sem %s: robô ocioso", cfg.key_names)
        stop.wait()
        return
    broker = BROKERS[cfg.market](cfg.key, cfg.secret)
    engine = Engine(cfg, store, MarketData(cfg.data_url), broker)
    for other in BROKERS.keys() - {cfg.market}:
        if store.open_trade(other):
            log.warning("há uma operação aberta em %s; ela só é acompanhada com ROBO_MERCADO=%s", other, other)
    connected, last_error = False, None
    while not stop.is_set():
        try:
            if not connected:
                broker.connect()
                log.info(
                    "no ar em %s: ROBO_AUTO=%s, candle de %s, saldo de %.2f USDT",
                    broker.name,
                    "on" if cfg.auto else "off",
                    cfg.timeframe,
                    broker.balance(),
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
    broker = engine.broker
    price = broker.price()
    say(f"{broker.name}: saldo de {broker.balance():.2f} USDT, BTC a {price:.2f}")
    # Em Futuros testa a venda, que é o que o Spot não faz.
    side = "sell" if engine.cfg.params.short else "buy"
    value = max(20.0, broker.min_value() * 1.5)  # folga: o mínimo muda em cada mercado
    say(f"1/3 Enviando {SIDE_NAME[side]} de cerca de {value:.0f} USDT de BTC, com stop e alvo a 2%...")
    trade = engine.enter(datetime.now(UTC), "teste", side, price, 0.02, 0.02, value)
    for _ in range(10):
        if trade is None or trade["state"] != "enviando":
            break
        wait(2)
        engine.manage(trade, datetime.now(UTC))
    if trade is None or trade["state"] != "protegida":
        say(f"NÃO DEU: {trade['reason'] or trade['state'] if trade else 'saldo insuficiente'}")
        return False
    say(f"    Entrada a {trade['entry_price']:.2f}; stop {trade['stop']:.2f} e alvo {trade['target']:.2f} na Binance")
    say("2/3 Esperando 5 segundos...")
    wait(5)
    say("3/3 Cancelando a proteção e fechando...")
    return close_trade(engine, trade, say, wait)


def close_trade(engine: Engine, trade: dict, say=print, wait=time.sleep) -> bool:
    engine.close(trade, datetime.now(UTC), "fechada à mão")
    for _ in range(20):
        if trade["state"] not in ("enviando", "saindo"):
            break
        wait(2)
        engine.manage(trade, datetime.now(UTC))
    if trade["state"] != "fechada":
        say(f"ATENÇÃO: não confirmei o fechamento (situação: {trade['state']}). O robô continua tentando.")
        return False
    say(f"FUNCIONOU: posição fechada. Resultado {trade['result']:+.2f} USDT, com taxas da conta real.")
    return True


def print_status(cfg: config.Settings, store: Store, broker: Broker) -> None:
    paused = ", pausado" if store.get("pausado") == "sim" else ""
    print(f"ROBO_AUTO={'on' if cfg.auto else 'off'}{paused}, candle de {cfg.timeframe}")
    print(f"{broker.name}: saldo livre de {broker.balance():.2f} USDT")
    s = store.summary()
    print(f"Placar: {s['result']:+.2f} USDT em {s['trades']} operações, {s['wins']} com lucro")
    for t in store.recent():
        result = "" if t["result"] is None else f" {t['result']:+.2f} USDT"
        print(
            f"  {t['created']} {t['market']} {t['strategy']} {SIDE_NAME[t['side']]} {t['state']}{result} {t['reason']}"
        )


def download_funding(start: datetime) -> list[tuple[datetime, float]]:
    try:
        rows = funding_history(int(start.timestamp() * 1000))
    except ccxt.BaseError as e:
        print(f"Sem o histórico de funding ({type(e).__name__}): usando 0,01% a cada 8 horas.", file=sys.stderr)
        return []
    return [(datetime.fromtimestamp(t / 1000, UTC), rate) for t, rate in rows]


def stop_on_signal() -> threading.Event:
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    return stop


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        prog="robo-binance", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("run", "teste", "status", "fechar", "pausar", "retomar", "painel"):
        sub.add_parser(name)
    bt = sub.add_parser("backtest")
    bt.add_argument("--dias", type=int, default=1095)
    bt.add_argument("--arquivos", help="pasta com BTCUSDT-5m-*.zip e BTCUSDT-fundingRate-*.zip")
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
        funding = backtest.NO_FUNDING
        if cfg.market == "futuros":
            rates = backtest.read_funding(args.arquivos) if args.arquivos else download_funding(bars[0].ts)
            funding = backtest.fill_funding(rates, bars[0].ts, bars[-1].ts)
        print(backtest.report(bars, cfg.params, cfg.risk, cfg.max_position, funding))
        return

    if args.cmd == "painel":
        from . import painel  # só este comando usa o Postgres

        painel.run(cfg, stop_on_signal())
        return

    store = Store(cfg.db_path, cfg.market)
    if args.cmd in ("pausar", "retomar"):
        store.put("pausado", "sim" if args.cmd == "pausar" else "nao")
        print("Robô pausado: nenhuma entrada nova." if args.cmd == "pausar" else "Robô liberado.")
        return
    if args.cmd == "run":
        run(cfg, store, stop_on_signal())
        return

    if not cfg.key or not cfg.secret:
        sys.exit(f"Faltam {cfg.key_names}.")
    broker = BROKERS[cfg.market](cfg.key, cfg.secret)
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
