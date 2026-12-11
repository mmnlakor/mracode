"""
Trading engine.

Per pair, on every NEW closed bar the strategy is recomputed; a breakout on that bar is traded at
market with the indicator's stop loss and a take profit of RISK_REWARD x the real risk.
Positions are always read from MT5 (this bot's magic number), so a restart cannot duplicate trades.
"""

from __future__ import annotations

import logging
import queue
import sys
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .broker import BrokerError, MT5Broker, RETCODE_AUTOTRADING_DISABLED
from .config import Config, PairSpec
from .notifier import Notifier
from .strategy import SUPPORTED_PAIRS, Result, analyze, pair_id

log = logging.getLogger("trader")


@dataclass
class PairState:
    spec: PairSpec
    enabled: bool = True
    last_bar_time: Optional[int] = None
    point: float = 0.00001
    digits: int = 5


def side_name(direction: int) -> str:
    return "LONG" if direction == 1 else "SHORT"


HELP_TEXT = (
    "🤖 Commands (only you can use them)\n"
    "/status - connection, account, pairs, pause state\n"
    "/positions - open trades of this bot\n"
    "/pause - stop opening trades (open trades keep their SL/TP)\n"
    "/resume - allow new trades again\n"
    "/close SYMBOL - close this bot's trades on one symbol, e.g. /close XAUUSD\n"
    "/close all - close every trade of this bot (asks you to confirm)\n"
    "/help - this list\n"
    "Pause is forgotten when the bot restarts."
)


