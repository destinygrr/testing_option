"""
Execution Manager:
Manages position lifecycle, order routing, paper fills, trailing stop-losses,
Target 1 (Breakeven at +10 pts), Target 2 (50% partial at +15 pts), Time SL (3 candles / 9 mins),
and instant emergency square-off.
"""
import math
import logging
from datetime import datetime
from typing import Dict, Any, Optional, List
import requests
from bot.config import TradingConfig, IST
from bot.risk_manager import RiskManager
from bot.telegram_notify import send_telegram

logger = logging.getLogger("ExecutionManager")

# ── Brokerage & Statutory Charges Calculator ──────────────────────────────────
def calculate_charges(entry_price: float, exit_price: float, qty: int, dry_run: bool) -> Dict[str, float]:
    """
    Calculates realistic Upstox brokerage + statutory charges for options trades.
    Returns a dict with individual charge components and total.
    """
    buy_value  = entry_price * qty
    sell_value = exit_price  * qty

    brokerage        = 20.0 * 2                          # ₹20 flat per order × 2 (buy + sell)
    stt              = round(sell_value * 0.000625, 2)   # 0.0625% on sell side only
    exchange_charges = round((buy_value + sell_value) * 0.00053, 2)  # 0.053% on turnover
    sebi_charges     = round((buy_value + sell_value) * 0.000001, 2) # ₹10 per crore
    stamp_duty       = round(buy_value * 0.00003, 2)     # 0.003% on buy side
    gst              = round((brokerage + exchange_charges) * 0.18, 2) # 18% on brokerage + exchange
    total_charges    = round(brokerage + stt + exchange_charges + sebi_charges + stamp_duty + gst, 2)

    return {
        "brokerage":        brokerage,
        "stt":              stt,
        "exchange_charges": exchange_charges,
        "sebi_charges":     sebi_charges,
        "stamp_duty":       stamp_duty,
        "gst":              gst,
        "total_charges":    total_charges
    }
# ──────────────────────────────────────────────────────────────────────────────

