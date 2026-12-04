"""Forward returns and daily IC for date-aligned ASX signals."""

from datetime import date, timedelta

import pytest

from asx_financials.asx200_signal import Bar, analyze, binary_spearman


def _days(count: int = 70) -> list[date]:
    return [date(2026, 1, 1) + timedelta(days=i) for i in range(count)]


def _data(
    count: int = 70,
) -> tuple[list[date], dict[date, float], dict[date, Bar]]:
    days = _days(count)
    index = dict.fromkeys(days, 10.0)
    bars = {day: Bar(10.0, 10.0, 100) for day in days}
    return days, index, bars


def test_prior_20_excludes_signal_day_and_cooldown_suppresses_overlap() -> None:
    days, index, bars = _data()
    bars[days[20]] = Bar(10.0, 12.0, 120)
    for day in days[21:41]:
        bars[day] = Bar(12.0, 12.0, 120)
    bars[days[41]] = Bar(14.4, 12.0, 120)
    bars[days[42]] = Bar(12.0, 13.0, 130)
    result = analyze({"AAA": bars}, index, days[0], days[-1])

    assert result.trades[0].signal_date == days[20]
    assert (result.trades[0].entry_date, result.trades[0].exit_date) == (
        days[21], days[41]
    )
    assert result.trades[0].stock_return == pytest.approx(0.2)
    assert result.trades[0].index_return == 0
    assert result.trades[0].excess_return == pytest.approx(0.2)
    assert result.counts["cooldown_signals"] > 0
    assert any(trade.signal_date == days[42] for trade in result.trades)
    assert all(trade.signal_date != days[21] for trade in result.trades)


def test_missing_session_and_open_exclude_trade_without_delaying_execution() -> None:
    days, index, bars = _data(45)
    bars[days[20]] = Bar(10.0, 12.0, 120)
    bars.pop(days[30])
    result = analyze({"AAA": bars}, index, days[0], days[-1])
    assert result.trades == []
    assert result.counts["missing_stock_sessions"] == 1

    bars[days[30]] = Bar(10, 10, 100)
    bars[days[21]] = Bar(None, 10, 100)
    result = analyze({"AAA": bars}, index, days[0], days[-1])
    assert result.trades == []
    assert result.counts["missing_entry"] == 1

    bars[days[21]] = Bar(10, 10, 100)
    index[days[41]] = None
    result = analyze({"AAA": bars}, index, days[0], days[-1])
    assert result.trades == []
    assert result.counts["missing_exit"] == 1


def test_latest_signal_is_pending_entry_not_a_realized_trade() -> None:
    days, index, bars = _data(21)
    bars[days[-1]] = Bar(10, 12, 120)
    result = analyze({"AAA": bars}, index, days[0], days[-1])
    assert result.latest_signals == ["AAA"]
    assert result.counts["pending_entry"] == 1
    assert result.trades == []


def test_binary_ic_uses_unsignaled_stocks_and_tie_aware_ranks() -> None:
    days, index, a = _data(46)
    a[days[20]] = Bar(10, 12, 120)
    a[days[41]] = Bar(12, 10, 100)
    index[days[41]] = 11
    b = dict.fromkeys(days, Bar(10, 10, 100))
    result = analyze({"AAA": a, "BBB": b}, index, days[0], days[-1])
    item = next(row for row in result.daily_ic if row["date"] == days[20])
    assert item["ic"] == pytest.approx(1.0)
    assert item["stocks"] == 2
    assert item["signaled"] == 1
    assert result.trades[0].index_return == pytest.approx(0.1)
    assert binary_spearman([True, False, False], [3, 1, 1]) == pytest.approx(1)
    assert binary_spearman([True, False], [1, 1]) is None
    assert binary_spearman([True, True], [2, 1]) is None


def test_volume_spike_requires_prior_60_max_and_five_percent_price_rise() -> None:
    days, index, bars = _data(85)
    for i, day in enumerate(days[:60], 1):
        bars[day] = Bar(10, 10, i)
    bars[days[59]] = Bar(10, 10.5, 61)
    result = analyze({"AAA": bars}, index, days[0], days[-1], "volume_breakout60")
    assert result.counts["raw_signals"] == 0

    bars[days[59]] = Bar(10, 10, 60)
    bars[days[60]] = Bar(10, 10.5, 60)
    result = analyze({"AAA": bars}, index, days[0], days[-1], "volume_breakout60")
    assert result.counts["raw_signals"] == 0

    bars[days[60]] = Bar(10, 10.49, 61)
    result = analyze({"AAA": bars}, index, days[0], days[-1], "volume_breakout60")
    assert result.counts["raw_signals"] == 0

    bars[days[60]] = Bar(10, 10.5, 61)
    result = analyze({"AAA": bars}, index, days[0], days[-1], "volume_breakout60")
    assert [trade.signal_date for trade in result.trades] == [days[60]]
    assert result.trades[0].entry_date == days[61]
    assert result.trades[0].exit_date == days[81]
    assert result.hold_sessions == 20


def test_volume_spike_uses_only_the_latest_60_prior_sessions() -> None:
    days, index, bars = _data(85)
    bars[days[0]] = Bar(10, 10, 1000)
    bars[days[61]] = Bar(10, 10.5, 101)
    result = analyze({"AAA": bars}, index, days[0], days[-1], "volume_breakout60")
    assert [trade.signal_date for trade in result.trades] == [days[61]]


def test_volume_spike_warmup_and_missing_bar_reset() -> None:
    days, index, bars = _data(82)
    bars[days[60]] = Bar(10, 10.5, 101)
    result = analyze(
        {"AAA": bars}, {day: index[day] for day in days[60:]},
        days[60], days[-1], "volume_breakout60",
    )
    assert len(result.trades) == 1
    assert result.trades[0].signal_date == days[60]

    bars.pop(days[30])
    result = analyze({"AAA": bars}, index, days[60], days[-1], "volume_breakout60")
    assert result.trades == []
    assert result.counts["raw_signals"] == 0


def test_volume_spike_ties_and_cooldown() -> None:
    days, index, bars = _data(110)
    for i, volume in ((60, 101), (61, 102), (81, 103)):
        bars[days[i]] = Bar(10, 10.5 if i != 61 else 11.1, volume)
    result = analyze({"AAA": bars}, index, days[0], days[-1], "volume_breakout60")
    assert result.counts["raw_signals"] == 3
    assert result.counts["cooldown_signals"] == 1
    assert [trade.signal_date for trade in result.trades] == [days[60], days[81]]


def test_volume_spike_ic_uses_twenty_session_forward_return() -> None:
    days, index, bars = _data(85)
    bars[days[60]] = Bar(10, 10.5, 101)
    bars[days[81]] = Bar(13, 10, 100)
    index[days[81]] = 11
    other = dict.fromkeys(days, Bar(10, 10, 100))
    result = analyze(
        {"AAA": bars, "BBB": other}, index, days[0], days[-1],
        "volume_breakout60",
    )
    assert result.trades[0].exit_date == days[81]
    assert result.trades[0].stock_return == pytest.approx(0.3)
    assert result.trades[0].index_return == pytest.approx(0.1)
    ic = next(row for row in result.daily_ic if row["date"] == days[60])
    assert ic["ic"] == pytest.approx(1.0)