class Trader:
    def __init__(self, cfg: Config, broker: MT5Broker, notifier: Notifier,
                 sleep=time.sleep, clock=time.time):
        self.cfg = cfg
        self.broker = broker
        self.tg = notifier
        self.sleep = sleep
        self.clock = clock
        self.pairs: Dict[str, PairState] = {p.symbol: PairState(p) for p in cfg.pairs}
        self.positions: Dict[int, Any] = {}
        self.tracked: Dict[int, Dict[str, Any]] = {}
        self.closing_reason: Dict[int, str] = {}
        self.last_heartbeat = clock()
        self.connection_failures = 0
        self.was_disconnected = False
        self.paused = False

    # ── start-up ────────────────────────────────────────────────────────────────────────
    def startup(self) -> None:
        attempts = 0
        while True:
            try:
                self.broker.connect()
                break
            except BrokerError as e:
                attempts += 1
                log.error("MT5 connection failed (%d): %s", attempts, e)
                self.tg.error("connect", f"MT5 connection failed (attempt {attempts}): {e}", cooldown=300)
                self.broker.shutdown()
                if attempts >= 6:
                    self.tg.flush()
                    raise
                self.sleep(min(30 * attempts, 120))

        acc = self.broker.account_info()
        ti = self.broker.terminal_info()
        warnings: List[str] = []
        if ti is not None and not ti.trade_allowed:
            warnings.append("Algo trading is DISABLED in the terminal, orders will be rejected (retcode 10027).")
        if acc is not None and not acc.trade_allowed:
            warnings.append("Trading is not allowed on this account.")
        if acc is not None and not acc.trade_expert:
            warnings.append("Automated trading is not allowed for this account.")

        for sym, ps in self.pairs.items():
            try:
                info = self.broker.ensure_symbol(sym)
                ps.point = info.point
                ps.digits = info.digits
                if info.trade_mode != getattr(self.broker.mt5, "SYMBOL_TRADE_MODE_FULL", 4):
                    warnings.append(f"{sym}: trading is not fully enabled for this symbol (trade_mode={info.trade_mode}).")
            except BrokerError as e:
                ps.enabled = False
                warnings.append(f"{sym}: DISABLED. {e}")

        self.sync_positions(initial=True)
        self.tg.send(self._startup_text(acc, warnings))
        for w in warnings:
            log.warning(w)

    def _startup_text(self, acc, warnings: List[str]) -> str:
        c, p = self.cfg, self.cfg.params
        lines = ["🤖 APEX ASSIS bot started"]
        if acc is not None:
            lines.append(f"Account {acc.login} @ {acc.server} | Balance {acc.balance:.2f} {acc.currency}")
        lines.append("Pairs: " + ", ".join(
            f"{s.symbol} {s.timeframe} {s.lot:g}lot" + ("" if self.pairs[s.symbol].enabled else " (DISABLED)")
            for s in c.pairs))
        lines.append(f"R:R 1:{c.rr:g} | session windows {'on' if p.use_session else 'off'} | "
                     f"counter-bias {'on' if p.allow_counter else 'off'}")
        lines.append(f"Limits: {c.max_open_trades or 'unlimited'} open, {c.max_trades_per_pair} per pair, "
                     f"{c.max_trades_per_day or 'unlimited'} per day, daily loss "
                     f"{f'{c.daily_loss_limit_pct:g}%' if c.daily_loss_limit_pct else 'off'}")
        if self.positions:
            lines.append(f"Open bot positions found: {len(self.positions)}")
        unlisted = [s.symbol for s in c.pairs if pair_id(s.symbol) not in SUPPORTED_PAIRS]
        if unlisted:
            what = ("trade in both directions at any hour" if p.trade_unlisted
                    else "will NOT trade (set TRADE_UNLISTED_PAIRS=true to allow)")
            lines.append(f"⚠️ No session window in the strategy for {', '.join(unlisted)}: they {what}.")
        lines.append("Send /help to see the commands.")
        lines += ["⚠️ " + w for w in warnings]
        return "\n".join(lines)

    # ── main loop ───────────────────────────────────────────────────────────────────────
    def run(self) -> None:
        self.startup()
        while True:
            self.step()
            self.sleep(self.cfg.poll_seconds)

    def step(self) -> None:
        if not self._ensure_connection():
            self._handle_commands(False)
            return
        if self.sync_positions() is None:
            self._handle_commands(False)
            return
        self._handle_commands(True)
        for ps in self.pairs.values():
            if not ps.enabled:
                continue
            try:
                self._check_new_bar(ps)
            except Exception as e:
                log.exception("Error while handling %s", ps.spec.symbol)
                self.tg.error(f"loop-{ps.spec.symbol}", f"{ps.spec.symbol}: unexpected error: {e}")
        self._heartbeat()

    def _ensure_connection(self) -> bool:
        try:
            ok = self.broker.is_connected()
        except Exception:
            ok = False
        if ok:
            if self.was_disconnected:
                self.was_disconnected = False
                self.tg.send("✅ MT5 connection restored")
            self.connection_failures = 0
            return True
        self.connection_failures += 1
        if not self.was_disconnected:
            self.was_disconnected = True
            self.tg.error("disconnected", "MT5 connection lost, trying to reconnect...", cooldown=0)
        log.warning("MT5 not connected (failure %d)", self.connection_failures)
        try:
            self.broker.shutdown()
            self.broker.connect()
            return False  # the next loop confirms the connection
        except BrokerError as e:
            log.error("Reconnect failed: %s", e)
        if self.connection_failures >= 40:
            self.tg.send("❌ MT5 connection could not be restored, restarting the service.")
            self.tg.flush()
            sys.exit(1)
        return False

    def _heartbeat(self) -> None:
        h = self.cfg.heartbeat_hours
        if h <= 0 or self.clock() - self.last_heartbeat < h * 3600:
            return
        self.last_heartbeat = self.clock()
        acc = self.broker.account_info()
        text = f"💓 APEX ASSIS bot alive | open trades: {len(self.positions)}"
        if acc is not None:
            text += f" | balance {acc.balance:.2f} | equity {acc.equity:.2f} {acc.currency}"
        self.tg.send(text)

    # ── Telegram commands (already checked by the notifier: owner, private chat only) ──────
    def _handle_commands(self, connected: bool) -> None:
        q = getattr(self.tg, "commands", None)
        if q is None:
            return
        while True:
            try:
                raw = q.get_nowait()
            except queue.Empty:
                return
            try:
                self._run_command(raw, connected)
            except Exception as e:
                log.exception("Command '%s' failed", raw.split(" ")[0])
                self.tg.send(f"⚠️ Command {raw.split(' ')[0]} failed: {e}")

    def _run_command(self, raw: str, connected: bool) -> None:
        cmd, _, arg = raw.partition(" ")
        arg = arg.strip()
        log.info("Telegram command: %s", cmd)
        if cmd in ("/start", "/help"):
            self.tg.send(HELP_TEXT)
        elif cmd == "/pause":
            self.paused = True
            self.tg.send("⏸ Paused: no new trades will be opened. Open trades keep their SL/TP. Send /resume to continue.")
        elif cmd == "/resume":
            self.paused = False
            self.tg.send("▶️ Resumed: the bot trades again from the next closed bar.")
        elif not connected:
            self.tg.send("⚠️ MT5 is not connected right now. Try again in a moment.")
        elif cmd == "/status":
            self.tg.send(self._status_text())
        elif cmd in ("/positions", "/trades"):
            self.tg.send(self._positions_text())
        elif cmd == "/close":
            self._cmd_close(arg)
        else:
            self.tg.send("Unknown command. Send /help to see the list.")

    @staticmethod
    def _fmt_time(ts: Optional[int]) -> str:
        if ts is None:
            return "not yet"
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M") + " (server time)"

    def _status_text(self) -> str:
        acc = self.broker.account_info()
        lines = ["🤖 APEX ASSIS bot status", "New trades: " + ("⏸ PAUSED" if self.paused else "▶️ active")]
        if acc is not None:
            lines.append(f"Account {acc.login} @ {acc.server} | Balance {acc.balance:.2f} | "
                         f"Equity {acc.equity:.2f} {acc.currency}")
        limit = self.cfg.max_open_trades or "unlimited"
        lines.append(f"Open trades: {len(self.positions)} (max {limit}, {self.cfg.max_trades_per_pair} per pair)")
        lines.append("Pairs:")
        for ps in self.pairs.values():
            s = ps.spec
            state = f"last bar {self._fmt_time(ps.last_bar_time)}" if ps.enabled else "DISABLED"
            lines.append(f"• {s.symbol} {s.timeframe} {s.lot:g} lot | {state}")
        return "\n".join(lines)

    def _positions_text(self) -> str:
        if not self.positions:
            return "📊 No open trades."
        lines = [f"📊 Open trades ({len(self.positions)})"]
        total = 0.0
        for p in self.positions.values():
            ps = self.pairs.get(p.symbol)
            dg = ps.digits if ps else 5
            d = self._dir(p)
            profit = float(getattr(p, "profit", 0.0) or 0.0)
            total += profit
            lines.append(f"{'🟢' if d == 1 else '🔴'} {p.symbol} {side_name(d)} {p.volume:g} | entry "
                         f"{p.price_open:.{dg}f} | SL {p.sl:.{dg}f} | TP {p.tp:.{dg}f} | P/L {profit:+.2f} | #{p.ticket}")
        lines.append(f"Total P/L: {total:+.2f}")
        return "\n".join(lines)

    def _cmd_close(self, arg: str) -> None:
        parts = arg.split()
        if not parts:
            self.tg.send("Usage: /close SYMBOL (for example /close XAUUSD) or /close all")
            return
        target = parts[0].upper()
        if target == "ALL":
            plist = list(self.positions.values())
            if not plist:
                self.tg.send("No open trades to close.")
                return
            if len(parts) < 2 or parts[1].lower() != "confirm":
                self.tg.send(f"This will close ALL {len(plist)} trade(s) of this bot. "
                             f"Send /close all confirm to do it.")
                return
        else:
            plist = [p for p in self.positions.values() if p.symbol.upper() == target]
            if not plist:
                self.tg.send(f"No open trade of this bot on {parts[0]}.")
                return
        closed, failed = 0, []
        for p in plist:
            self.closing_reason[p.ticket] = "Closed by Telegram command"
            try:
                self.broker.close_position(p, comment="APEX manual close")
                closed += 1
            except BrokerError as e:
                self.closing_reason.pop(p.ticket, None)
                failed.append(f"#{p.ticket} {p.symbol}: {e}")
        self.sync_positions()
        text = f"Close command done: {closed} of {len(plist)} trade(s) closed."
        if failed:
            text += "\n⚠️ Failed:\n" + "\n".join(failed)
        self.tg.send(text)

    # ── positions ───────────────────────────────────────────────────────────────────────
    @staticmethod
    def _dir(position) -> int:
        return 1 if position.type == 0 else -1  # POSITION_TYPE_BUY == 0

    def _track(self, p) -> Dict[str, Any]:
        return {
            "symbol": p.symbol, "dir": self._dir(p), "open": p.price_open, "volume": p.volume,
            "sl": p.sl, "tp": p.tp,
        }

    def sync_positions(self, initial: bool = False) -> Optional[List[Any]]:
        """Refresh positions; alert for positions that disappeared. None = terminal call failed."""
        cur = self.broker.positions(self.cfg.magic)
        if cur is None:
            log.warning("positions_get failed, skipping this cycle")
            return None
        cur_map = {p.ticket: p for p in cur}
        for ticket in list(self.tracked.keys()):
            if ticket not in cur_map:
                self._on_closed(ticket, self.tracked.pop(ticket))
        for ticket, p in cur_map.items():
            t = self.tracked.get(ticket)
            if t is None:
                self.tracked[ticket] = self._track(p)
                if initial:
                    log.info("Found existing position #%s %s %s", ticket, p.symbol, side_name(self._dir(p)))
            else:
                t["sl"] = p.sl
                t["tp"] = p.tp
        self.positions = cur_map
        return cur

    def _on_closed(self, ticket: int, t: Dict[str, Any]) -> None:
        info = None
        for attempt in range(4):
            info = self.broker.closing_info(ticket)
            if info:
                break
            self.sleep(1.0)
        mt5 = self.broker.mt5
        sym = t["symbol"]
        digits = self.pairs[sym].digits if sym in self.pairs else 5
        side = side_name(t["dir"])
        if not info:
            self.closing_reason.pop(ticket, None)
            self.tg.send(f"ℹ️ CLOSED | {sym} {side} | #{ticket}\n(closing details not available yet)", group=True)
            return
        reason = self._reason_text(ticket, t, info, digits)
        profit = info["profit"]
        icon = "✅" if profit > 0 else "🛑" if profit < 0 else "⚪"
        acc = self.broker.account_info()
        cur = acc.currency if acc is not None else ""
        self.tg.send(
            f"{icon} CLOSED | {sym} {side} | {reason}\n"
            f"Entry {t['open']:.{digits}f} → Exit {info['price']:.{digits}f}\n"
            f"P/L: {profit:+.2f} {cur} | #{ticket}", group=True)

    def _reason_text(self, ticket: int, t: Dict[str, Any], info: Dict[str, Any], digits: int) -> str:
        mt5 = self.broker.mt5
        own = self.closing_reason.pop(ticket, None)
        if own:
            return own
        reason = info["reason"]
        if reason == getattr(mt5, "DEAL_REASON_TP", 5):
            return "Take profit hit"
        if reason == getattr(mt5, "DEAL_REASON_SL", 4):
            return "Stop loss hit"
        if reason == getattr(mt5, "DEAL_REASON_SO", 6):
            return "Stop out (margin)"
        if reason in (getattr(mt5, "DEAL_REASON_CLIENT", 0), getattr(mt5, "DEAL_REASON_MOBILE", 1),
                      getattr(mt5, "DEAL_REASON_WEB", 2)):
            return "Closed manually"
        if reason == getattr(mt5, "DEAL_REASON_EXPERT", 3):
            return "Closed by an expert/script"
        return f"Closed (reason {reason})"

    # ── new bar processing ──────────────────────────────────────────────────────────────
    def _check_new_bar(self, ps: PairState) -> None:
        sym, tf = ps.spec.symbol, ps.spec.timeframe
        cur = self.broker.current_bar_time(sym, tf)
        if cur is None:
            return
        if ps.last_bar_time is None:
            ps.last_bar_time = cur
            log.info("%s %s: watching from bar %s (no trade is taken on history)", sym, tf, cur)
            return
        if cur == ps.last_bar_time:
            return
        previous = ps.last_bar_time
        ps.last_bar_time = cur
        if cur < previous:
            return
        try:
            done = self._process_closed_bar(ps, cur)
        except Exception:
            ps.last_bar_time = previous  # retry on the next loop
            raise
        if not done:
            ps.last_bar_time = previous

    def _server_offset(self) -> Optional[float]:
        """Broker server time minus UTC, in seconds."""
        if self.cfg.server_utc_offset_hours is not None:
            return self.cfg.server_utc_offset_hours * 3600.0
        return self.broker.estimate_server_offset(list(self.pairs.keys()))

    @staticmethod
    def _tf_seconds(tf: str) -> int:
        if tf == "MN1":
            return 31 * 86400
        unit = {"M": 60, "H": 3600, "D": 86400, "W": 604800}[tf[0]]
        return unit * int(tf[1:])

    def _process_closed_bar(self, ps: PairState, forming: int) -> bool:
        """Returns False if the data was not usable (the same bar is retried on the next loop)."""
        sym, tf = ps.spec.symbol, ps.spec.timeframe
        data = self.broker.closed_bars(sym, tf, self.cfg.history_bars)
        if data is None:
            log.warning("%s %s: could not read bars, will retry", sym, tf)
            return False
        times, highs, lows, closes, volumes = data
        offset = self._server_offset()
        if offset is None:
            self.tg.error("offset", "Cannot detect the broker server time, so no trades are being taken. "
                                    "Set SERVER_UTC_OFFSET_HOURS (usually 2 or 3).")
            return False
        res = analyze([x - offset for x in times], highs, lows, closes, volumes, pair_id(sym), self.cfg.params)
        log.info("%s %s bar %s close=%.*f state=%s session=%s signal=%+d", sym, tf, times[-1],
                 ps.digits, closes[-1], res.state, res.session, res.direction)
        if res.direction == 0:
            return True
        if forming - times[-1] > 2 * self._tf_seconds(tf):
            log.info("%s: signal ignored, the candle is old (market gap or reconnect)", sym)
            return True
        if self.paused:
            self.tg.send(f"⏸ {side_name(res.direction)} signal on {sym} {tf} ignored: the bot is paused.")
            return True
        if self.sync_positions() is None:
            return False
        self._execute_signal(ps, res)
        return True

    # ── limits ──────────────────────────────────────────────────────────────────────────
    def _today(self) -> Optional[Dict[str, float]]:
        """Trades opened and profit/loss for the current broker day, read from MT5 history."""
        now = self.broker.server_now(list(self.pairs.keys()))
        if now is None:
            return None
        start = now - now % 86400
        deals = self.broker.deals_between(start - 30 * 86400, now + 86400)
        if deals is None:
            return None
        entry_in = getattr(self.broker.mt5, "DEAL_ENTRY_IN", 0)
        ours = {d.position_id for d in deals if d.magic == self.cfg.magic and d.entry == entry_in}
        ours |= set(self.positions.keys())
        today = [d for d in deals if d.position_id in ours and d.time >= start]
        return {
            "trades": len({d.position_id for d in today if d.entry == entry_in}),
            "realized": sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0) for d in today),
            "floating": sum(float(getattr(p, "profit", 0.0) or 0.0) for p in self.positions.values()),
        }

    def _limit_reached(self, sym: str) -> Optional[str]:
        c = self.cfg
        if len([p for p in self.positions.values() if p.symbol == sym]) >= c.max_trades_per_pair:
            return f"max {c.max_trades_per_pair} trade(s) per pair"
        if c.max_open_trades and len(self.positions) >= c.max_open_trades:
            return f"max {c.max_open_trades} open trades"
        if not (c.max_trades_per_day or c.daily_loss_limit_pct):
            return None
        today = self._today()
        acc = self.broker.account_info()
        if today is None or acc is None:
            return "could not read today's history to check the daily limits"
        if c.max_trades_per_day and today["trades"] >= c.max_trades_per_day:
            return f"max {c.max_trades_per_day} trades per day"
        loss = -(today["realized"] + today["floating"])
        start_balance = acc.balance - today["realized"]
        if c.daily_loss_limit_pct and loss >= start_balance * c.daily_loss_limit_pct / 100.0:
            return f"daily loss limit of {c.daily_loss_limit_pct:g}%"
        return None

    # ── execution ───────────────────────────────────────────────────────────────────────
    def _execute_signal(self, ps: PairState, res: Result) -> None:
        sym, tf, d, dg = ps.spec.symbol, ps.spec.timeframe, res.direction, ps.digits
        reason = self._limit_reached(sym)
        if reason:
            self.tg.send(f"ℹ️ {side_name(d)} signal on {sym} skipped: {reason}.")
            return
        info = self.broker.symbol_info(sym)
        tick = self.broker.tick(sym)
        if info is None or tick is None:
            self.tg.error(f"open-{sym}", f"{sym}: no price available, signal not traded.", cooldown=0)
            return
        price = tick.ask if d == 1 else tick.bid
        risk = (price - res.sl) * d
        tp = price + d * risk * self.cfg.rr
        stops = info.trade_stops_level * info.point
        exit_price = tick.bid if d == 1 else tick.ask
        if risk <= 0 or (exit_price - res.sl) * d <= stops or (tp - price) * d <= stops or tp <= 0:
            self.tg.send(f"ℹ️ {side_name(d)} signal on {sym} skipped: stop {res.sl:.{dg}f} is invalid for the "
                         f"current price {price:.{dg}f}.")
            return
        try:
            lot = self.broker.normalize_volume(info, ps.spec.lot)
            before = set(self.positions.keys())
            result = self.broker.open_market(sym, d, lot, res.sl, tp, "APEX ASSIS")
        except BrokerError as e:
            hint = " (algo trading is disabled in the terminal)" if str(RETCODE_AUTOTRADING_DISABLED) in str(e) else ""
            log.error("Order failed for %s: %s", sym, e)
            self.tg.error(f"open-{sym}", f"{side_name(d)} order on {sym} FAILED: {e}{hint}", cooldown=0)
            return

        self.sync_positions()
        new = [p for p in self.positions.values() if p.symbol == sym and p.ticket not in before]
        pos = new[0] if new else None
        fill = pos.price_open if pos is not None else (getattr(result, "price", 0.0) or price)
        ticket = pos.ticket if pos is not None else getattr(result, "order", 0)
        if pos is not None:  # keep the exact R:R if the fill differs from the quoted price
            exact = fill + d * (fill - res.sl) * d * self.cfg.rr
            if abs(exact - pos.tp) > info.point:
                try:
                    self.broker.modify_tp(pos, exact)
                    tp = exact
                except BrokerError as e:
                    log.warning("Could not adjust TP for #%s: %s", ticket, e)
            self.sync_positions()
        self.tg.send(
            f"{'🟢' if d == 1 else '🔴'} {side_name(d)} OPENED | {sym} | {tf}\n"
            f"Lot {lot:g} | Fill {fill:.{dg}f} (breakout level {res.level:.{dg}f})\n"
            f"SL {res.sl:.{dg}f} | TP {tp:.{dg}f}\n"
            f"{res.session} | #{ticket}", group=True)
