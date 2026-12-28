/**
 * Default starter source for new Strategy Lab strategies.
 *
 * Keep this aligned with the supported pandas_signal contract:
 * generate(ctx, data) returns one target-weight cross-section per signal day.
 */
export const PANDAS_SIGNAL_STARTER_CODE = `"""Strategy Lab starter using the portable pandas_signal protocol."""
import pandas as pd


def _select_cross_section(bars, count):
    if bars.empty:
        return bars.copy()
    return bars.sort_values(
        ["close", "symbol"], ascending=[False, True]
    ).head(count)


def generate(ctx, data):
    """Daily compatibility callback used by simulation and event backtests."""
    bars = data.bars.reset_index()
    count = min(5, int(ctx.max_positions))
    selected = _select_cross_section(bars, count)
    if selected.empty:
        return pd.DataFrame(columns=["symbol", "target_weight"])

    weight = min(
        float(ctx.max_position_per_stock),
        float(ctx.max_gross) / len(selected),
    )
    return pd.DataFrame(
        {
            "symbol": selected["symbol"].astype(str),
            "target_weight": [weight] * len(selected),
            "reason": "highest close in today's signal cross-section",
        }
    )


def generate_batch(data, config):
    """Optional stateless vectorized callback; return one row per signal date."""
    if data.empty:
        return pd.DataFrame(columns=["trade_date", "symbol", "target_weight"])

    count = min(5, int(config["max_positions"]))
    ordered = data.sort_values(
        ["trade_date", "close", "symbol"], ascending=[True, False, True]
    )
    selected = ordered.groupby("trade_date", sort=True).head(count).copy()
    if selected.empty:
        return pd.DataFrame(columns=["trade_date", "symbol", "target_weight"])

    per_day_count = selected.groupby("trade_date")["symbol"].transform("count")
    selected["target_weight"] = (
        float(config["max_gross"]) / per_day_count
    ).clip(upper=float(config["max_position_per_stock"]))
    selected["reason"] = "highest close in today's signal cross-section"
    return selected[["trade_date", "symbol", "target_weight", "reason"]]
`;
