"""JSONL-based trade logging for audit trail and feedback loop."""
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class TradeLogger:
    """Logs executed trades to JSONL files for audit and analysis."""

    def __init__(self, log_dir: Path = None):
        self.log_dir = log_dir or Path.home() / '.kalshi-mcp' / 'logs'
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.trades_file = self.log_dir / 'trades.jsonl'
        self.failed_file = self.log_dir / 'failed_trades.jsonl'

    def log_trade(self, confirmation_id: str, order_id: str,
                  pending_order: dict, result=None) -> None:
        """Log an executed trade."""
        order_cost = pending_order['count'] * pending_order['price_cents'] / 100

        log_entry = {
            "timestamp": datetime.now().isoformat(),
            "confirmation_id": confirmation_id,
            "order_id": order_id,
            "ticker": pending_order['ticker'],
            "side": pending_order['side'],
            "action": pending_order.get('action', 'buy'),
            "count": pending_order['count'],
            "price_cents": pending_order['price_cents'],
            "cost": order_cost,
            "analysis_summary": pending_order.get('analysis_summary'),
            "forecast_edge": pending_order.get('forecast_edge'),
            "forecast_probability": pending_order.get('forecast_probability'),
            "market_probability": pending_order.get('market_probability'),
            "filled_count": result.filled_count if result else 0,
            "status": "executed"
        }

        self._append(self.trades_file, log_entry)
        logger.info(f"Logged trade: {order_id} - {pending_order['side'].upper()} "
                     f"{pending_order['count']}x {pending_order['ticker']} @ {pending_order['price_cents']}c")

    def log_failed(self, confirmation_id: str, error: str) -> None:
        """Log a failed trade attempt."""
        log_entry = {
            "timestamp": datetime.now().isoformat(),
            "confirmation_id": confirmation_id,
            "status": "failed",
            "error": error
        }
        self._append(self.failed_file, log_entry)

    def get_entry_data(self, ticker: str) -> Optional[dict]:
        """Find most recent entry for a ticker (for position drift analysis)."""
        if not self.trades_file.exists():
            return None

        latest = None
        try:
            with open(self.trades_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if entry.get('ticker') == ticker and entry.get('action') == 'buy':
                            latest = entry
                    except json.JSONDecodeError:
                        continue
        except Exception as e:
            logger.warning(f"Could not read trades log: {e}")

        return latest

    def _append(self, filepath: Path, entry: dict) -> None:
        """Append a JSON entry to a JSONL file."""
        try:
            with open(filepath, 'a') as f:
                f.write(json.dumps(entry) + '\n')
        except Exception as e:
            logger.error(f"Could not write to {filepath}: {e}")
