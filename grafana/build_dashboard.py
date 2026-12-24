"""Gera grafana/dashboards/robo-binance.json.

Edite aqui e rode:  python grafana/build_dashboard.py
"""

import json
from itertools import count
from pathlib import Path

OUT = Path(__file__).parent / "dashboards" / "robo-binance.json"
DS = {"type": "grafana-postgresql-datasource", "uid": "painel-db"}

BLUE, ORANGE, GREEN, RED, GRAY = "#3987e5", "#d95926", "#0ca30c", "#e66767", "#9a9992"
USDT = {"unit": "suffix: USDT", "decimals": 2}
PRICE = {"unit": "none", "decimals": 2}
SIGNED = {
    "color": {"mode": "thresholds"},
    "thresholds": {"mode": "absolute", "steps": [{"color": RED, "value": None}, {"color": GREEN, "value": 0}]},
}
PLAIN = {"color": {"mode": "fixed", "fixedColor": "text"}}

MARKET = "market = (SELECT market FROM status)"
# Igual ao placar do comando `robo-binance status`: sem os testes manuais.
CLOSED = f"FROM trades WHERE state = 'fechada' AND strategy <> 'teste' AND {MARKET}"
TODAY = "(date_trunc('day', now() AT TIME ZONE 'America/Sao_Paulo') AT TIME ZONE 'America/Sao_Paulo')"
OPEN = f"FROM trades WHERE state IN ('enviando', 'aberta', 'protegida', 'saindo') AND {MARKET}"


def latest(column: str) -> str:
    """Última leitura. Fica vazia se tiver mais de 10 minutos, para não passar por valor atual."""
    return (
        f"(SELECT {column} FROM readings WHERE {column} IS NOT NULL AND ts > now() - INTERVAL '10 minutes'"
        " ORDER BY ts DESC LIMIT 1)"
    )


def by_name(name: str, **props) -> dict:
    return {
        "matcher": {"id": "byName", "options": name},
        "properties": [{"id": k.replace("__", "."), "value": v} for k, v in props.items()],
    }


def widths(**columns: int) -> list[dict]:
    return [by_name(name, custom__width=w) for name, w in columns.items()]


def color(value: str) -> dict:
    return {"mode": "fixed", "fixedColor": value}


