"""
APEX ASSIS v1.2 ported from Pine v6 (with the session-bias and stale-flag fixes).

The whole history is replayed bar by bar on every new closed candle, so the squeeze box,
armed state and cooldown behave like the TradingView script. Bar times must be real UTC
epoch seconds of the bar OPEN; sessions are evaluated in WAT (Africa/Lagos = UTC+1, no DST).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

SUPPORTED_PAIRS = ("USDSEK", "USDNOK", "AUDNZD", "AUDCAD", "NZDCAD", "EURGBP", "GBPAUD", "EURAUD",
                   "USDMXN", "USDZAR", "EURUSD", "XAUUSD")
BOTH = 2


@dataclass
class Params:
    bb_len: int = 20
    bb_mult: float = 2.0
    kc_len: int = 20
    kc_mult: float = 1.5
    use_box_filter: bool = True
    max_box_atr: float = 5.0
    armed_timeout: int = 60
    use_ema: bool = True
    use_rsi: bool = True
    rsi_len: int = 14
    use_vol: bool = False
    vol_len: int = 20
    use_session: bool = True
    allow_counter: bool = False
    trade_unlisted: bool = False
    sl_buf_atr: float = 0.50
    entry_buf_atr: float = 0.10  # only used to show the indicator's "Entry" level


@dataclass
class Result:
    direction: int = 0          # 1 buy, -1 sell, 0 nothing on the LAST bar
    sl: float = 0.0
    level: float = 0.0          # the indicator's "Entry" (box edge +/- buffer)
    box_high: Optional[float] = None
    box_low: Optional[float] = None
    state: str = "IDLE"
    bias: int = 0
    session: str = "OFF SESSION"
    session_active: bool = False


def pair_id(symbol: str) -> str:
    """Broker symbol (with any suffix) -> the pair name the strategy knows."""
    s = symbol.upper()
    if "XAU" in s or "GOLD" in s:
        return "XAUUSD"
    for p in SUPPORTED_PAIRS:
        if s.startswith(p):
            return p
    return s


def session_bias(pair: str, m: int) -> Tuple[int, str, bool]:
    """m = minutes after midnight in WAT."""
    def win(a, b):
        return a <= m < b

    night = m >= 1320 or m < 180
    rules: list = []
    if pair in ("USDSEK", "USDNOK"):
        rules = [(win(540, 720), -1, "SEK/NOK SELL"), (win(720, 1020), 1, "USD Drive BUY")]
    elif pair == "AUDNZD":
        rules = [(win(1320, 1410), -1, "NZD Open SELL"), (m >= 1410 or m < 180, 1, "AUD Open BUY")]
    elif pair in ("AUDCAD", "NZDCAD"):
        rules = [(night, 1, "AUD/NZD Session BUY"), (win(840, 960), -1, "CAD Session SELL")]
    elif pair == "EURGBP":
        rules = [(win(480, 570), -1, "GBP Open SELL"), (win(570, 690), 1, "EUR Flow BUY")]
    elif pair in ("GBPAUD", "EURAUD"):
        rules = [(night, -1, "AUD Session SELL"), (win(480, 690), 1, "GBP/EUR Session BUY")]
    elif pair == "USDMXN":
        rules = [(win(840, 960), -1, "MXN Session SELL"), (win(960, 1200), 1, "USD Session BUY")]
    elif pair == "USDZAR":
        rules = [(win(480, 720), -1, "ZAR AM SELL"), (win(840, 1020), 1, "USD PM BUY")]
    elif pair == "EURUSD":
        rules = [(win(480, 690), BOTH, "London Trend Window"), (win(720, 900), BOTH, "NY Window")]
    elif pair == "XAUUSD":
        rules = [(win(780, 1020), BOTH, "Gold Vol Window")]
    for hit, bias, name in rules:
        if hit:
            return bias, name, True
    return 0, "OFF SESSION", False


# ── Pine-style indicators (None = na) ────────────────────────────────────────────────
def sma(src: Sequence[float], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(src)
    total = 0.0
    for i, v in enumerate(src):
        total += v
        if i >= n:
            total -= src[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def stdev(src: Sequence[float], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(src)
    for i in range(n - 1, len(src)):
        w = src[i - n + 1:i + 1]
        mean = sum(w) / n
        out[i] = math.sqrt(sum((x - mean) ** 2 for x in w) / n)
    return out


def rma(src: Sequence[float], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(src)
    if len(src) < n:
        return out
    v = sum(src[:n]) / n
    out[n - 1] = v
    for i in range(n, len(src)):
        v = (src[i] + (n - 1) * v) / n
        out[i] = v
    return out


def ema(src: Sequence[float], n: int) -> List[float]:
    a = 2.0 / (n + 1)
    out, v = [], src[0]
    for x in src:
        v = a * x + (1 - a) * v
        out.append(v)
    return out


def rsi(closes: Sequence[float], n: int) -> List[Optional[float]]:
    up = [max(b - a, 0.0) for a, b in zip(closes, closes[1:])]
    dn = [max(a - b, 0.0) for a, b in zip(closes, closes[1:])]
    out: List[Optional[float]] = [None]
    for u, d in zip(rma(up, n), rma(dn, n)):
        if u is None:
            out.append(None)
        elif d == 0:
            out.append(100.0)
        else:
            out.append(100.0 - 100.0 / (1.0 + u / d))
    return out


def analyze(times_utc, highs, lows, closes, volumes, pair: str, p: Params) -> Result:
    n = len(closes)
    res = Result()
    if n == 0:
        return res
    is_major = pair in ("EURUSD", "XAUUSD")
    min_sq = 6 if is_major else 3
    min_box = 1.0 if is_major else 0.5
    cooldown = 25 if is_major else 12
    if pair == "XAUUSD":
        sl_mult = 1.2
    elif pair in ("USDSEK", "USDMXN", "USDZAR", "USDNOK"):
        sl_mult = 0.8
    else:
        sl_mult = p.sl_buf_atr
    listed = pair in SUPPORTED_PAIRS

    tr = [highs[0] - lows[0]] + [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
                                 for i in range(1, n)]
    basis, dev = sma(closes, p.bb_len), stdev(closes, p.bb_len)
    range_ma, atr = rma(tr, p.kc_len), rma(tr, 14)
    ema20, ema50 = ema(closes, 20), ema(closes, 50)
    rsi_v, vol_ma = rsi(closes, p.rsi_len), sma(volumes, p.vol_len)

    frozen_high = frozen_low = None
    sq_bars = 0
    state, state_bar, last_trigger = "IDLE", 0, None
    triggered = False
    prev_squeeze = False

    for i in range(n):
        squeeze = False
        if basis[i] is not None and range_ma[i] is not None:
            d = p.bb_mult * dev[i]
            squeeze = (basis[i] + d < basis[i] + range_ma[i] * p.kc_mult) and \
                      (basis[i] - d > basis[i] - range_ma[i] * p.kc_mult)
        started, ended = squeeze and not prev_squeeze, prev_squeeze and not squeeze
        prev_squeeze = squeeze

        if started:
            frozen_high, frozen_low, sq_bars = highs[i], lows[i], 1
        elif squeeze:
            frozen_high, frozen_low = max(frozen_high, highs[i]), min(frozen_low, lows[i])
            sq_bars += 1
        box = (frozen_high or 0.0) - (frozen_low or 0.0)

        cooling = last_trigger is not None and i - last_trigger < cooldown
        if started and not cooling:
            state, state_bar, triggered = "ACTIVE", i, False
        if ended:
            a = atr[i]
            ok = not (p.use_box_filter and a is not None and (box < a * min_box or box > a * p.max_box_atr))
            if min_sq <= sq_bars <= 30 and ok:
                state, state_bar, triggered = "ARMED", i, False
            else:
                state = "IDLE"
        if state == "ARMED" and i - state_bar > p.armed_timeout:
            state = "EXPIRED"

        wat = int((times_utc[i] + 3600) % 86400) // 60
        bias, name, active = session_bias(pair, wat)
        if not listed:
            bias, name, active = (BOTH, "Unlisted pair", True) if p.trade_unlisted else (0, "Unlisted pair", False)
        elif not p.use_session:
            bias, name, active = BOTH, "Session filter OFF", True

        signal = 0
        a = atr[i]
        if state == "ARMED" and active and not triggered and not cooling and a is not None and rsi_v[i] is not None:
            vol_ok = not p.use_vol or (vol_ma[i] is not None and volumes[i] > vol_ma[i] * 1.2)
            for side in (1, -1):
                edge = frozen_high if side == 1 else frozen_low
                if not (closes[i] > edge if side == 1 else closes[i] < edge):
                    continue
                ema_ok = ema20[i] > ema50[i] if side == 1 else ema20[i] < ema50[i]
                rsi_ok = rsi_v[i] > 50 if side == 1 else rsi_v[i] < 50
                strong = ema_ok and rsi_ok
                if (p.use_ema and not ema_ok) or (p.use_rsi and not rsi_ok) or not vol_ok or bias == 0:
                    continue
                if bias == BOTH and is_major and (not strong or box < a):
                    continue
                if bias == -side and (not p.allow_counter or not strong):
                    continue
                signal = side
        if signal:
            triggered, state, last_trigger = True, "TRIGGERED", i

        if i == n - 1:
            res = Result(box_high=frozen_high, box_low=frozen_low, state=state, bias=bias,
                         session=name, session_active=active)
            if signal:
                res.direction = signal
                if signal == 1:
                    res.level = frozen_high + a * p.entry_buf_atr
                    res.sl = frozen_low - a * sl_mult
                else:
                    res.level = frozen_low - a * p.entry_buf_atr
                    res.sl = frozen_high + a * sl_mult
    return res
