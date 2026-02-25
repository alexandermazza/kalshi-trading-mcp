"""Kalshi API Client with full trading capabilities."""
import logging
import requests
from typing import Optional, List, Dict
from dataclasses import dataclass
from .auth import KalshiAuth

logger = logging.getLogger(__name__)


@dataclass
class Market:
    """Represents a Kalshi market."""
    ticker: str
    series_ticker: str
    title: str
    status: str
    close_time: str
    yes_bid: Optional[float] = None
    yes_ask: Optional[float] = None
    no_bid: Optional[float] = None
    no_ask: Optional[float] = None
    volume: int = 0
    volume_24h: int = 0
    result: Optional[str] = None
    expiration_time: Optional[str] = None


@dataclass
class OrderResponse:
    """Represents an order response from Kalshi."""
    order_id: str
    ticker: str
    side: str
    action: str
    count: int
    price: float
    status: str
    filled_count: int = 0
    remaining_count: int = 0


class KalshiClient:
    """API client for interacting with Kalshi trading platform."""

    def __init__(self, api_key_id: str, private_key_path: str, base_url: str):
        """
        Initialize the Kalshi API client.

        Args:
            api_key_id: Your Kalshi API key ID
            private_key_path: Path to your RSA private key PEM file
            base_url: API base URL (demo or prod)
        """
        self.base_url = base_url.rstrip('/')
        self.auth = KalshiAuth(api_key_id, private_key_path)
        self.session = requests.Session()

    def _request(self, method: str, path: str, data: dict = None) -> dict:
        """Make an authenticated API request."""
        headers = self.auth.get_headers(method, path)
        url = f"{self.base_url}{path}"

        try:
            if method == 'GET':
                resp = self.session.get(url, headers=headers, timeout=30)
            elif method == 'POST':
                resp = self.session.post(url, headers=headers, json=data, timeout=30)
            elif method == 'DELETE':
                resp = self.session.delete(url, headers=headers, timeout=30)
            else:
                raise ValueError(f"Unsupported method: {method}")

            if not resp.ok:
                logger.error(f"API error {resp.status_code}: {resp.text}")
                return {'error': resp.text, 'status_code': resp.status_code}

            return resp.json() if resp.text else {}

        except requests.exceptions.RequestException as e:
            logger.error(f"Request failed: {e}")
            return {'error': str(e)}

    # ============ Account ============

    def get_balance(self) -> Optional[float]:
        """Get available cash balance in dollars."""
        resp = self._request('GET', '/trade-api/v2/portfolio/balance')
        if 'error' not in resp:
            return resp.get('balance', 0) / 100
        return None

    def get_portfolio_value(self) -> Optional[float]:
        """Get total portfolio value (cash + positions) in dollars."""
        resp = self._request('GET', '/trade-api/v2/portfolio/balance')
        if 'error' not in resp:
            return resp.get('portfolio_value', 0) / 100
        return None

    # ============ Markets ============

    def get_markets(self, series_ticker: str = None, status: str = 'open',
                    limit: int = 100) -> List[Market]:
        """Get list of markets with optional filtering."""
        path = f'/trade-api/v2/markets?status={status}&limit={limit}'
        if series_ticker:
            path += f'&series_ticker={series_ticker}'

        resp = self._request('GET', path)
        markets = []

        for m in resp.get('markets', []):
            markets.append(Market(
                ticker=m['ticker'],
                series_ticker=m.get('series_ticker', ''),
                title=m.get('title', ''),
                status=m.get('status', ''),
                close_time=m.get('close_time', ''),
                yes_bid=m.get('yes_bid'),
                yes_ask=m.get('yes_ask'),
                no_bid=m.get('no_bid'),
                no_ask=m.get('no_ask'),
                volume=m.get('volume', 0),
                volume_24h=m.get('volume_24h') or m.get('volume', 0),
                result=m.get('result'),
                expiration_time=m.get('expiration_time')
            ))

        return markets

    def get_market(self, ticker: str) -> Optional[Market]:
        """Get single market details."""
        resp = self._request('GET', f'/trade-api/v2/markets/{ticker}')
        if 'error' not in resp and 'market' in resp:
            m = resp['market']
            return Market(
                ticker=m['ticker'],
                series_ticker=m.get('series_ticker', ''),
                title=m.get('title', ''),
                status=m.get('status', ''),
                close_time=m.get('close_time', ''),
                yes_bid=m.get('yes_bid'),
                yes_ask=m.get('yes_ask'),
                no_bid=m.get('no_bid'),
                no_ask=m.get('no_ask'),
                volume=m.get('volume', 0),
                volume_24h=m.get('volume_24h') or m.get('volume', 0),
                result=m.get('result'),
                expiration_time=m.get('expiration_time')
            )
        return None

    def get_orderbook(self, ticker: str) -> Dict[str, List]:
        """Get order book for a market."""
        resp = self._request('GET', f'/trade-api/v2/markets/{ticker}/orderbook')
        return {
            'yes': resp.get('yes', []),
            'no': resp.get('no', [])
        }

    # ============ Orders ============

    def place_order(self, ticker: str, side: str, action: str, count: int,
                    order_type: str = 'limit', yes_price: int = None,
                    no_price: int = None) -> Optional[OrderResponse]:
        """Place an order on Kalshi."""
        data = {
            'ticker': ticker,
            'side': side,
            'action': action,
            'count': count,
            'type': order_type
        }

        if order_type == 'limit':
            if yes_price is not None:
                data['yes_price'] = yes_price
            if no_price is not None:
                data['no_price'] = no_price

        resp = self._request('POST', '/trade-api/v2/portfolio/orders', data)

        if 'error' not in resp and 'order' in resp:
            o = resp['order']
            if o['side'] == 'no':
                price = o.get('no_price') or (100 - (o.get('yes_price') or 0)) or 0
            else:
                price = o.get('yes_price') or (100 - (o.get('no_price') or 0)) or 0
            return OrderResponse(
                order_id=o['order_id'],
                ticker=o['ticker'],
                side=o['side'],
                action=o['action'],
                count=o.get('initial_count') or o.get('count', count),
                price=price,
                status=o['status'],
                filled_count=o.get('fill_count') or o.get('filled_count', 0),
                remaining_count=o.get('remaining_count', 0)
            )

        logger.error(f"Order placement failed: {resp}")
        return None

    def cancel_order(self, order_id: str) -> bool:
        """Cancel an order."""
        resp = self._request('DELETE', f'/trade-api/v2/portfolio/orders/{order_id}')
        return 'error' not in resp

    def get_orders(self, status: str = None) -> List[Dict]:
        """Get orders with optional status filter."""
        path = '/trade-api/v2/portfolio/orders'
        if status:
            path += f'?status={status}'
        resp = self._request('GET', path)
        return resp.get('orders', [])

    def get_order(self, order_id: str) -> Optional[Dict]:
        """Get single order details."""
        resp = self._request('GET', f'/trade-api/v2/portfolio/orders/{order_id}')
        return resp.get('order') if 'error' not in resp else None

    # ============ Positions ============

    def get_positions(self) -> List[Dict]:
        """Get all positions."""
        resp = self._request('GET', '/trade-api/v2/portfolio/positions')
        return resp.get('market_positions', [])

    # ============ Fills/Trades ============

    def get_fills(self, ticker: str = None, limit: int = 100) -> List[Dict]:
        """Get trade fills."""
        path = f'/trade-api/v2/portfolio/fills?limit={limit}'
        if ticker:
            path += f'&ticker={ticker}'
        resp = self._request('GET', path)
        return resp.get('fills', [])

    def get_all_fills(self, ticker: str = None, min_ts: int = None, max_ts: int = None) -> List[Dict]:
        """Get ALL fills with cursor pagination."""
        all_fills = []
        cursor = None
        limit = 100

        while True:
            path = f'/trade-api/v2/portfolio/fills?limit={limit}'
            if ticker:
                path += f'&ticker={ticker}'
            if min_ts:
                path += f'&min_ts={min_ts}'
            if max_ts:
                path += f'&max_ts={max_ts}'
            if cursor:
                path += f'&cursor={cursor}'

            resp = self._request('GET', path)
            if 'error' in resp:
                break

            fills = resp.get('fills', [])
            all_fills.extend(fills)

            cursor = resp.get('cursor')
            if not cursor or len(fills) < limit:
                break

        return all_fills

    # ============ Series ============

    def get_series(self, category: str = None, include_volume: bool = True) -> List[Dict]:
        """Get all available series (market templates)."""
        path = '/trade-api/v2/series?include_volume=true' if include_volume else '/trade-api/v2/series'
        if category:
            path += f'&category={category}'
        resp = self._request('GET', path)
        return resp.get('series', [])

    def get_all_open_markets(self, limit: int = 1000) -> List[Market]:
        """Get all open markets across all series."""
        path = f'/trade-api/v2/markets?status=open&limit={limit}'
        resp = self._request('GET', path)
        markets = []

        for m in resp.get('markets', []):
            markets.append(Market(
                ticker=m['ticker'],
                series_ticker=m.get('series_ticker', ''),
                title=m.get('title', ''),
                status=m.get('status', ''),
                close_time=m.get('close_time', ''),
                yes_bid=m.get('yes_bid'),
                yes_ask=m.get('yes_ask'),
                no_bid=m.get('no_bid'),
                no_ask=m.get('no_ask'),
                volume=m.get('volume', 0),
                volume_24h=m.get('volume_24h') or m.get('volume', 0),
                result=m.get('result'),
                expiration_time=m.get('expiration_time')
            ))

        return markets
