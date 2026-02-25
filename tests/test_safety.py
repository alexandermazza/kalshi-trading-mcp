"""Tests for trade safety controls."""
import pytest
from unittest.mock import MagicMock

from kalshi_trading_mcp.safety import TradeSafetyManager


@pytest.fixture
def safety():
    return TradeSafetyManager()


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.get_balance.return_value = 200.0
    return client


class TestSafetyChecks:
    def test_order_within_limits(self, safety, mock_client):
        result = safety.check_order(
            ticker="KXHIGHNY-26FEB05-B34.5",
            side="no", count=5, price_cents=55,
            client=mock_client
        )
        assert result["allowed"] is True

    def test_order_exceeds_max_size(self, safety, mock_client):
        result = safety.check_order(
            ticker="KXHIGHNY-26FEB05-B34.5",
            side="no", count=50, price_cents=55,
            client=mock_client
        )
        assert result["allowed"] is False
        assert "exceeds max" in result["reason"].lower()

    def test_order_exceeds_max_contracts(self, safety, mock_client):
        result = safety.check_order(
            ticker="KXHIGHNY-26FEB05-B34.5",
            side="no", count=20, price_cents=10,
            client=mock_client
        )
        assert result["allowed"] is False
        assert "contract count" in result["reason"].lower()

    def test_no_price_cap(self, safety, mock_client):
        result = safety.check_order(
            ticker="KXHIGHNY-26FEB05-B34.5",
            side="no", count=5, price_cents=70,
            client=mock_client
        )
        assert result["allowed"] is False
        assert "exceeds max" in result["reason"].lower()

    def test_yes_blocked_no_only(self, safety, mock_client):
        result = safety.check_order(
            ticker="KXHIGHNY-26FEB05-B34.5",
            side="yes", count=5, price_cents=40,
            client=mock_client, action="buy"
        )
        assert result["allowed"] is False
        assert "NO-only" in result["reason"]

    def test_cash_reserve_enforced(self, safety, mock_client):
        mock_client.get_balance.return_value = 25.0  # Only $5 above $20 reserve
        result = safety.check_order(
            ticker="KXHIGHNY-26FEB05-B34.5",
            side="no", count=10, price_cents=55,  # $5.50 > $5 available
            client=mock_client
        )
        assert result["allowed"] is False
        assert "reserve" in result["reason"].lower()

    def test_sell_bypasses_no_only(self, safety, mock_client):
        result = safety.check_order(
            ticker="KXHIGHNY-26FEB05-B34.5",
            side="yes", count=5, price_cents=40,
            client=mock_client, action="sell"
        )
        # Sell should bypass the NO-only check
        assert result["allowed"] is True


class TestPendingOrders:
    def test_create_and_get(self, safety):
        cid = safety.create_pending_order(
            ticker="KXHIGHNY-26FEB05-B34.5",
            side="no", count=5, price_cents=55
        )
        assert len(cid) == 8
        pending = safety.get_pending_order(cid)
        assert pending is not None
        assert pending["ticker"] == "KXHIGHNY-26FEB05-B34.5"
        assert pending["side"] == "no"

    def test_cancel_pending(self, safety):
        cid = safety.create_pending_order(
            ticker="TEST", side="no", count=1, price_cents=50
        )
        safety.cancel_pending_order(cid)
        assert safety.get_pending_order(cid) is None

    def test_nonexistent_pending(self, safety):
        assert safety.get_pending_order("nonexistent") is None