def build() -> dict:
    ids = count(1)

    def panel(kind, title, x, y, w, h, sql, description="", fmt="table", defaults=None, overrides=None, **options):
        queries = [sql] if isinstance(sql, str) else sql
        return {
            "id": next(ids),
            "type": kind,
            "title": title,
            "description": description,
            "datasource": DS,
            "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "targets": [
                {
                    "refId": chr(65 + i),
                    "datasource": DS,
                    "rawQuery": True,
                    "editorMode": "code",
                    "format": fmt,
                    "rawSql": q,
                }
                for i, q in enumerate(queries)
            ],
            "fieldConfig": {"defaults": defaults or {}, "overrides": overrides or []},
            "options": options,
        }

    def stat(title, x, y, w, sql, description="", defaults=None, overrides=None, **options):
        return panel(
            "stat",
            title,
            x,
            y,
            w,
            4,
            sql,
            description,
            defaults={**PLAIN, "noValue": "sem dados", **(defaults or {})},
            overrides=overrides,
            reduceOptions={"calcs": ["lastNotNull"], "fields": "/.*/", "values": False},
            colorMode="value",
            graphMode="none",
            **options,
        )

    line = {"drawStyle": "line", "lineWidth": 2, "showPoints": "never", "spanNulls": 1800000}
    dots = {"custom__drawStyle": "points", "custom__pointSize": 11, "custom__showPoints": "always"}
    dashed = {"custom__lineStyle": {"fill": "dash", "dash": [8, 6]}, "custom__lineWidth": 1}
    chart = {
        "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
        "tooltip": {"mode": "multi", "sort": "none"},
    }
    prices = "FROM prices WHERE source = '{}' AND $__timeFilter(ts) ORDER BY ts"
    marks = f"FROM trades WHERE strategy <> 'teste' AND {MARKET}"
    # Fim da linha de stop e alvo: agora. Só a operação aberta é desenhada.
    span = "CROSS JOIN LATERAL (VALUES (created), (now())) AS s(ts)"

    panels = [
        stat(
            "Robô",
            0,
            0,
            4,
            "SELECT CASE\n"
            "  WHEN updated < now() - INTERVAL '5 minutes' THEN 'Painel sem dados'\n"
            "  WHEN robot_seen IS NULL OR robot_seen < updated - INTERVAL '3 minutes' THEN 'Sem sinal'\n"
            "  WHEN paused THEN 'Pausado'\n"
            "  WHEN NOT auto THEN 'Só observando'\n"
            "  ELSE 'Operando' END AS s\nFROM status",
            "Operando: pode abrir operações. Só observando: ROBO_AUTO=off. Pausado: comando robo-binance pausar. "
            "Sem sinal: o robô não dá uma volta há mais de 3 minutos; veja o log no Coolify. "
            "Painel sem dados: quem parou foi o coletor do painel, não necessariamente o robô.",
            {
                "mappings": [
                    {
                        "type": "value",
                        "options": {
                            "Operando": {"color": GREEN, "index": 0},
                            "Só observando": {"color": GRAY, "index": 1},
                            "Pausado": {"color": "#fab219", "index": 2},
                            "Sem sinal": {"color": RED, "index": 3},
                            "Painel sem dados": {"color": RED, "index": 4},
                        },
                    }
                ]
            },
        ),
        stat(
            "Resultado total",
            4,
            0,
            4,
            f"SELECT coalesce(sum(result), 0) AS r {CLOSED}",
            "Operações fechadas, já com as taxas da conta real. Sem os testes manuais.",
            {**USDT, **SIGNED},
        ),
        stat(
            "Resultado hoje",
            8,
            0,
            4,
            f"SELECT coalesce(sum(result), 0) AS r {CLOSED} AND closed >= {TODAY}",
            "Operações fechadas desde a meia-noite, horário de Brasília.",
            {**USDT, **SIGNED},
        ),
        stat("Operações fechadas", 12, 0, 4, f"SELECT count(*) AS n {CLOSED}", "Sem os testes manuais."),
        stat(
            "Acerto",
            16,
            0,
            3,
            f"SELECT 100.0 * count(*) FILTER (WHERE result > 0) / nullif(count(*), 0) AS p {CLOSED}",
            "Parte das operações que fechou com lucro. Com poucas operações, diz muito pouco.",
            {"unit": "percent", "decimals": 0, "noValue": "-"},
        ),
        stat(
            "Saldo",
            19,
            0,
            5,
            f'SELECT {latest("usdt")} AS "USDT", {latest("btc")} AS "BTC"',
            "Saldo fictício, contando o que está preso no stop e no alvo. A Testnet já dá BTC de presente na conta: "
            "ele não veio do robô.",
            overrides=[by_name("USDT", decimals=2), by_name("BTC", decimals=5)],
            textMode="value_and_name",
        ),
        stat(
            "Operação aberta",
            0,
            4,
            16,
            f"WITH t AS (SELECT *, {latest('robot_price')} AS price, CASE side WHEN 'buy' THEN 1 ELSE -1 END AS s,\n"
            f"  (SELECT fee FROM status) AS fee {OPEN} ORDER BY created LIMIT 1)\n"
            "SELECT CASE side WHEN 'buy' THEN 'Compra' ELSE 'Venda' END AS \"Lado\",\n"
            '  entry_price AS "Entrada", price AS "Agora", stop AS "Stop", target AS "Alvo",\n'
            '  s * (price - entry_price) * qty - fee * (cost + price * qty) AS "Ganho ou perda"\nFROM t',
            "Ganho ou perda se fechasse agora, já com as taxas da conta real. Preços do ambiente de teste, "
            "lidos a cada minuto.",
            {**PRICE, "noValue": "Nenhuma operação aberta"},
            overrides=[by_name("Ganho ou perda", **USDT, **SIGNED)],
            textMode="value_and_name",
        ),
        stat(
            "Preço do BTC agora",
            16,
            4,
            8,
            f"WITH p AS (SELECT {latest('robot_price')} AS robot, {latest('real_price')} AS market)\n"
            'SELECT robot AS "Teste", market AS "Mercado real", 100 * (robot / market - 1) AS "Diferença" FROM p',
            "O robô opera no preço do ambiente de teste, que tem poucas ordens e se descola do mercado. "
            "Quanto maior a diferença, menos o placar diz sobre a estratégia.",
            PRICE,
            overrides=[by_name("Diferença", unit="percent", decimals=2)],
            textMode="value_and_name",
        ),
        panel(
            "timeseries",
            "BTC no ambiente de teste, com as compras e vendas do robô",
            0,
            8,
            24,
            11,
            [
                'SELECT ts AS time, price AS "Preço" ' + prices.format("robo"),
                "SELECT time, price AS \"Compra\" FROM (\n  SELECT CASE side WHEN 'buy' THEN created ELSE closed END"
                " AS time,\n    CASE side WHEN 'buy' THEN entry_price ELSE exit_price END AS price\n"
                f"  {marks}) m\nWHERE price IS NOT NULL AND $__timeFilter(time) ORDER BY time",
                "SELECT time, price AS \"Venda\" FROM (\n  SELECT CASE side WHEN 'buy' THEN closed ELSE created END"
                " AS time,\n    CASE side WHEN 'buy' THEN exit_price ELSE entry_price END AS price\n"
                f"  {marks}) m\nWHERE price IS NOT NULL AND $__timeFilter(time) ORDER BY time",
                f'SELECT s.ts AS time, o.stop AS "Stop" FROM (SELECT * {OPEN}) o {span}'
                " WHERE stop IS NOT NULL ORDER BY 1",
                f'SELECT s.ts AS time, o.target AS "Alvo" FROM (SELECT * {OPEN}) o {span}'
                " WHERE target IS NOT NULL ORDER BY 1",
            ],
            "Fechamento de cada 5 minutos. As linhas tracejadas são o stop e o alvo da operação aberta. "
            "Os testes manuais não aparecem.",
            defaults={**PRICE, "custom": line},
            overrides=[
                by_name("Preço", color=color(GRAY)),
                by_name("Compra", color=color(BLUE), **dots),
                by_name("Venda", color=color(ORANGE), **dots),
                by_name("Stop", color=color(RED), custom__spanNulls=True, **dashed),
                by_name("Alvo", color=color(GREEN), custom__spanNulls=True, **dashed),
            ],
            **chart,
        ),
        panel(
            "timeseries",
            "Preço de teste e preço real",
            0,
            19,
            12,
            9,
            [
                'SELECT ts AS time, price AS "Teste" ' + prices.format("robo"),
                'SELECT ts AS time, price AS "Mercado real" ' + prices.format("real"),
            ],
            "O sinal vem do mercado real, mas a ordem executa no preço de teste.",
            defaults={**PRICE, "custom": line},
            overrides=[by_name("Teste", color=color(BLUE)), by_name("Mercado real", color=color(ORANGE))],
            **chart,
        ),
        panel(
            "timeseries",
            "Resultado acumulado",
            12,
            19,
            12,
            9,
            'SELECT time, r AS "Resultado" FROM (\n  SELECT closed AS time, sum(result) OVER (ORDER BY closed) AS r'
            f" {CLOSED}) a\nWHERE $__timeFilter(time) ORDER BY time",
            "Um ponto por operação fechada, já com taxas. Sem os testes manuais.",
            defaults={**USDT, "color": color(BLUE), "custom": {**line, "showPoints": "always", "spanNulls": True}},
            **{**chart, "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"}},
        ),
        panel(
            "table",
            "Operações",
            0,
            28,
            24,
            9,
            "SELECT created AS \"Quando\", CASE side WHEN 'buy' THEN 'compra' ELSE 'venda' END AS \"Lado\",\n"
            '  strategy AS "Origem", state AS "Situação", qty AS "BTC", entry_price AS "Entrada",\n'
            '  stop AS "Stop", target AS "Alvo", exit_price AS "Saída", result AS "Resultado",\n'
            '  closed AS "Fechada em", reason AS "Motivo"\n'
            f"FROM trades WHERE {MARKET} ORDER BY created DESC LIMIT 100",
            'Inclui os testes manuais (origem "teste"), que não entram no placar.',
            defaults=PRICE,
            overrides=[
                *widths(Quando=160, Lado=75, Origem=105, Situação=95, Entrada=95, Stop=95, Alvo=95, Saída=95),
                by_name("Fechada em", custom__width=160),
                by_name("BTC", decimals=5, custom__width=80),
                by_name("Resultado", **USDT, **SIGNED, custom__width=115, custom__cellOptions={"type": "color-text"}),
            ],
        ),
        panel(
            "table",
            "Sinais do robô",
            0,
            37,
            24,
            9,
            "SELECT ts AS \"Quando\", CASE side WHEN 'buy' THEN 'compra' ELSE 'venda' END AS \"Lado\",\n"
            '  price AS "Preço real", volume_ratio AS "Volume (x a média)",\n'
            "  CASE WHEN accepted THEN 'sim' ELSE 'não' END AS \"Entrou\", reason AS \"Motivo\"\n"
            "FROM decisions ORDER BY ts DESC LIMIT 100",
            "Cada rompimento que o robô viu, e por que entrou ou não.",
            defaults=PRICE,
            overrides=[
                *widths(Quando=160, Lado=75, Entrou=75),
                by_name("Preço real", custom__width=110),
                by_name("Volume (x a média)", decimals=1, custom__width=160),
            ],
        ),
    ]
    return {
        "uid": "robo-binance",
        "title": "Robô de BTC na Binance",
        "tags": ["robo-binance"],
        "timezone": "America/Sao_Paulo",
        "schemaVersion": 41,
        "refresh": "1m",
        "time": {"from": "now-7d", "to": "now"},
        "panels": panels,
    }


def render() -> str:
    return json.dumps(build(), ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    OUT.write_text(render(), encoding="utf-8")
