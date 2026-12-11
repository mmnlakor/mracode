"""
All configuration comes from environment variables (Railway "Variables" tab). See .env.example.
Strategy defaults are the APEX ASSIS v1.2 indicator's own defaults.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import List, Optional

from .strategy import Params


class ConfigError(Exception):
    pass


TIMEFRAMES = ["M1", "M2", "M3", "M4", "M5", "M6", "M10", "M12", "M15", "M20", "M30",
              "H1", "H2", "H3", "H4", "H6", "H8", "H12", "D1", "W1", "MN1"]


@dataclass
class PairSpec:
    symbol: str
    timeframe: str
    lot: float


@dataclass
class Config:
    mt5_login: int
    mt5_password: str
    mt5_server: str
    mt5_server_address: str
    mt5_server_port: int
    mt5_path: Optional[str]
    terminal_start_wait: int
    init_timeout_ms: int
    tg_token: str
    tg_chat_id: str
    tg_group_id: str
    pairs: List[PairSpec]
    max_open_trades: int
    max_trades_per_pair: int
    max_trades_per_day: int
    daily_loss_limit_pct: float
    magic: int
    deviation: int
    history_bars: int
    poll_seconds: float
    heartbeat_hours: float
    log_level: str
    rr: float
    params: Params
    server_utc_offset_hours: Optional[float]


def _raw(name: str) -> Optional[str]:
    v = os.environ.get(name)
    if v is None:
        return None
    v = v.strip()
    return v if v != "" else None


def _str(name: str, default: str) -> str:
    v = _raw(name)
    return default if v is None else v


def _bool(name: str, default: bool) -> bool:
    v = _raw(name)
    if v is None:
        return default
    s = v.lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    raise ConfigError(f"{name} must be true or false (got '{v}')")


def _int(name: str, default: int, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    v = _raw(name)
    if v is None:
        x = default
    else:
        try:
            x = int(float(v))
        except ValueError:
            raise ConfigError(f"{name} must be a whole number (got '{v}')")
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        raise ConfigError(f"{name} must be between {lo} and {hi} (got {x})")
    return x


def _float(name: str, default: float, lo: Optional[float] = None, hi: Optional[float] = None) -> float:
    v = _raw(name)
    if v is None:
        x = default
    else:
        try:
            x = float(v)
        except ValueError:
            raise ConfigError(f"{name} must be a number (got '{v}')")
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        raise ConfigError(f"{name} must be between {lo} and {hi} (got {x})")
    return x


def parse_pairs(text: str, default_tf: str, default_lot: float) -> List[PairSpec]:
    """PAIRS format: SYMBOL[:TIMEFRAME[:LOT]] separated by commas, e.g. EURUSD,GBPUSD:H1,XAUUSD:M30:0.02"""
    pairs: List[PairSpec] = []
    seen = set()
    for item in text.replace(";", ",").replace("\n", ",").split(","):
        item = item.strip()
        if not item:
            continue
        parts = [x.strip() for x in item.split(":")]
        if len(parts) > 3:
            raise ConfigError(f"PAIRS entry '{item}' has too many parts. Use SYMBOL[:TIMEFRAME[:LOT]]")
        symbol = parts[0]
        if not symbol:
            raise ConfigError(f"PAIRS entry '{item}' has no symbol")
        tf = parts[1].upper() if len(parts) > 1 and parts[1] else default_tf
        if tf not in TIMEFRAMES:
            raise ConfigError(f"Unknown timeframe '{tf}' for {symbol}. Use one of: {', '.join(TIMEFRAMES)}")
        lot = default_lot
        if len(parts) > 2 and parts[2]:
            try:
                lot = float(parts[2])
            except ValueError:
                raise ConfigError(f"Lot '{parts[2]}' for {symbol} is not a number")
        if lot <= 0:
            raise ConfigError(f"Lot for {symbol} must be greater than 0")
        if symbol in seen:
            raise ConfigError(f"Symbol {symbol} is listed twice in PAIRS")
        seen.add(symbol)
        pairs.append(PairSpec(symbol, tf, lot))
    if not pairs:
        raise ConfigError("PAIRS is empty. Example: PAIRS=EURUSD,GBPUSD,XAUUSD")
    return pairs


def load_config() -> Config:
    # ── MT5 account ─────────────────────────────────────────────────────────────────────
    login_raw = _raw("MT5_LOGIN")
    if login_raw is None:
        raise ConfigError("MT5_LOGIN is missing")
    try:
        login = int(login_raw)
    except ValueError:
        raise ConfigError("MT5_LOGIN must be the numeric account number")
    password = _raw("MT5_PASSWORD")
    if password is None:
        raise ConfigError("MT5_PASSWORD is missing")
    # (the password is read as typed; only surrounding spaces are removed by _raw)

    # ── Telegram ────────────────────────────────────────────────────────────────────────
    token = _raw("TELEGRAM_BOT_TOKEN")
    if token is None:
        raise ConfigError("TELEGRAM_BOT_TOKEN is missing")
    chat_id = _str("TELEGRAM_CHAT_ID", "")
    group_id = _str("TELEGRAM_GROUP_ID", "")
    if not chat_id and not group_id:
        raise ConfigError("Set TELEGRAM_CHAT_ID (private alerts) and/or TELEGRAM_GROUP_ID (group order alerts)")

    # ── Pairs / timeframes / lots ───────────────────────────────────────────────────────
    default_tf = _str("TIMEFRAME", "M5").upper()
    if default_tf not in TIMEFRAMES:
        raise ConfigError(f"TIMEFRAME '{default_tf}' is not valid. Use one of: {', '.join(TIMEFRAMES)}")
    default_lot = _float("LOT_SIZE", 0.01, lo=0.0001)
    pairs = parse_pairs(_str("PAIRS", ""), default_tf, default_lot)

    d = Params()
    params = Params(
        bb_len=_int("BB_LENGTH", d.bb_len, 5, 500),
        bb_mult=_float("BB_STDDEV", d.bb_mult, 0.1, 10.0),
        kc_len=_int("KC_LENGTH", d.kc_len, 5, 500),
        kc_mult=_float("KC_MULT", d.kc_mult, 0.1, 10.0),
        use_box_filter=_bool("USE_BOX_FILTER", d.use_box_filter),
        max_box_atr=_float("MAX_BOX_ATR", d.max_box_atr, 0.5, 100.0),
        armed_timeout=_int("ARMED_TIMEOUT_BARS", d.armed_timeout, 10, 1000),
        use_ema=_bool("USE_EMA", d.use_ema),
        use_rsi=_bool("USE_RSI", d.use_rsi),
        rsi_len=_int("RSI_LENGTH", d.rsi_len, 2, 200),
        use_vol=_bool("USE_VOLUME", d.use_vol),
        vol_len=_int("VOLUME_LENGTH", d.vol_len, 2, 500),
        use_session=_bool("USE_SESSION", d.use_session),
        allow_counter=_bool("ALLOW_COUNTER_BIAS", d.allow_counter),
        trade_unlisted=_bool("TRADE_UNLISTED_PAIRS", d.trade_unlisted),
        sl_buf_atr=_float("SL_BUFFER_ATR", d.sl_buf_atr, 0.0, 10.0),
        entry_buf_atr=_float("ENTRY_BUFFER_ATR", d.entry_buf_atr, 0.0, 10.0),
    )

    offset_raw = _raw("SERVER_UTC_OFFSET_HOURS")
    offset = None
    if offset_raw is not None:
        offset = _float("SERVER_UTC_OFFSET_HOURS", 0.0, -14.0, 14.0)

    return Config(
        mt5_login=login,
        mt5_password=password,
        mt5_server=_str("MT5_SERVER", "Headway-Demo"),
        mt5_server_address=_str("MT5_SERVER_ADDRESS", ""),
        mt5_server_port=_int("MT5_SERVER_PORT", 443, 1, 65535),
        mt5_path=_raw("MT5_PATH") or _raw("MT5_TERMINAL_PATH"),
        terminal_start_wait=_int("TERMINAL_START_WAIT_SECONDS", 20, 0, 300),
        init_timeout_ms=_int("MT5_INIT_TIMEOUT_SECONDS", 120, 10, 600) * 1000,
        tg_token=token,
        tg_chat_id=chat_id,
        tg_group_id=group_id,
        pairs=pairs,
        max_open_trades=_int("MAX_OPEN_TRADES", 3, 0, 1000),
        max_trades_per_pair=_int("MAX_TRADES_PER_PAIR", 1, 1, 100),
        max_trades_per_day=_int("MAX_TRADES_PER_DAY", 10, 0, 10000),
        daily_loss_limit_pct=_float("DAILY_LOSS_LIMIT_PCT", 3.0, 0.0, 100.0),
        magic=_int("MAGIC_NUMBER", 750012, 1, 2147483647),
        deviation=_int("DEVIATION_POINTS", 30, 0, 10000),
        history_bars=_int("HISTORY_BARS", 3000, 300, 50000),
        poll_seconds=_float("POLL_SECONDS", 5.0, 1.0, 120.0),
        heartbeat_hours=_float("HEARTBEAT_HOURS", 6.0, 0.0, 168.0),
        log_level=_str("LOG_LEVEL", "INFO").upper(),
        rr=_float("RISK_REWARD", 3.0, 1.0, 20.0),
        params=params,
        server_utc_offset_hours=offset,
    )
