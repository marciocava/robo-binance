# robo-binance

Robô de BTC/USDT na **Binance Spot Testnet** (saldo fictício). Compra rompimento de topo com
volume e deixa stop e alvo guardados na Binance. É independente do robô de WIN/WDO.

**Só opera na Testnet.** O endereço de ordens é travado no código e não há opção para a conta real.

## Por que Spot

A Binance não oferece futuros a residentes no Brasil, e a margem foi restringida em 27/10/2026
([BitNotícias](https://bitnoticias.com.br/regulacao/binance-brasil-migracao-contas-deslistagem-tokens-margem/)).
No Spot o robô só compra: não vende a descoberto, não alavanca e não corre risco de liquidação.

## Regras

| Regra | Como está no código |
|---|---|
| Candle | 1 hora (`ROBO_TIMEFRAME`: 5m, 15m ou 1h), do mercado real; decide só com o candle fechado |
| Gatilho | fecha acima da máxima dos 20 candles anteriores |
| Volume | pelo menos 1,5x a média dos 20 anteriores |
| Stop | 1,5x o ATR de 14 candles |
| Alvo | 2x o stop, puxado para 0,05% antes da resistência mais próxima do H1 (topos das últimas 60 horas) |
| Taxas | não entra se o ganho líquido no alvo for menor que a perda líquida no stop (0,1% por ordem mais deslize) |
| Stop móvel | desligado; com `ROBO_STOP_MOVEL=on`, ao ganhar o tamanho do risco o stop vai para a entrada e segue o preço |
| Tamanho | perde cerca de 10 USDT no stop (`ROBO_RISCO_USDT`), com posição de até 1.000 USDT |
| Limites | uma posição por vez; para de comprar no dia ao perder 30 USDT (`ROBO_PERDA_DIA_USDT`) |

A Testnet tem preço próprio, diferente do mercado. Por isso o sinal vem do mercado real, e o stop e o alvo
são aplicados na mesma distância percentual sobre o preço da compra. O resultado registrado desconta sempre pelo
menos a taxa da conta real. A Testnet é zerada cerca de uma vez por mês; uma operação aberta nessa hora
é encerrada como "perdida", sem resultado.

## Backtest: nenhuma versão deu lucro

Preços reais de 01/01/2023 a 21/12/2026, em USDT, 0,1% de taxa por ordem, risco de 10 USDT por operação.
A prova (2026) ficou separada da comparação.

| Candle | Alvo na resistência | Stop móvel | Op. antes | Acerto | Resultado | Fator | Pior queda | Op. prova | Acerto | Resultado | Fator | Pior queda |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 5m | sim | não | 298 | 31% | -758 | 0.55 | 784 | 87 | 29% | -238 | 0.52 | 260 |
| 5m | sim | sim | 302 | 28% | -856 | 0.40 | 890 | 88 | 25% | -300 | 0.30 | 310 |
| 5m | não | não | 498 | 31% | -1234 | 0.55 | 1259 | 175 | 26% | -562 | 0.45 | 582 |
| 5m | não | sim | 505 | 29% | -1334 | 0.42 | 1360 | 177 | 25% | -568 | 0.31 | 576 |
| 15m | sim | não | 430 | 33% | -856 | 0.65 | 922 | 105 | 34% | -210 | 0.64 | 228 |
| 15m | sim | sim | 435 | 36% | -836 | 0.56 | 888 | 107 | 29% | -275 | 0.43 | 291 |
| 15m | não | não | 790 | 33% | -1679 | 0.62 | 1763 | 216 | 31% | -536 | 0.57 | 536 |
| 15m | não | sim | 803 | 35% | -1766 | 0.51 | 1814 | 218 | 33% | -539 | 0.45 | 539 |
| 1h | sim | não | 380 | 37% | -352 | 0.84 | 458 | 88 | 26% | -281 | 0.53 | 281 |
| 1h | sim | sim | 386 | 42% | -370 | 0.79 | 467 | 88 | 38% | -167 | 0.61 | 176 |
| 1h | não | não | 539 | 36% | -701 | 0.78 | 735 | 134 | 33% | -238 | 0.71 | 249 |
| 1h | não | sim | 555 | 39% | -831 | 0.69 | 893 | 134 | 42% | -129 | 0.78 | 166 |

Fator é o total ganho dividido pelo total perdido; abaixo de 1, perde dinheiro. Sem taxas, a versão padrão (1h, alvo na
resistência) teria ganho 391 USDT até 2025, e perdido 157 em 2026. Use a Testnet para validar a execução, não para esperar lucro.

Para refazer: `robo-binance backtest`.

## Deploy no Coolify

1. Crie a chave em [testnet.binance.vision](https://testnet.binance.vision). Ela é só da Testnet; não use a chave da conta real.
2. No projeto do robô: **New Resource > Public Repository**, `https://github.com/marciocava/robo-binance`, branch `main`.
3. **Build strategy: Docker Compose** (não Railpack nem Nixpacks), arquivo `/docker-compose.yml`.
4. Sem domínio e sem porta: o robô não recebe conexões. Se o Coolify gerar um domínio, apague.
5. Em **Environment Variables**: `BINANCE_TESTNET_KEY` e `BINANCE_TESTNET_SECRET`. Deixe `ROBO_AUTO` em `off`.
6. **Deploy**. O log deve mostrar "no ar na Testnet" com o saldo.
7. Em **Terminal**, rode `robo-binance teste`: compra cerca de 20 USDT, põe stop e alvo, cancela e vende.
8. Se terminar com "FUNCIONOU", mude `ROBO_AUTO` para `on` e faça Redeploy.

Com `ROBO_AUTO=off`, o robô registra os sinais no log, mas não compra.
Se a VPS não alcançar `api.binance.com`, use `BINANCE_DADOS_URL=https://data-api.binance.vision`.

## Comandos

```
robo-binance teste              ordem de teste na Testnet
robo-binance status             saldo, operação aberta e placar
robo-binance fechar             vende agora a posição do robô
robo-binance pausar / retomar   para ou libera novas compras
robo-binance backtest           testa as versões no histórico
```

## Desenvolvimento

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check . && pytest
```
