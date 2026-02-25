"""Trade safety controls and audit logging.

All limits are configurable via environment variables (see config.py).
"""
import json
import uuid
import logging
from datetime import datetime, date
from pathlib import Path
from typing import Dict, Optional

from kalshi_trading_mcp.config import config
from kalshi_trading_mcp.logging.trade_log import TradeLogger

logger = logging.getLogger(__name__)


class TradeSafetyManager:
    """
    Manages trade safety controls:
    - Maximum order size limits
    - Daily trading limits
    - Confirmation flow
    - Audit logging
    """

    def __init__(self):
        self.trade_logger = TradeLogger(config.LOG_DIR)

        self.pending_orders: Dict[str, dict] = {}
        self.daily_totals: Dict[str, float] = {}
        self.daily_ticker_entries: Dict[str, set] = {}

        # Load limits from config
        self.max_order_size = config.MCP_MAX_ORDER_SIZE
        self.daily_limit = config.MCP_DAILY_LIMIT
        self.max_contracts = config.MCP_MAX_CONTRACTS
        self.cash_reserve = config.CASH_RESERVE
        self.max_no_price = config.MAX_NO_PRICE
        self.max_entries_per_ticker = config.MAX_ENTRIES_PER_TICKER
        self.disabled_cities = config.DISABLED_CITIES
        self.no_only_strategy = config.NO_ONLY_STRATEGY

        logger.info(f"Safety limits: max_order=${self.max_order_size}, "
                     f"daily=${self.daily_limit}, contracts={self.max_contracts}")

    def check_order(self, ticker: str, side: str, count: int,
                    price_cents: int, client, action: str = "buy") -> dict:
        """Check if an order passes safety controls."""
        is_weather = 'KXHIGH' in ticker or 'KXLOW' in ticker

        # Block YES buys on weather markets (configurable NO-only strategy)
        if self.no_only_strategy and is_weather and side == 'yes' and action == 'buy':
            return {
                "allowed": False,
                "reason": "YES buys blocked on weather markets (NO-only strategy).",
                "limits": {"policy": "NO_ONLY"}
            }

        # Hard-block disabled cities
        if is_weather and action == 'buy' and self.disabled_cities:
            ticker_upper = ticker.upper()
            for disabled_city in self.disabled_cities:
                if disabled_city in ticker_upper:
                    return {
                        "allowed": False,
                        "reason": f"City {disabled_city} is disabled. Set DISABLED_CITIES env var to re-enable.",
                        "limits": {"policy": "CITY_DISABLED", "city": disabled_city}
                    }

        # Per-ticker daily cap
        if is_weather and action == 'buy':
            today = date.today().isoformat()
            today_tickers = self.daily_ticker_entries.get(today, set())
            if ticker in today_tickers:
                return {
                    "allowed": False,
                    "reason": f"Already traded {ticker} today (max {self.max_entries_per_ticker} entry per ticker per day)",
                    "limits": {"policy": "TICKER_DAILY_CAP", "ticker": ticker}
                }

        # Hard NO price cap (payoff asymmetry protection)
        if is_weather and side == 'no' and price_cents > self.max_no_price:
            return {
                "allowed": False,
                "reason": f"NO price {price_cents}c exceeds max {self.max_no_price}c (at {price_cents}c need {price_cents}% WR to break even)",
                "limits": {"max_no_price": self.max_no_price}
            }

        order_cost = count * price_cents / 100

        # Check max order size
        if order_cost > self.max_order_size:
            return {
                "allowed": False,
                "reason": f"Order cost ${order_cost:.2f} exceeds max ${self.max_order_size:.2f}",
                "limits": {"max_order_size": self.max_order_size}
            }

        # Check max contracts
        if count > self.max_contracts:
            return {
                "allowed": False,
                "reason": f"Contract count {count} exceeds max {self.max_contracts}",
                "limits": {"max_contracts": self.max_contracts}
            }

        # Check daily limit
        today = date.today().isoformat()
        daily_spent = self.daily_totals.get(today, 0)
        if daily_spent + order_cost > self.daily_limit:
            return {
                "allowed": False,
                "reason": f"Would exceed daily limit (spent: ${daily_spent:.2f}, limit: ${self.daily_limit:.2f})",
                "limits": {
                    "daily_limit": self.daily_limit,
                    "daily_spent": daily_spent,
                    "daily_remaining": self.daily_limit - daily_spent
                }
            }

        # Check account balance with cash reserve
        balance = client.get_balance()
        if balance is None or balance < order_cost:
            return {
                "allowed": False,
                "reason": f"Insufficient balance (${balance:.2f}) for order (${order_cost:.2f})",
                "limits": {"current_balance": balance}
            }

        available = balance - self.cash_reserve
        if available < order_cost:
            return {
                "allowed": False,
                "reason": f"Cash reserve violation: ${balance:.2f} - ${self.cash_reserve:.0f} reserve = ${available:.2f} available, need ${order_cost:.2f}",
                "limits": {"current_balance": balance, "cash_reserve": self.cash_reserve, "available": round(available, 2)}
            }

        return {
            "allowed": True,
            "daily_remaining": round(self.daily_limit - daily_spent, 2),
            "position_remaining": round(self.max_order_size - order_cost, 2),
            "cash_after_trade": round(balance - order_cost, 2)
        }

    def create_pending_order(self, ticker: str, side: str, count: int,
                             price_cents: int, action: str = "buy",
                             analysis_summary: str = None,
                             forecast_edge: float = None,
                             forecast_probability: float = None,
                             market_probability: float = None) -> str:
        """Create a pending order awaiting confirmation."""
        confirmation_id = str(uuid.uuid4())[:8]

        self.pending_orders[confirmation_id] = {
            "ticker": ticker,
            "side": side,
            "action": action,
            "count": count,
            "price_cents": price_cents,
            "analysis_summary": analysis_summary,
            "forecast_edge": forecast_edge,
            "forecast_probability": forecast_probability,
            "market_probability": market_probability,
            "created_at": datetime.now().isoformat(),
            "status": "pending"
        }

        logger.info(f"Created pending order {confirmation_id}: {action.upper()} {side.upper()} {count}x {ticker} @ {price_cents}c")
        return confirmation_id

    def get_pending_order(self, confirmation_id: str) -> Optional[dict]:
        """Get a pending order by ID."""
        pending = self.pending_orders.get(confirmation_id)
        if pending and pending.get('status') == 'pending':
            return pending
        return None

    def cancel_pending_order(self, confirmation_id: str):
        """Cancel a pending order."""
        if confirmation_id in self.pending_orders:
            self.pending_orders[confirmation_id]['status'] = 'cancelled'
            logger.info(f"Cancelled pending order {confirmation_id}")

    def log_executed_trade(self, confirmation_id: str, order_id: str,
                           pending_order: dict, result, client=None) -> None:
        """Log an executed trade to the audit file."""
        today = date.today().isoformat()
        order_cost = pending_order['count'] * pending_order['price_cents'] / 100

        # Update daily total
        self.daily_totals[today] = self.daily_totals.get(today, 0) + order_cost

        # Track ticker for per-ticker daily cap
        ticker = pending_order['ticker']
        if today not in self.daily_ticker_entries:
            self.daily_ticker_entries[today] = set()
        self.daily_ticker_entries[today].add(ticker)

        # Update pending order status
        self.pending_orders[confirmation_id]['status'] = 'executed'
        self.pending_orders[confirmation_id]['order_id'] = order_id

        # Write to trade log
        self.trade_logger.log_trade(confirmation_id, order_id, pending_order, result)

        logger.info(f"Executed: {order_id} - {pending_order['side'].upper()} "
                     f"{pending_order['count']}x {pending_order['ticker']} @ {pending_order['price_cents']}c")

    def log_failed_trade(self, confirmation_id: str, error: str) -> None:
        """Log a failed trade attempt."""
        if confirmation_id in self.pending_orders:
            self.pending_orders[confirmation_id]['status'] = 'failed'
            self.pending_orders[confirmation_id]['error'] = error

        self.trade_logger.log_failed(confirmation_id, error)
        logger.error(f"Trade failed: {confirmation_id} - {error}")
