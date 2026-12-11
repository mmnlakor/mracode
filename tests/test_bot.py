"""Tests with a fake MetaTrader5 module (no Wine / MT5 needed).  Run: python tests/test_bot.py"""

import os
import queue
import sys
import time
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bot import strategy as st  # noqa: E402
from bot.broker import MT5Broker  # noqa: E402
from bot.config import Config, PairSpec, load_config, parse_pairs  # noqa: E402
from bot.trader import Trader  # noqa: E402


class FakeNotifier:
    def __init__(self):
        self.msgs = []
        self.commands = queue.Queue()

    def send(self, text, group=False):
        self.msgs.append((text, group))

    def error(self, key, text, cooldown=600.0):
        self.msgs.append(("ERR " + text, False))

    def flush(self, timeout=0):
        pass


class FakeMT5:
    TIMEFRAME_M5 = 5
    TIMEFRAME_M15 = 15
    TIMEFRAME_H1 = 60
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 6
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    DEAL_ENTRY_IN = 0
    DEAL_ENTRY_OUT = 1
    DEAL_ENTRY_INOUT = 2
    DEAL_ENTRY_OUT_BY = 3
    DEAL_REASON_CLIENT = 0
    DEAL_REASON_EXPERT = 3
    DEAL_REASON_SL = 4
    DEAL_REASON_TP = 5
    SYMBOL_TRADE_MODE_FULL = 4

    def __init__(self, symbols):
        self.series = {}      # symbol -> dict(times, high, low, close) of CLOSED bars
        self.forming = {}     # symbol -> open time of the forming bar
        self.ticks = {}       # symbol -> (bid, ask)
        self._positions = []
        self._deals = {}
        self._ticket = 1000
        self.sent = []
        self.fail_next = []   # retcodes to return before succeeding
        self.symbols = symbols
        self.server_time = 1_700_000_000
        self.history = []

    # bars
    def set_series(self, symbol, times, highs, lows, closes, forming_time):
        self.series[symbol] = dict(time=times, high=highs, low=lows, close=closes)
        self.forming[symbol] = forming_time

    def copy_rates_from_pos(self, symbol, tf, pos, count):
        s = self.series[symbol]
        if pos == 0:
            return {"time": [self.forming[symbol]]}
        n = len(s["time"])
        lo = max(0, n - count)
        out = {k: v[lo:] for k, v in s.items()}
        out["tick_volume"] = [100] * len(out["time"])
        return out

    # symbols
    def symbol_info(self, symbol):
        return NS(name=symbol, visible=True, point=0.00001, digits=5, volume_min=0.01, volume_max=100.0,
                  volume_step=0.01, filling_mode=3, trade_stops_level=10, trade_mode=4)

    def symbol_select(self, symbol, v):
        return True

    def symbol_info_tick(self, symbol):
        bid, ask = self.ticks[symbol]
        return NS(bid=bid, ask=ask, time=self.server_time)

    # account
    def terminal_info(self):
        return NS(connected=True, trade_allowed=True)

    def account_info(self):
        return NS(login=1, server="Headway-Demo", balance=10000.0, equity=10000.0, currency="USD",
                  trade_allowed=True, trade_expert=True)

    def initialize(self, **kw):
        return True

    def shutdown(self):
        pass

    def last_error(self):
        return (0, "ok")

    # trading
    def positions_get(self, symbol=None):
        res = [p for p in self._positions if symbol is None or p.symbol == symbol]
        return tuple(res)

    def history_deals_get(self, date_from=None, date_to=None, position=None):
        if position is not None:
            return self._deals.get(position, ())
        return tuple(self.history)

    def order_send(self, req):
        self.sent.append(dict(req))
        if self.fail_next:
            rc = self.fail_next.pop(0)
            return NS(retcode=rc, comment="forced failure")
        if req["action"] == self.TRADE_ACTION_DEAL and "position" not in req:
            self._ticket += 1
            bid, ask = self.ticks[req["symbol"]]
            price = round(ask if req["type"] == self.ORDER_TYPE_BUY else bid, 5)
            pos = NS(ticket=self._ticket, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                     price_open=price, sl=req.get("sl", 0.0), tp=req.get("tp", 0.0), magic=req["magic"],
                     comment=req["comment"], time=self.server_time)
            self._positions.append(pos)
            return NS(retcode=10009, comment="done", order=self._ticket, price=price)
        if req["action"] == self.TRADE_ACTION_DEAL:
            pos = [p for p in self._positions if p.ticket == req["position"]][0]
            self._positions.remove(pos)
            self._deals[pos.ticket] = (
                NS(ticket=1, entry=0, time=1, profit=0, commission=0, swap=0, price=pos.price_open, reason=3),
                NS(ticket=2, entry=1, time=2, profit=-1.5, commission=-0.1, swap=0, price=req["price"], reason=3))
            return NS(retcode=10009, comment="done", order=self._ticket + 50, price=req["price"])
        if req["action"] == self.TRADE_ACTION_SLTP:
            pos = [p for p in self._positions if p.ticket == req["position"]][0]
            new = NS(**{**pos.__dict__, "sl": req["sl"], "tp": req["tp"]})
            self._positions[self._positions.index(pos)] = new
            return NS(retcode=10009, comment="done")
        raise AssertionError(req)

    def server_closes(self, ticket, price, reason, profit):
        pos = [p for p in self._positions if p.ticket == ticket][0]
        self._positions.remove(pos)
        self._deals[ticket] = (
            NS(ticket=1, entry=0, time=1, profit=0, commission=0, swap=0, price=pos.price_open, reason=0),
            NS(ticket=2, entry=1, time=2, profit=profit, commission=0, swap=0, price=price, reason=reason))


