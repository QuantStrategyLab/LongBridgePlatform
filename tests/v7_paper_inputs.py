"""Synthetic strategy inputs shared by the V7 paper tests."""

from quant_platform_kit.common.models import PortfolioSnapshot


def _available_inputs(*, high_volatility: bool = False) -> dict[str, object]:
    volatility = 0.60 if high_volatility else 0.20
    snapshot = PortfolioSnapshot(
        as_of="2026-08-26",
        total_equity=100_000.0,
        buying_power=100_000.0,
        positions=(),
        metadata={"market_currency_cash": 100_000.0},
    )
    return {
        "derived_indicators": {
            "soxl": {"price": 80.0, "ma_trend": 70.0},
            "soxx": {
                "price": 80.0,
                "ma_trend": 70.0,
                "realized_volatility_10": volatility,
                "realized_volatility_10_dynamic_threshold": 0.50,
                "realized_volatility_10_dynamic_sample_count": 252.0,
            },
        },
        "portfolio_snapshot": snapshot,
    }
