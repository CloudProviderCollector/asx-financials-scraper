"""Read-only, date-aligned ASX 200 price/volume signal analysis."""

from collections import Counter, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from statistics import mean
from typing import Literal

from sqlalchemy import Engine, bindparam, select, text

from asx_financials.infrastructure.persistence.schema import daily_prices

LOOKBACK = 20
HOLD = 20
VOLUME_LOOKBACK = 60
PRICE_INCREASE = 1.05
Strategy = Literal["mean20", "volume_breakout60"]


@dataclass(frozen=True)
class Bar:
    open: float | None
    close: float | None
    volume: int | None


@dataclass(frozen=True)
class Trade:
    ticker: str
    signal_date: date
    entry_date: date
    exit_date: date
    entry_open: float
    exit_open: float
    stock_return: float
    index_return: float
    excess_return: float


@dataclass
class Result:
    start: date
    end: date
    hold_sessions: int
    trades: list[Trade] = field(default_factory=list)
    daily_ic: list[dict[str, date | float | int]] = field(default_factory=list)
    latest_signals: list[str] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)


def valid(value: float | int | None) -> bool:
    return value is not None and 0 < value < float("inf")


def _number(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"Unexpected price value: {value!r}")
    return float(value)


def load_bars(
    engine: Engine, tickers: Iterable[str], since: date
) -> dict[str, dict[date, Bar]]:
    symbols = list(tickers)
    bars: dict[str, dict[date, Bar]] = {ticker: {} for ticker in symbols}
    if not symbols:
        return bars
    query = (
        select(
            daily_prices.c.ticker,
            daily_prices.c.trading_date,
            daily_prices.c.open,
            daily_prices.c.close,
            daily_prices.c.volume,
        )
        .where(
            daily_prices.c.exchange_code == "ASX",
            daily_prices.c.ticker.in_(bindparam("symbols", expanding=True)),
            daily_prices.c.trading_date >= since,
        )
        .order_by(daily_prices.c.trading_date)
    )
    with engine.connect() as connection:
        for ticker, day, opening, close, volume in connection.execute(query, {"symbols": symbols}):
            if not isinstance(ticker, str) or not isinstance(day, date):
                raise ValueError("Invalid daily price ticker or trading date")
            if volume is not None and (isinstance(volume, bool) or not isinstance(volume, int)):
                raise ValueError(f"Invalid volume for {ticker} on {day}")
            bars[ticker][day] = Bar(
                _number(opening),
                _number(close),
                volume,
            )
    return bars


def load_index(engine: Engine, since: date) -> dict[date, float | None]:
    prices: dict[date, float | None] = {}
    with engine.connect() as connection:
        for day, opening in connection.execute(
            text(
                "SELECT session_date, open FROM asx_200_snapshots "
                "WHERE symbol = :symbol AND session_date >= :since ORDER BY session_date"
            ),
            {"symbol": "^AXJO", "since": since},
        ):
            if not isinstance(day, date):
                raise ValueError("Invalid index session date")
            prices[day] = _number(opening)
    return prices


def _rank(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    for pos, index in enumerate(order):
        if pos and values[index] == values[order[pos - 1]]:
            continue
        last = pos + 1
        while last < len(order) and values[order[last]] == values[index]:
            last += 1
        for tied in order[pos:last]:
            ranks[tied] = (pos + 1 + last) / 2
    return ranks


def binary_spearman(signals: list[bool], returns: list[float]) -> float | None:
    if len(signals) != len(returns) or not any(signals) or all(signals):
        return None
    x = _rank([float(signal) for signal in signals])
    y = _rank(returns)
    mx, my = mean(x), mean(y)
    xx = sum((value - mx) ** 2 for value in x)
    yy = sum((value - my) ** 2 for value in y)
    if not xx or not yy:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True)) / (xx * yy) ** 0.5


def _signals(bar: Bar | None, previous: deque[Bar], strategy: Strategy) -> bool:
    if bar is None or not valid(bar.close) or not valid(bar.volume):
        return False
    assert bar.close is not None and bar.volume is not None
    if strategy == "volume_breakout60":
        return (
            len(previous) == VOLUME_LOOKBACK
            and previous[-1].close is not None
            and bar.close >= previous[-1].close * PRICE_INCREASE
            and bar.volume > max(
                item.volume for item in previous if item.volume is not None
            )
        )
    return (
        len(previous) == LOOKBACK
        and bar.close > mean(item.close for item in previous if item.close is not None)
        and bar.volume > mean(item.volume for item in previous if item.volume is not None)
    )