def make_cfg(**over):
    base = dict(
        mt5_login=1, mt5_password="x", mt5_server="Headway-Demo", mt5_server_address="", mt5_server_port=443,
        mt5_path=__file__, terminal_start_wait=0, init_timeout_ms=1000, tg_token="t", tg_chat_id="1",
        tg_group_id="-100", pairs=[PairSpec("EURUSD", "M5", 0.02)], max_open_trades=3, max_trades_per_pair=1,
        max_trades_per_day=10, daily_loss_limit_pct=3.0, magic=750012, deviation=30, history_bars=3000,
        poll_seconds=5, heartbeat_hours=0, log_level="INFO", rr=3.0, params=st.Params(), server_utc_offset_hours=0.0)
    base.update(over)
    return Config(**base)


def breakout(direction, start_wat_minute=480, last=None):
    """40 wide bars, 20 tight bars (squeeze), then bars until the squeeze is released upwards/downwards."""
    highs, lows, closes = [], [], []
    price = 1.1000
    for i in range(100):                      # steady trend in the breakout direction (no squeeze)
        price += direction * 0.0004
        closes.append(price), highs.append(price + 0.0002), lows.append(price - 0.0002)
    for i in range(30):                       # tight range with wicks: the squeeze
        c = price + (0.00005 if i % 2 else -0.00005)
        closes.append(c), highs.append(c + 0.0006), lows.append(c - 0.0006)
    c = closes[-1]
    for _ in range(12):                       # strong move out of the box
        c += direction * 0.0009
        closes.append(c), highs.append(c + 0.0002), lows.append(c - 0.0002)
    return highs, lows, closes


def times_ending_at(n, wat_minute):
    end = 1_800_000_000 - 1_800_000_000 % 86400 + (wat_minute - 60) * 60
    return [end - 300 * (n - 1 - i) for i in range(n)]


def find_signal(direction, pair="EURUSD", wat=600, params=None):
    h, l, c = breakout(direction)
    for n in range(110, len(c) + 1):
        t = times_ending_at(n, wat)
        r = st.analyze(t, h[:n], l[:n], c[:n], [100] * n, pair, params or st.Params())
        if r.direction:
            return n, t, h[:n], l[:n], c[:n], r
    return None


def run_trade(direction, cfg=None, symbol="EURUSD"):
    cfg = cfg or make_cfg()
    n, t, h, l, c, res = find_signal(direction)
    mt5, tg = FakeMT5((symbol,)), FakeNotifier()
    trader = Trader(cfg, MT5Broker(cfg, mt5), tg, sleep=lambda s: None)
    mt5.set_series(symbol, t[:-1], h[:-1], l[:-1], c[:-1], t[-1])
    mt5.ticks[symbol] = (c[-1], c[-1] + 0.0001)
    mt5.server_time = t[-1] + 300
    trader.startup()
    trader.step()                             # first bar seen: never traded
    assert not mt5.sent
    mt5.set_series(symbol, t, h, l, c, t[-1] + 300)
    return mt5, tg, trader, res


def test_both_directions_open_with_3r():
    for d in (1, -1):
        mt5, tg, trader, res = run_trade(d)
        trader.step()
        pos = mt5._positions[0]
        assert pos.volume == 0.02 and pos.type == (0 if d == 1 else 1)
        assert (pos.price_open - pos.sl) * d > 0
        assert abs(abs(pos.tp - pos.price_open) - 3 * abs(pos.price_open - pos.sl)) < 3e-5
        assert any("OPENED" in m and g for m, g in tg.msgs)
        trader.step()
        assert len(mt5._positions) == 1       # same bar is never traded twice


def test_pause_and_limits():
    mt5, tg, trader, _ = run_trade(1)
    trader.paused = True
    trader.step()
    assert not mt5._positions

    mt5, tg, trader, _ = run_trade(1)
    now = mt5.server_time
    mt5.history = [NS(position_id=5, magic=750012, entry=0, time=now, profit=0, commission=0, swap=0),
                   NS(position_id=5, magic=0, entry=1, time=now, profit=-400.0, commission=0, swap=0)]
    trader.step()
    assert not mt5._positions and any("daily loss" in m for m, _ in tg.msgs)

    mt5, tg, trader, _ = run_trade(1, make_cfg(max_trades_per_day=1))
    mt5.history = [NS(position_id=6, magic=750012, entry=0, time=mt5.server_time, profit=0, commission=0, swap=0)]
    trader.step()
    assert not mt5._positions and any("per day" in m for m, _ in tg.msgs)


def test_session_bias_is_enforced():
    # EURGBP 08:00-09:30 WAT is SELL only: an upward breakout must not trade (the old script bug).
    assert find_signal(1, "EURGBP", wat=500) is None
    assert find_signal(1, "EURGBP", wat=600) is not None      # BUY window
    assert find_signal(1, "EURGBP", wat=200) is None          # off session
    assert find_signal(1, "BTCUSD") is None
    assert find_signal(1, "BTCUSD", params=st.Params(trade_unlisted=True)) is not None


def test_names_and_config():
    assert st.pair_id("EURUSDm") == "EURUSD" and st.pair_id("GOLD.pro") == "XAUUSD"
    assert st.session_bias("XAUUSD", 800)[0] == st.BOTH
    many = ",".join(f"SYM{i}" for i in range(60))
    assert len(parse_pairs(many, "M5", 0.01)) == 60
    os.environ.update(MT5_LOGIN="1", MT5_PASSWORD="p", TELEGRAM_BOT_TOKEN="t", TELEGRAM_CHAT_ID="1",
                      PAIRS="EURUSD,XAUUSD::0.05", LOT_SIZE="0.03")
    cfg = load_config()
    assert [(p.timeframe, p.lot) for p in cfg.pairs] == [("M5", 0.03), ("M5", 0.05)]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("OK", name)
