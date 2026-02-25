"""Tests for probability analysis functions."""
import pytest
from kalshi_trading_mcp.analysis.probability import (
    norm_cdf, bucket_probability, threshold_probability,
    calculate_edge, apply_dampening, maker_fee_impact
)


class TestNormCdf:
    def test_zero(self):
        assert abs(norm_cdf(0) - 0.5) < 0.001

    def test_large_positive(self):
        assert norm_cdf(5.0) > 0.999

    def test_large_negative(self):
        assert norm_cdf(-5.0) < 0.001

    def test_symmetry(self):
        assert abs(norm_cdf(1.0) + norm_cdf(-1.0) - 1.0) < 0.001

    def test_one_sigma(self):
        # P(Z < 1) ≈ 0.8413
        assert abs(norm_cdf(1.0) - 0.8413) < 0.001


class TestBucketProbability:
    def test_centered(self):
        # Forecast right at bucket center should give highest probability
        prob = bucket_probability(35.0, 34.5, 5.0)
        assert 0.1 < prob < 0.5

    def test_far_away(self):
        # Forecast far from bucket = low probability
        prob = bucket_probability(50.0, 34.5, 5.0)
        assert prob < 0.01

    def test_wider_std_higher_prob(self):
        # Higher std dev = more uncertainty = higher bucket probability when far
        narrow = bucket_probability(40.0, 34.5, 3.0)
        wide = bucket_probability(40.0, 34.5, 7.0)
        assert wide > narrow


class TestThresholdProbability:
    def test_above_far(self):
        # Forecast 10F above threshold = very likely above
        prob = threshold_probability(50.0, 40.0, 5.0, "above")
        assert prob > 0.95

    def test_below_far(self):
        # Forecast 10F below threshold = very likely below
        prob = threshold_probability(30.0, 40.0, 5.0, "below")
        assert prob > 0.95

    def test_at_threshold(self):
        # Forecast at threshold = 50/50
        prob = threshold_probability(40.0, 40.0, 5.0, "above")
        assert abs(prob - 0.5) < 0.01


class TestApplyDampening:
    def test_below_threshold(self):
        # Edge below threshold = no dampening
        assert apply_dampening(0.15, 0.18, 0.50) == 0.15

    def test_above_threshold(self):
        # Edge 0.24, threshold 0.18, factor 0.5 → 0.18 + (0.06 * 0.5) = 0.21
        dampened = apply_dampening(0.24, 0.18, 0.50)
        assert abs(dampened - 0.21) < 0.001

    def test_at_threshold(self):
        assert apply_dampening(0.18, 0.18, 0.50) == 0.18


class TestMakerFeeImpact:
    def test_midpoint(self):
        # At 50c, P*(1-P) is maximized, so fee is highest
        fee = maker_fee_impact(50)
        assert fee > 0

    def test_extreme(self):
        # At 95c, fee should be low
        fee_extreme = maker_fee_impact(95)
        fee_mid = maker_fee_impact(50)
        assert fee_extreme < fee_mid

    def test_formula(self):
        # Maker fee = 0.0175 * P * (1-P) where P = price/100
        fee = maker_fee_impact(60)
        expected = 0.0175 * 0.60 * 0.40
        assert abs(fee - expected) < 0.0001