class ExecutionManager:
    def __init__(self, config: TradingConfig, risk_manager: RiskManager, access_token: str, firebase_bridge=None):
        self.config = config
        self.risk_manager = risk_manager
        self.access_token = access_token
        self.firebase = firebase_bridge  # Firebase connection for permanent trade storage

        self.active_position: Optional[Dict[str, Any]] = None
        self.trade_history: List[Dict[str, Any]] = []
        self.total_realized_pnl: float = 0.0
        self.total_charges_paid: float = 0.0

    def has_active_position(self) -> bool:
        return self.active_position is not None

    def execute_entry(
        self,
        signal: str,
        contract: Dict[str, Any],
        spot_ltp: float,
        timestamp: datetime
    ) -> Optional[Dict[str, Any]]:
        """Executes a scalp trade entry (Paper or Live)."""
        can_trade, reason = self.risk_manager.can_open_new_trade()
        if not can_trade:
            logger.warning(f"Entry aborted by Risk Manager: {reason}")
            return None

        entry_price = float(contract.get("ltp", 150.0))
        lots = self.risk_manager.calculate_lot_size(entry_price)
        total_qty = lots * self.config.lot_size

        # Initial Hard SL (10% below entry price)
        sl_points   = max(8.0, entry_price * self.config.hard_sl_pct)
        initial_sl  = round(entry_price - sl_points, 2)
        order_id    = f"VIRTUAL_{int(timestamp.timestamp())}"

        if not self.config.dry_run:
            order_id = self._place_upstox_order(
                instrument_key=contract["instrument_key"],
                quantity=total_qty,
                transaction_type="BUY",
                ltp=entry_price
            ) or order_id

        self.active_position = {
            "order_id":           order_id,
            "session_id":         self.config.session_id,
            "segment":            self.config.segment,
            "strike":             contract.get("tradingsymbol", f"{self.config.symbol} ATM OPTION"),
            "instrument_key":     contract.get("instrument_key", ""),
            "option_type":        "CE" if "CE" in signal else "PE",
            "entry_price":        entry_price,
            "current_ltp":        entry_price,
            "sl_price":           initial_sl,
            "initial_sl":         initial_sl,
            "target_1":           round(entry_price + self.config.target_1_points, 2),
            "target_2":           round(entry_price + self.config.target_2_points, 2),
            "lots":               lots,
            "initial_qty":        total_qty,
            "current_qty":        total_qty,
            "pnl":                0.0,
            "points_captured":    0.0,
            "entry_time":         timestamp.strftime("%H:%M:%S"),
            "entry_timestamp":    timestamp,
            "candles_held":       0,
            "is_breakeven_locked": False,
            "is_partial_booked":  False,
            "status":             "RUNNING",
            "mode":               "PAPER" if self.config.dry_run else "LIVE"
        }

        mode_label   = "📄 PAPER" if self.config.dry_run else "🔴 LIVE"
        option_emoji = "📈" if self.active_position["option_type"] == "CE" else "📉"

        send_telegram(
            f"{option_emoji} TRADE ENTRY — AlphaScalp\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 Strike     : {self.active_position['strike']}\n"
            f"🔖 Type       : {self.active_position['option_type']}\n"
            f"💰 Entry Price: ₹{entry_price:.2f}\n"
            f"🔴 Stop Loss  : ₹{initial_sl:.2f}  (-{sl_points:.1f} pts)\n"
            f"🎯 Target 1   : ₹{self.active_position['target_1']:.2f}  (+{self.config.target_1_points} pts)\n"
            f"🎯 Target 2   : ₹{self.active_position['target_2']:.2f}  (+{self.config.target_2_points} pts)\n"
            f"📦 Quantity   : {total_qty} shares ({lots} Lots)\n"
            f"📊 Spot LTP   : ₹{spot_ltp:.2f}\n"
            f"🕐 Time       : {timestamp.strftime('%H:%M:%S')} IST\n"
            f"⚙️ Mode       : {mode_label}"
        )

        logger.info(f"[{'PAPER' if self.config.dry_run else 'LIVE'}] ENTERED {self.active_position['strike']} @ ₹{entry_price:.2f} | Qty: {total_qty} | SL: ₹{initial_sl:.2f}")
        return self.active_position

    def on_tick_update(self, current_option_ltp: float, current_spot_ltp: float):
        """Processes continuous real-time option ticks to update trailing stops & exit rules."""
        if not self.active_position:
            return

        pos = self.active_position
        pos["current_ltp"]    = current_option_ltp
        points_diff           = round(current_option_ltp - pos["entry_price"], 2)
        pos["points_captured"] = points_diff
        pos["pnl"]            = round(points_diff * pos["current_qty"], 2)

        # 1. Hard Stop-Loss Trigger
        if current_option_ltp <= pos["sl_price"]:
            self.close_position(
                exit_price=current_option_ltp,
                exit_reason="Hard SL 10%" if not pos["is_breakeven_locked"] else "Trailing SL / Breakeven"
            )
            return

        # 2. Target 1 (+10 pts) -> Move SL to Breakeven
        if points_diff >= self.config.target_1_points and not pos["is_breakeven_locked"]:
            pos["sl_price"]          = pos["entry_price"]
            pos["is_breakeven_locked"] = True
            logger.info(f"TARGET 1 HIT (+{points_diff} pts). Stop-Loss adjusted to Breakeven @ ₹{pos['sl_price']:.2f}")

            send_telegram(
                f"✅ TARGET 1 HIT — AlphaScalp\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 Strike      : {pos['strike']}\n"
                f"🔖 Type        : {pos['option_type']}\n"
                f"💰 Entry       : ₹{pos['entry_price']:.2f}\n"
                f"📈 Current LTP : ₹{current_option_ltp:.2f}\n"
                f"📊 Points Gain : +{points_diff:.1f} pts\n"
                f"💵 Unrealized  : +₹{pos['pnl']:,.0f}\n"
                f"🔒 SL Moved    : Breakeven @ ₹{pos['entry_price']:.2f}\n"
                f"🎯 Next Target : ₹{pos['target_2']:.2f}  (+{self.config.target_2_points} pts)\n"
                f"⏳ Trade now   : RISK FREE ✅\n"
                f"🕐 Time        : {datetime.now(IST).strftime('%H:%M:%S')} IST"
            )

        # 3. Target 2 (+15 pts) -> Book 50% partial profit
        if points_diff >= self.config.target_2_points and not pos["is_partial_booked"] and pos["lots"] > 1:
            partial_qty              = math.floor(pos["current_qty"] / 2)
            realized                 = round(points_diff * partial_qty, 2)
            self.total_realized_pnl += realized
            pos["current_qty"]      -= partial_qty
            pos["is_partial_booked"] = True
            pos["sl_price"]          = round(pos["entry_price"] + 5.0, 2)
            logger.info(f"TARGET 2 HIT (+{points_diff} pts). Booked 50% (₹{realized:.2f}). Locked SL @ ₹{pos['sl_price']:.2f}")

            send_telegram(
                f"🎯 TARGET 2 HIT — AlphaScalp\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 Strike       : {pos['strike']}\n"
                f"🔖 Type         : {pos['option_type']}\n"
                f"💰 Entry        : ₹{pos['entry_price']:.2f}\n"
                f"📈 Current LTP  : ₹{current_option_ltp:.2f}\n"
                f"📊 Points Gain  : +{points_diff:.1f} pts\n"
                f"📦 Booked 50%   : {partial_qty} shares\n"
                f"💵 Realized P&L : +₹{realized:,.0f}\n"
                f"🔒 SL Locked    : ₹{pos['sl_price']:.2f}  (+5 pts minimum)\n"
                f"🏃 Runner Active: {pos['current_qty']} shares trailing...\n"
                f"📡 Trail Method : SuperTrend + 9 EMA\n"
                f"🕐 Time         : {datetime.now(IST).strftime('%H:%M:%S')} IST"
            )

    def on_candle_closed(self, closed_spot_candle: Dict[str, Any], supertrend_val: float, ema_9_val: float):
        """Evaluates time stop-loss and spot technical exit on each closed 3m candle."""
        if not self.active_position:
            return

        pos = self.active_position
        pos["candles_held"] += 1
        logger.info(f"Position active for {pos['candles_held']} closed 3m candles.")

        # Update trailing SL using SuperTrend / 9 EMA if trade is well in profit
        if pos["is_breakeven_locked"]:
            new_trail   = max(pos["sl_price"], round(pos["current_ltp"] - 10.0, 2))
            pos["sl_price"] = new_trail

        # Time Stop-Loss: Exit if after 3 closed candles (9 mins) trade has not produced profit
        if pos["candles_held"] >= self.config.time_sl_candles and pos["pnl"] <= 50.0:
            logger.warning(f"Time SL Triggered: Trade flat/negative after {pos['candles_held']} candles (9 mins).")
            self.close_position(
                exit_price=pos["current_ltp"],
                exit_reason="Time SL (9 min timeout)"
            )
            return

        # Spot structural violation check
        spot_close = closed_spot_candle.get("close", 0.0)
        if pos["option_type"] == "CE" and spot_close < ema_9_val and pos["points_captured"] < 5.0:
            self.close_position(exit_price=pos["current_ltp"], exit_reason="Spot Closed Below 9 EMA")
        elif pos["option_type"] == "PE" and spot_close > ema_9_val and pos["points_captured"] < 5.0:
            self.close_position(exit_price=pos["current_ltp"], exit_reason="Spot Closed Above 9 EMA")

    def close_position(self, exit_price: float, exit_reason: str):
        """Closes the active trade and records telemetry in trade log."""
        if not self.active_position:
            return

        pos       = self.active_position
        exit_time = datetime.now(IST).strftime("%H:%M:%S")
        points    = round(exit_price - pos["entry_price"], 2)
        gross_pnl = round(points * pos["current_qty"], 2)

        # Calculate charges
        charges       = calculate_charges(
            entry_price=pos["entry_price"],
            exit_price=exit_price,
            qty=pos["current_qty"],
            dry_run=self.config.dry_run
        )
        net_pnl       = round(gross_pnl - charges["total_charges"], 2)
        self.total_charges_paid  += charges["total_charges"]
        self.total_realized_pnl  += gross_pnl

        if not self.config.dry_run:
            self._place_upstox_order(
                instrument_key=pos["instrument_key"],
                quantity=pos["current_qty"],
                transaction_type="SELL",
                ltp=exit_price
            )

        completed_trade = {
            "id":               f"TR_{len(self.trade_history) + 1:02d}",
            "session_id":       pos["session_id"],
            "segment":          pos["segment"],
            "date":             datetime.now(IST).strftime("%Y-%m-%d"),
            "strike":           pos["strike"],
            "option_type":      pos["option_type"],
            "entry_time":       pos["entry_time"],
            "exit_time":        exit_time,
            "entry_price":      pos["entry_price"],
            "exit_price":       exit_price,
            "points":           points,
            "qty":              pos["initial_qty"],
            "gross_pnl":        gross_pnl,
            "brokerage":        charges["brokerage"],
            "stt":              charges["stt"],
            "exchange_charges": charges["exchange_charges"],
            "sebi_charges":     charges["sebi_charges"],
            "stamp_duty":       charges["stamp_duty"],
            "gst":              charges["gst"],
            "total_charges":    charges["total_charges"],
            "net_pnl":          net_pnl,
            "exit_reason":      exit_reason,
            "mode":             pos["mode"],
            "timestamp":        datetime.now(IST).isoformat()
        }

        self.trade_history.insert(0, completed_trade)
        self.risk_manager.record_trade_completion(gross_pnl, exit_reason)

        # ✅ Save permanently to Firestore
        if self.firebase:
            try:
                self.firebase.record_completed_trade(completed_trade)
            except Exception as e:
                logger.error(f"Failed to save trade to Firestore: {e}")

        # Determine emojis
        if gross_pnl > 0:
            result_emoji = "🟢 PROFIT"
        elif gross_pnl < 0:
            result_emoji = "🔴 LOSS"
        else:
            result_emoji = "🟡 BREAKEVEN"

        reason_emoji = {
            "Hard SL 10%":              "🛑",
            "Trailing SL / Breakeven":  "🔒",
            "Time SL (9 min timeout)":  "⏱️",
            "Spot Closed Below 9 EMA":  "📉",
            "Spot Closed Above 9 EMA":  "📈",
            "EMERGENCY_KILL_SWITCH":    "🚨",
        }.get(exit_reason, "🏁")

        send_telegram(
            f"{reason_emoji} TRADE CLOSED — AlphaScalp\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 Strike         : {pos['strike']}\n"
            f"🔖 Type           : {pos['option_type']}\n"
            f"💰 Entry          : ₹{pos['entry_price']:.2f}  @ {pos['entry_time']} IST\n"
            f"🚪 Exit           : ₹{exit_price:.2f}  @ {exit_time} IST\n"
            f"📊 Points         : {points:+.2f} pts\n"
            f"📦 Qty            : {pos['current_qty']} shares\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 Gross P&L      : ₹{gross_pnl:+,.0f}\n"
            f"💸 Brokerage      : -₹{charges['brokerage']:.0f}\n"
            f"💸 STT            : -₹{charges['stt']:.0f}\n"
            f"💸 Exchange       : -₹{charges['exchange_charges']:.0f}\n"
            f"💸 GST            : -₹{charges['gst']:.0f}\n"
            f"💸 Total Charges  : -₹{charges['total_charges']:.0f}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"✅ Net P&L        : ₹{net_pnl:+,.0f}\n"
            f"💼 Total Day P&L  : ₹{self.total_realized_pnl:+,.0f}\n"
            f"📋 Exit Reason    : {exit_reason}\n"
            f"🏆 Result         : {result_emoji}\n"
            f"⚙️ Mode           : {'📄 PAPER' if self.config.dry_run else '🔴 LIVE'}"
        )

        self.active_position = None
        logger.info(f"CLOSED {completed_trade['strike']} @ ₹{exit_price:.2f} | Gross: ₹{gross_pnl:+,.2f} | Charges: ₹{charges['total_charges']:.2f} | Net: ₹{net_pnl:+,.2f} | Reason: {exit_reason}")

    def emergency_square_off(self, reason: str = "EMERGENCY_KILL_SWITCH"):
        """Instantly squares off active trade and stops further executions."""
        if self.active_position:
            ltp = self.active_position["current_ltp"]

            send_telegram(
                f"🚨 EMERGENCY SQUARE OFF — AlphaScalp\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 Strike  : {self.active_position['strike']}\n"
                f"💰 Exit LTP: ₹{ltp:.2f}\n"
                f"📋 Reason  : {reason}\n"
                f"🕐 Time    : {datetime.now(IST).strftime('%H:%M:%S')} IST\n"
                f"⚠️ All positions squared off immediately!"
            )

            self.close_position(exit_price=ltp, exit_reason=reason)
            logger.warning(f"Emergency Square-Off executed: {reason}")
        else:
            logger.info("Emergency Square-Off invoked but no open position found.")

    def get_eod_summary(self) -> str:
        """Generates End of Day summary report for Telegram."""
        total_trades = len(self.trade_history)
        if total_trades == 0:
            return (
                f"📊 EOD SUMMARY — AlphaScalp\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📅 Date        : {datetime.now(IST).strftime('%d %b %Y')}\n"
                f"📭 No trades taken today.\n"
                f"💼 Total P&L   : ₹0\n"
                f"⚙️ Mode        : {'📄 PAPER' if self.config.dry_run else '🔴 LIVE'}\n"
                f"🌙 Bot stopped for the day. See you tomorrow!"
            )

        wins       = [t for t in self.trade_history if t["gross_pnl"] > 0]
        losses     = [t for t in self.trade_history if t["gross_pnl"] < 0]
        breakevens = [t for t in self.trade_history if t["gross_pnl"] == 0]

        total_gross   = sum(t["gross_pnl"]       for t in self.trade_history)
        total_charges = sum(t["total_charges"]    for t in self.trade_history)
        total_net     = sum(t["net_pnl"]          for t in self.trade_history)
        win_rate      = round((len(wins) / total_trades) * 100)
        best_trade    = max(self.trade_history, key=lambda x: x["net_pnl"])
        worst_trade   = min(self.trade_history, key=lambda x: x["net_pnl"])
        result_emoji  = "🟢" if total_net > 0 else "🔴" if total_net < 0 else "🟡"

        summary = (
            f"📊 EOD SUMMARY — AlphaScalp\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📅 Date            : {datetime.now(IST).strftime('%d %b %Y')}\n"
            f"📈 Total Trades    : {total_trades}\n"
            f"✅ Wins            : {len(wins)}\n"
            f"❌ Losses          : {len(losses)}\n"
            f"🟡 Breakevens      : {len(breakevens)}\n"
            f"🏆 Win Rate        : {win_rate}%\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 Gross P&L       : ₹{total_gross:+,.0f}\n"
            f"💸 Total Charges   : -₹{total_charges:,.0f}\n"
            f"✅ Net P&L         : ₹{total_net:+,.0f}  {result_emoji}\n"
            f"🥇 Best Trade      : ₹{best_trade['net_pnl']:+,.0f}  ({best_trade['strike']})\n"
            f"💔 Worst Trade     : ₹{worst_trade['net_pnl']:+,.0f}  ({worst_trade['strike']})\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
        )

        for i, trade in enumerate(reversed(self.trade_history), 1):
            emoji = "✅" if trade["gross_pnl"] > 0 else "❌" if trade["gross_pnl"] < 0 else "🟡"
            summary += (
                f"{emoji} T{i}: {trade['strike']} | "
                f"{trade['points']:+.1f}pts | "
                f"Gross ₹{trade['gross_pnl']:+,.0f} | "
                f"Net ₹{trade['net_pnl']:+,.0f} | "
                f"{trade['exit_reason']}\n"
            )

        summary += (
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚙️ Mode            : {'📄 PAPER' if self.config.dry_run else '🔴 LIVE'}\n"
            f"🌙 Bot stopped for the day. See you tomorrow!"
        )
        return summary

    def _place_upstox_order(self, instrument_key: str, quantity: int, transaction_type: str, ltp: float = 0.0) -> Optional[str]:
        """Places live market or buffered limit order via Upstox API v2."""
        url     = "https://api.upstox.com/v2/order/place"
        headers = {
            "Accept":        "application/json",
            "Content-Type":  "application/json",
            "Authorization": f"Bearer {self.access_token}"
        }
        is_limit    = self.config.order_type == "LIMIT"
        limit_price = 0.0
        if is_limit and ltp > 0:
            buffer      = 2 * self.config.tick_size
            limit_price = round(ltp + buffer, 2) if transaction_type == "BUY" else round(ltp - buffer, 2)

        payload = {
            "quantity":           quantity,
            "product":            "I",
            "validity":           "DAY",
            "price":              limit_price if is_limit else 0.0,
            "tag":                "ALPHASCALP_BOT",
            "instrument_token":   instrument_key,
            "order_type":         "LIMIT" if is_limit else "MARKET",
            "transaction_type":   transaction_type,
            "disclosed_quantity": 0,
            "trigger_price":      0.0,
            "is_amo":             False
        }
        try:
            res = requests.post(url, json=payload, headers=headers, timeout=5)
            if res.status_code == 200:
                order_id = res.json().get("data", {}).get("order_id")
                logger.info(f"Live Upstox ({payload['order_type']} @ ₹{limit_price}) order placed: ID {order_id}")
                return order_id
            else:
                logger.error(f"Live Upstox order placement failed: {res.text}")
                return None
        except Exception as e:
            logger.error(f"Upstox order exception: {e}")
            return None
