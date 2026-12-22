"""Configuração por variáveis de ambiente (no Coolify, em Environment Variables)."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace

from .strategy import FUTURES, SPOT, STEPS, Params

KEYS = {
    "spot": ("BINANCE_TESTNET_KEY", "BINANCE_TESTNET_SECRET"),
    "futuros": ("BINANCE_DEMO_KEY", "BINANCE_DEMO_SECRET"),
}


@dataclass(frozen=True)
class Settings:
    market: str  # spot ou futuros
    key: str
    secret: str
    auto: bool
    timeframe: str
    params: Params
    risk: float
    max_position: float
    daily_loss: float
    db_path: str
    data_url: str

    @property
    def key_names(self) -> str:
        return KEYS[self.market][0] + " e " + KEYS[self.market][1]


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = env.get(name, "").strip().lower()
    if not value:
        return default
    if value in ("on", "sim", "true", "1"):
        return True
    if value in ("off", "nao", "não", "false", "0"):
        return False
    raise ValueError(f"{name} inválido: {value!r}; use on ou off")


def _positive(env: Mapping[str, str], name: str, default: float) -> float:
    value = float(env.get(name) or default)
    if not 0 < value < float("inf"):
        raise ValueError(f"{name} precisa ser maior que zero")
    return value


def load(env: Mapping[str, str] = os.environ) -> Settings:
    timeframe = env.get("ROBO_TIMEFRAME") or "1h"
    if timeframe not in STEPS:
        raise ValueError(f"ROBO_TIMEFRAME inválido: {timeframe!r}; use {', '.join(STEPS)}")
    market = (env.get("ROBO_MERCADO") or "spot").strip().lower()
    if market not in KEYS:
        raise ValueError(f"ROBO_MERCADO inválido: {market!r}; use spot ou futuros")
    key, secret = (env.get(name, "").strip() for name in KEYS[market])
    return Settings(
        market=market,
        key=key,
        secret=secret,
        auto=_flag(env, "ROBO_AUTO", False),
        timeframe=timeframe,
        params=replace(
            FUTURES if market == "futuros" else SPOT,
            use_levels=_flag(env, "ROBO_ALVO_SR", True),
            trail=_flag(env, "ROBO_STOP_MOVEL", False),
        ),
        risk=_positive(env, "ROBO_RISCO_USDT", 10),
        max_position=_positive(env, "ROBO_POSICAO_MAX_USDT", 1000),
        daily_loss=_positive(env, "ROBO_PERDA_DIA_USDT", 30),
        db_path=env.get("ROBO_DB") or "robo.db",
        data_url=(env.get("BINANCE_DADOS_URL") or "https://api.binance.com").rstrip("/"),
    )
