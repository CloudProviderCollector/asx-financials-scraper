"""Daily Watch navigation tests."""

from unittest.mock import patch

from dashboards import daily_watch_dashboard


def test_daily_watch_links_to_regression_page() -> None:
    with patch.object(daily_watch_dashboard, "st") as streamlit:
        daily_watch_dashboard.daily_watch()

    streamlit.set_page_config.assert_called_once_with(page_title="Daily Watch", layout="wide")
    streamlit.title.assert_called_once_with("Daily Watch")
    assert streamlit.page_link.call_args_list[0].args == (daily_watch_dashboard.regression_page,)
    assert streamlit.page_link.call_args_list[0].kwargs == {"label": "VEA, Brent linear regression"}
    assert streamlit.page_link.call_args_list[1].args == (daily_watch_dashboard.asx_200_page,)
    assert streamlit.page_link.call_args_list[1].kwargs == {"label": "ASX 200 valuations"}
    assert streamlit.page_link.call_args_list[2].args == (daily_watch_dashboard.asx_signal_page,)
    assert streamlit.page_link.call_args_list[2].kwargs == {
        "label": "ASX 200 price and volume signals"
    }
    assert streamlit.page_link.call_args_list[3].args == (daily_watch_dashboard.volume_spike_page,)
    assert streamlit.page_link.call_args_list[3].kwargs == {"label": "ASX 200 volume spike signals"}
    assert streamlit.page_link.call_args_list[4].args == (daily_watch_dashboard.bond_yields_page,)
    assert streamlit.page_link.call_args_list[4].kwargs == {"label": "Government bond yields"}
    assert streamlit.page_link.call_count == 5


def test_navigation_registers_daily_watch_as_default() -> None:
    with patch.object(daily_watch_dashboard, "st") as streamlit:
        daily_watch_dashboard.main()

    streamlit.Page.assert_called_once_with(
        daily_watch_dashboard.daily_watch, title="Daily Watch", default=True
    )
    streamlit.navigation.assert_called_once_with(
        [
            streamlit.Page.return_value,
            daily_watch_dashboard.regression_page,
            daily_watch_dashboard.asx_200_page,
            daily_watch_dashboard.asx_signal_page,
            daily_watch_dashboard.volume_spike_page,
            daily_watch_dashboard.bond_yields_page,
        ]
    )
    streamlit.navigation.return_value.run.assert_called_once_with()