def analyze(
    bars: dict[str, dict[date, Bar]],
    index: dict[date, float | None],
    start: date,
    end: date,
    strategy: Strategy = "mean20",
) -> Result:
    if strategy not in ("mean20", "volume_breakout60"):
        raise ValueError(f"Unknown signal strategy: {strategy}")
    result = Result(start=start, end=end, hold_sessions=HOLD)
    days = sorted(day for day in index if day <= end)
    if not days:
        return result
    per_day: dict[date, list[tuple[bool, float]]] = {day: [] for day in days if start <= day}
    latest = days[-1]
    for ticker, history in sorted(bars.items()):
        previous: deque[Bar] = deque(
            maxlen=VOLUME_LOOKBACK if strategy == "volume_breakout60" else LOOKBACK
        )
        if strategy == "volume_breakout60":
            for prior_day in sorted(day for day in history if day < days[0]):
                prior = history[prior_day]
                if not valid(prior.close) or not valid(prior.volume):
                    previous.clear()
                else:
                    previous.append(prior)
        cooldown = -1
        present = [day in history for day in days]
        prefix = [0]
        for available in present:
            prefix.append(prefix[-1] + int(not available))
        for i, day in enumerate(days):
            bar = history.get(day)
            signal = _signals(bar, previous, strategy)
            if start <= day:
                if bar is None:
                    result.counts["missing_daily_bar"] += 1
                elif not valid(bar.close) or not valid(bar.volume):
                    result.counts["invalid_signal_bar"] += 1
                else:
                    result.counts["stock_sessions"] += 1
                if signal:
                    result.counts["raw_signals"] += 1
                entry, exit_ = i + 1, i + 1 + HOLD
                if exit_ < len(days) and prefix[exit_ + 1] == prefix[entry]:
                    first, last = history[days[entry]], history[days[exit_]]
                    benchmark_first, benchmark_last = index[days[entry]], index[days[exit_]]
                    if all(
                        valid(value)
                        for value in (
                            first.open,
                            last.open,
                            benchmark_first,
                            benchmark_last,
                        )
                    ):
                        assert first.open is not None and last.open is not None
                        assert benchmark_first is not None and benchmark_last is not None
                        stock_return = last.open / first.open - 1
                        index_return = benchmark_last / benchmark_first - 1
                        per_day[day].append((signal, stock_return - index_return))
                if signal:
                    if i < cooldown:
                        result.counts["cooldown_signals"] += 1
                    elif entry >= len(days):
                        result.latest_signals.append(ticker)
                        result.counts["pending_entry"] += 1
                    elif not present[entry] or not valid(
                        history[days[entry]].open
                    ) or not valid(index[days[entry]]):
                        result.counts["missing_entry"] += 1
                    else:
                        cooldown = exit_
                        if day == latest:
                            result.latest_signals.append(ticker)
                        if exit_ >= len(days):
                            result.counts["pending_exit"] += 1
                        elif prefix[exit_ + 1] != prefix[entry]:
                            result.counts["missing_stock_sessions"] += 1
                        else:
                            first, last = history[days[entry]], history[days[exit_]]
                            benchmark_first, benchmark_last = index[days[entry]], index[days[exit_]]
                            if not valid(last.open) or not valid(benchmark_last):
                                result.counts["missing_exit"] += 1
                            else:
                                assert first.open is not None and last.open is not None
                                assert benchmark_first is not None and benchmark_last is not None
                                stock_return = last.open / first.open - 1
                                index_return = benchmark_last / benchmark_first - 1
                                result.trades.append(
                                    Trade(
                                        ticker, day, days[entry], days[exit_],
                                        first.open, last.open, stock_return, index_return,
                                        stock_return - index_return,
                                    )
                                )
            if bar is None or not valid(bar.close) or not valid(bar.volume):
                previous.clear()
            else:
                previous.append(bar)
    for day, pairs in per_day.items():
        if pairs:
            result.counts["ic_stock_observations"] += len(pairs)
        ic = binary_spearman([signal for signal, _ in pairs], [ret for _, ret in pairs])
        if ic is not None:
            result.daily_ic.append(
                {"date": day, "ic": ic, "stocks": len(pairs),
                 "signaled": sum(signal for signal, _ in pairs)}
            )
        else:
            result.counts["ic_dates_unavailable"] += 1
    return result


def window_end(index: dict[date, float | None], bars: dict[str, dict[date, Bar]]) -> date | None:
    stock_days = {day for history in bars.values() for day in history}
    return max((day for day in index if day in stock_days), default=None)


def warmup_start(start: date) -> date:
    return start - timedelta(days=90)
