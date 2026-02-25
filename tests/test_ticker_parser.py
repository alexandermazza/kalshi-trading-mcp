"""Tests for ticker parsing logic."""
from kalshi_trading_mcp.analysis.ticker_parser import parse_ticker, source_predicts_danger


class TestParseTicker:
    def test_bucket_high_nyc(self):
        result = parse_ticker("KXHIGHNY-26FEB05-B34.5")
        assert result["city"] == "NYC"
        assert result["date"] == "2026-02-05"
        assert result["threshold"] == 34.5
        assert result["temp_type"] == "high"
        assert result["is_bucket"] is True

    def test_bucket_low_chi(self):
        result = parse_ticker("KXLOWTCH-26MAR10-B22")
        assert result["city"] == "CHI"
        assert result["date"] == "2026-03-10"
        assert result["threshold"] == 22.0
        assert result["temp_type"] == "low"
        assert result["is_bucket"] is True

    def test_threshold_above(self):
        result = parse_ticker("KXHIGHNY-26FEB05-T40")
        assert result["city"] == "NYC"
        assert result["threshold"] == 40.0
        assert result["is_bucket"] is False
        assert result["direction"] == "above"

    def test_lax_parsing(self):
        result = parse_ticker("KXHIGHLA-26FEB15-B72.5")
        assert result["city"] == "LAX"
        assert result["temp_type"] == "high"

    def test_den_parsing(self):
        result = parse_ticker("KXHIGHDE-26FEB15-B45")
        assert result["city"] == "DEN"

    def test_invalid_ticker(self):
        result = parse_ticker("INVALID")
        assert "error" in result

    def test_phl_parsing(self):
        result = parse_ticker("KXHIGHPH-26FEB20-B38.5")
        assert result["city"] == "PHL"

    def test_hou_parsing(self):
        result = parse_ticker("KXHIGHHO-26FEB20-B55")
        assert result["city"] == "HOU"

    def test_mia_parsing(self):
        result = parse_ticker("KXHIGHMI-26FEB20-B75")
        assert result["city"] == "MIA"

    def test_aus_parsing(self):
        result = parse_ticker("KXHIGHAT-26FEB20-B60")
        assert result["city"] == "AUS"


class TestSourcePredictsDanger:
    def test_bucket_no_below(self):
        # Temp inside bucket = danger for NO side
        assert source_predicts_danger(35.0, 34.5, True, "no", None) is True

    def test_bucket_no_outside(self):
        # Temp well below bucket = safe for NO side
        assert source_predicts_danger(30.0, 34.5, True, "no", None) is False

    def test_threshold_above_yes(self):
        # Temp above threshold = favorable for YES above
        assert source_predicts_danger(45.0, 40.0, False, "yes", "above") is False

    def test_threshold_above_no(self):
        # Temp above threshold = danger for NO above
        assert source_predicts_danger(45.0, 40.0, False, "no", "above") is True
