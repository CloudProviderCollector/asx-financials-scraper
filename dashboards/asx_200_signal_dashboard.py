"""Read-only price-and-volume signal study for a dated ASX 200 roster."""

from dataclasses import asdict
from datetime import date, timedelta
from statistics import mean, median

import pandas as pd
import streamlit as st
from sqlalchemy import Engine, create_engine

from asx_financials.asx200_signal import (
    Result,
    Strategy,
    analyze,
    load_bars,
    load_index,
    window_end,
)
from asx_financials.config import get_settings
from dashboards.asx_200_dashboard import ROSTER, load_roster


@st.cache_resource
def engine() -> Engine:
    return create_engine(
        get_settings().database_url, pool_pre_ping=True, connect_args={"connect_timeout": 5}
    )


@st.cache_data(ttl=3600)
def study() -> tuple[dict[str, dict[str, str]], Result]:
    return load_study("mean20")


def load_study(strategy: Strategy) -> tuple[dict[str, dict[str, str]], Result]:
    roster = load_roster(ROSTER)
    db = engine()
    dates = load_index(db, date(2000, 1, 1))
    if not dates:
        raise ValueError("No ^AXJO index snapshots are stored.")
    provisional_end = max(dates)
    provisional_start = (pd.Timestamp(provisional_end) - pd.DateOffset(years=5)).date()
    since = (
        provisional_start - timedelta(days=150)
        if strategy == "volume_breakout60"
        else min(dates)
    )
    prices = load_bars(db, roster, since)
    end = window_end(dates, prices)
    if end is None:
        raise ValueError("No roster stock dates overlap the stored ^AXJO snapshots.")
    start = (pd.Timestamp(end) - pd.DateOffset(years=5)).date()
    if start < provisional_start:
        since = (
            start - timedelta(days=150) if strategy == "volume_breakout60" else min(dates)
        )
        prices = load_bars(db, roster, since)
    return roster, analyze(prices, dates, start, end, strategy=strategy)


def render_dashboard(
    roster: dict[str, dict[str, str]], result: Result, *, title: str, signal_description: str
) -> None:
    st.title(title)
    st.caption(
        f"Fixed 200-stock roster: {ROSTER.name}. Window: {result.start} to {result.end}. "
        f"{signal_description} Entry is at the next session's open; exit is at the open "
        f"{result.hold_sessions} "
        f"{'session' if result.hold_sessions == 1 else 'sessions'} after entry. "
        "No overlapping trades in a ticker."
    )
    trades = pd.DataFrame([asdict(trade) for trade in result.trades])
    ic = pd.DataFrame(result.daily_ic)
    st.subheader("Completed individual trades")
    if trades.empty:
        st.info("No completed trades with valid matched stock and index opens.")
    else:
        wins = (trades["stock_return"] > 0).mean()
        excess_wins = (trades["excess_return"] > 0).mean()
        columns = st.columns(4)
        columns[0].metric("Trades", len(trades))
        columns[1].metric("Profitable", f"{wins:.1%}")
        columns[2].metric("Outperformed index", f"{excess_wins:.1%}")
        columns[3].metric("Mean excess return", f"{trades['excess_return'].mean():+.2%}")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Sample": "Stock trades",
                        "Count": len(trades),
                        "Mean return": trades["stock_return"].mean(),
                        "Median return": trades["stock_return"].median(),
                    },
                    {
                        "Sample": "Matched ^AXJO investments",
                        "Count": len(trades),
                        "Mean return": trades["index_return"].mean(),
                        "Median return": trades["index_return"].median(),
                    },
                    {
                        "Sample": "Stock minus index",
                        "Count": len(trades),
                        "Mean return": trades["excess_return"].mean(),
                        "Median return": trades["excess_return"].median(),
                    },
                ]
            ),
            hide_index=True,
        )
        st.subheader("By ticker")
        st.dataframe(
            trades.groupby("ticker", as_index=False).agg(
                trades=("stock_return", "size"),
                mean_stock_return=("stock_return", "mean"),
                mean_excess_return=("excess_return", "mean"),
            ),
            hide_index=True,
        )
        st.subheader("By entry year")
        dated_trades = trades.assign(year=pd.to_datetime(trades["entry_date"]).dt.year)
        st.dataframe(
            dated_trades.groupby("year", as_index=False).agg(
                trades=("stock_return", "size"),
                mean_stock_return=("stock_return", "mean"),
                mean_index_return=("index_return", "mean"),
                mean_excess_return=("excess_return", "mean"),
            ),
            hide_index=True,
        )
        st.subheader("Individual completed trades")
        st.dataframe(trades, hide_index=True)

    st.subheader("Binary-signal information coefficient")
    if ic.empty:
        st.info("No dates with both signaled and unsignaled stocks and valid forward returns.")
    else:
        st.metric("Mean daily Spearman IC", f"{mean(ic['ic']):+.3f}")
        st.caption(
            f"{len(ic)} usable dates; median IC {median(ic['ic']):+.3f}; "
            f"{result.counts['ic_stock_observations']} forward stock observations across "
            "all dates. IC uses the raw daily signal, regardless of trade cooldown."
        )
        st.line_chart(ic.set_index("date")["ic"])
        st.dataframe(ic, hide_index=True)

    st.subheader(f"Latest entry-pending candidates ({result.end})")
    if result.latest_signals:
        st.dataframe(
            pd.DataFrame(
                [{"ticker": ticker, "name": roster[ticker]["name"]}
                 for ticker in result.latest_signals]
            ),
            hide_index=True,
        )
    else:
        st.info("No newly qualifying stocks awaiting their next session's open.")
    st.subheader("Coverage and exclusions")
    st.dataframe(
        pd.DataFrame(
            [{"category": key, "count": value} for key, value in sorted(result.counts.items())]
        ),
        hide_index=True,
    )
    st.caption(
        "Missing stock sessions or invalid entry/exit prices are excluded, never forward-filled; "
        "trades without a completed exit are not counted as realized gains. The November 2026 "
        "TradingView/ETF roster is a fixed proxy, not historical index membership: results have "
        "survivorship and membership bias. Raw open/close prices can be distorted by splits; "
        "returns exclude dividends, fees, spreads, slippage and taxes. Date-matched ^AXJO returns "
        "are a price-index benchmark, not an investable total-return fund. A common index return "
        "is subtracted from all stocks on each IC date and does not change their return ranks. "
        "Trade outcomes are not a portfolio equity curve; Sharpe ratio and maximum drawdown "
        "are not defined here."
    )


def main() -> None:
    st.set_page_config(page_title="ASX 200 price and volume signals", layout="wide")
    try:
        roster, result = study()
    except (OSError, ValueError) as exc:
        st.error(str(exc))
        return
    except Exception:
        st.error("Could not read PostgreSQL. Check DATABASE_URL and run Alembic migrations.")
        raise
    render_dashboard(
        roster, result, title="ASX 200 price and volume signals",
        signal_description=(
            "A stock signals when both its close and volume exceed the averages "
            "of its 20 prior sessions."
        ),
    )


if __name__ == "__main__":
    main()
