# robo-binance

Robô de BTC/USDT na Binance com **saldo fictício**. Segue rompimentos com volume e deixa stop e alvo
guardados na Binance. É independente do robô de WIN/WDO.

| `ROBO_MERCADO` | Ambiente | O que faz |
|---|---|---|
| `spot` (padrão) | Spot Testnet | só compra |
| `futuros` | Futuros USDT-M do Binance Demo Trading | compra e vende a descoberto, em 1x |

**Não opera dinheiro real.** O endereço de ordens é travado no código e não há opção para a conta real.
Na conta real, a Binance não oferece futuros a residentes no Brasil, e a margem foi restringida em 27/10/2026
([BitNotícias](https://bitnoticias.com.br/regulacao/binance-brasil-migracao-contas-deslistagem-tokens-margem/)).
Ou seja, a venda a descoberto daqui serve para estudo; só a parte do Spot existiria na conta real.

## Regras

| Regra | Compra | Venda (só em Futuros) |
|---|---|---|
| Gatilho | fecha acima da máxima dos 20 candles anteriores | fecha abaixo da mínima dos 20 anteriores |
| Volume | pelo menos 1,5x a média dos 20 anteriores | igual |
| Stop | 1,5x o ATR de 14 candles, abaixo da entrada | igual, acima da entrada |
| Alvo | 2x o stop, puxado para 0,05% antes da resistência mais próxima do H1 | 2x o stop, puxado para antes do suporte mais próximo |

- **Candle:** 1 hora (`ROBO_TIMEFRAME`: 5m, 15m ou 1h), do mercado real à vista. Decide só com o candle fechado.
- **Níveis do H1:** topos e fundos das últimas 60 horas.
- **Taxas:** não entra se o ganho líquido no alvo for menor que a perda líquida no stop (0,1% por ordem no Spot, 0,05% em Futuros, mais deslize).
- **Stop móvel:** desligado. Com `ROBO_STOP_MOVEL=on`, ao ganhar o tamanho do risco o stop vai para a entrada e segue o preço.
- **Tamanho:** perde cerca de 10 USDT no stop (`ROBO_RISCO_USDT`), com posição de até 1.000 USDT.
- **Limites:** uma posição por vez; para de entrar no dia ao perder 30 USDT (`ROBO_PERDA_DIA_USDT`).

O ambiente de teste tem preço próprio, diferente do mercado. Por isso o sinal vem do mercado real, e o stop e o alvo
são aplicados na mesma distância percentual sobre o preço da entrada. O resultado desconta sempre pelo menos a taxa da
conta real e, em Futuros, inclui o funding. A Spot Testnet é zerada cerca de uma vez por mês; uma operação aberta
nessa hora é encerrada como "perdida", sem resultado.

## Backtest: nenhuma versão deu lucro

Preços reais de 01/01/2023 a 21/12/2026. Resultado em USDT, com taxas, arriscando 10 USDT por operação.
"Na prova" é 2026, separado da comparação. Fator é o total ganho dividido pelo total perdido; abaixo de 1, perde dinheiro.

**Futuros, compra e venda** (0,05% por ordem, com o funding real até novembro de 2026 e 0,01% a cada 8 horas em dezembro):

| Candle | Alvo no nível | Stop móvel | Compras antes | Compras na prova | Vendas antes | Vendas na prova | Tudo antes | Tudo na prova |
|---|---|---|---|---|---|---|---|---|
| 5m | sim | não | -1396 em 934 (fator 0.61) | -374 em 252 (fator 0.61) | -1765 em 944 (fator 0.55) | -688 em 355 (fator 0.55) | -3161 em 1878 (fator 0.57) | -1062 em 607 (fator 0.57) |
| 5m | sim | sim | -1599 em 955 (fator 0.46) | -447 em 260 (fator 0.46) | -1714 em 961 (fator 0.46) | -702 em 360 (fator 0.45) | -3313 em 1916 (fator 0.46) | -1149 em 620 (fator 0.45) |
| 5m | não | não | -2387 em 1776 (fator 0.63) | -795 em 553 (fator 0.61) | -2976 em 1982 (fator 0.61) | -1061 em 669 (fator 0.59) | -5363 em 3758 (fator 0.62) | -1856 em 1222 (fator 0.60) |
| 5m | não | sim | -2631 em 1820 (fator 0.50) | -794 em 574 (fator 0.51) | -3280 em 2036 (fator 0.48) | -1081 em 688 (fator 0.49) | -5911 em 3856 (fator 0.49) | -1876 em 1262 (fator 0.50) |
| 15m | sim | não | -1031 em 784 (fator 0.70) | -248 em 215 (fator 0.72) | -826 em 668 (fator 0.73) | -461 em 266 (fator 0.63) | -1856 em 1452 (fator 0.71) | -709 em 481 (fator 0.67) |
| 15m | sim | sim | -943 em 801 (fator 0.65) | -353 em 220 (fator 0.53) | -1092 em 681 (fator 0.58) | -512 em 269 (fator 0.51) | -2036 em 1482 (fator 0.62) | -865 em 489 (fator 0.52) |
| 15m | não | não | -2237 em 1578 (fator 0.66) | -661 em 444 (fator 0.65) | -2048 em 1554 (fator 0.69) | -923 em 555 (fator 0.62) | -4285 em 3132 (fator 0.68) | -1584 em 999 (fator 0.63) |
| 15m | não | sim | -2126 em 1629 (fator 0.60) | -713 em 456 (fator 0.53) | -2244 em 1608 (fator 0.60) | -1036 em 574 (fator 0.49) | -4370 em 3237 (fator 0.60) | -1749 em 1030 (fator 0.51) |
| 1h | sim | não | -143 em 419 (fator 0.94) | -244 em 100 (fator 0.60) | -264 em 318 (fator 0.86) | -131 em 138 (fator 0.84) | -407 em 737 (fator 0.90) | -375 em 238 (fator 0.74) |
| 1h | sim | sim | -145 em 427 (fator 0.92) | -142 em 103 (fator 0.70) | -468 em 323 (fator 0.68) | -62 em 142 (fator 0.90) | -613 em 750 (fator 0.81) | -204 em 245 (fator 0.82) |
| 1h | não | não | -382 em 595 (fator 0.88) | -147 em 152 (fator 0.82) | -689 em 530 (fator 0.78) | -145 em 192 (fator 0.87) | -1071 em 1125 (fator 0.83) | -292 em 344 (fator 0.85) |
| 1h | não | sim | -496 em 618 (fator 0.82) | -50 em 157 (fator 0.92) | -989 em 552 (fator 0.61) | -123 em 202 (fator 0.86) | -1485 em 1170 (fator 0.72) | -173 em 359 (fator 0.88) |

**Spot, só compra** (0,1% por ordem):

| Candle | Alvo no nível | Stop móvel | Compras antes | Compras na prova |
|---|---|---|---|---|
| 5m | sim | não | -758 em 298 (fator 0.55) | -238 em 87 (fator 0.52) |
| 5m | sim | sim | -856 em 302 (fator 0.40) | -300 em 88 (fator 0.30) |
| 5m | não | não | -1234 em 498 (fator 0.55) | -562 em 175 (fator 0.45) |
| 5m | não | sim | -1334 em 505 (fator 0.42) | -568 em 177 (fator 0.31) |
| 15m | sim | não | -856 em 430 (fator 0.65) | -210 em 105 (fator 0.64) |
| 15m | sim | sim | -836 em 435 (fator 0.56) | -275 em 107 (fator 0.43) |
| 15m | não | não | -1679 em 790 (fator 0.62) | -536 em 216 (fator 0.57) |
| 15m | não | sim | -1766 em 803 (fator 0.51) | -539 em 218 (fator 0.45) |
| 1h | sim | não | -352 em 380 (fator 0.84) | -281 em 88 (fator 0.53) |
| 1h | sim | sim | -370 em 386 (fator 0.79) | -167 em 88 (fator 0.61) |
| 1h | não | não | -701 em 539 (fator 0.78) | -238 em 134 (fator 0.71) |
| 1h | não | sim | -831 em 555 (fator 0.69) | -129 em 134 (fator 0.78) |

Os candles são do mercado à vista nos dois casos. Para refazer: `robo-binance backtest`, com o `ROBO_MERCADO` desejado.

## Deploy no Coolify

1. Crie a chave em [testnet.binance.vision](https://testnet.binance.vision). Ela é só da Testnet; não use a chave da conta real.
2. No projeto do robô: **New Resource > Public Repository**, `https://github.com/marciocava/robo-binance`, branch `main`.
3. **Build strategy: Docker Compose** (não Railpack nem Nixpacks), arquivo `/docker-compose.yml`.
4. Só o serviço `grafana` tem domínio, gerado pelo Coolify. Os outros não recebem conexões: se aparecer domínio neles, apague.
5. Em **Environment Variables**: `BINANCE_TESTNET_KEY` e `BINANCE_TESTNET_SECRET`. Deixe `ROBO_AUTO` em `off`.
6. **Deploy**. O log deve mostrar "no ar em Spot Testnet" com o saldo.
7. Em **Terminal**, rode `robo-binance teste`: compra cerca de 20 USDT, põe stop e alvo, cancela e vende.
8. Se terminar com "FUNCIONOU", mude `ROBO_AUTO` para `on` e faça Redeploy.

Com `ROBO_AUTO=off`, o robô registra os sinais no log, mas não opera.

### Passar para Futuros (compra e venda a descoberto)

1. Entre em [demo.binance.com](https://demo.binance.com) com a conta da Binance, abra o Demo Trading e crie uma chave em API Management.
   A chave da Spot Testnet não serve. O Demo Trading só existe em alguns países; se ele não abrir, o robô continua no Spot.
2. Se houver operação aberta no Spot, feche antes: `robo-binance fechar`.
3. Preencha `BINANCE_DEMO_KEY` e `BINANCE_DEMO_SECRET`, mude `ROBO_MERCADO` para `futuros` e faça Redeploy.
4. O log deve mostrar "no ar em Futuros do Demo Trading". Rode `robo-binance teste`: agora ele abre e fecha uma **venda**.

Não opere à mão o BTCUSDT nessa conta de demonstração: o contrato tem uma posição só, e a sua se misturaria com a do robô.
Para voltar, `ROBO_MERCADO=spot`.

Se a VPS não alcançar `api.binance.com`, use `BINANCE_DADOS_URL=https://data-api.binance.vision`.

## Painel (Grafana)

Mostra o placar, a operação aberta, o saldo, as compras e vendas no gráfico do BTC, a diferença entre o preço de teste
e o real, e o motivo de cada entrada ou recusa. É independente do Grafana do robô de WIN/WDO.

- **Endereço:** no Coolify, em **Links** do recurso (variável `SERVICE_URL_GRAFANA_3000`).
- **Login:** usuário `admin`; a senha é a variável `SERVICE_PASSWORD_GRAFANA`, em Environment Variables.
- **De onde vêm os dados:** o serviço `painel-coletor` lê a cada minuto o banco do robô (volume montado só para leitura),
  o saldo e os preços, e grava em um Postgres próprio (`painel-db`). Ele não envia nem cancela ordens.
- **Se o painel parar,** o robô continua operando; nenhum serviço do robô depende dele.
- **Histórico:** os preços começam com os últimos 30 dias que a Binance tiver. O saldo só é guardado a partir da instalação.
- **Memória:** até cerca de 900 MB a mais na VPS, somando os limites dos três serviços.

Para mudar o painel, edite `grafana/build_dashboard.py` e rode `python grafana/build_dashboard.py`.
Mudanças feitas na tela do Grafana não vão para o repositório.

## Comandos

```
robo-binance teste              ordem de teste com saldo fictício
robo-binance status             saldo, operação aberta e placar
robo-binance fechar             fecha agora a posição do robô
robo-binance pausar / retomar   para ou libera novas entradas
robo-binance backtest           testa as versões no histórico
robo-binance painel             coletor do painel (o Coolify já executa)
```

## Desenvolvimento

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check . && pytest
# os testes do painel só rodam com um Postgres de teste (as tabelas são apagadas): PGHOST, PGUSER e PGPASSWORD
```
