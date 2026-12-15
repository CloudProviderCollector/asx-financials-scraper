"""Landing page for market dashboards."""

import streamlit as st


def daily_watch() -> None:
    st.set_page_config(page_title="Daily Watch", layout="wide")
    st.title("Daily Watch")
    st.page_link(regression_page, label="VEA, Brent linear regression")
    st.page_link(asx_200_page, label="ASX 200 valuations")
    st.page_link(asx_signal_page, label="ASX 200 price and volume signals")
    st.page_link(volume_spike_page, label="ASX 200 volume spike signals")
    st.page_link(bond_yields_page, label="Government bond yields")


regression_page = st.Page(
    "vea_brent_regression_dashboard.py",
    title="VEA, Brent linear regression",
    url_path="vea-brent-linear-regression",
)
asx_200_page = st.Page(
    "asx_200_dashboard.py",
    title="ASX 200 valuations",
    url_path="asx-200-valuations",
)
asx_signal_page = st.Page(
    "asx_200_signal_dashboard.py",
    title="ASX 200 price and volume signals",
    url_path="asx-200-price-volume-signals",
)
volume_spike_page = st.Page(
    "asx_200_volume_spike_dashboard.py",
    title="ASX 200 volume spike signals",
    url_path="asx-200-volume-spike-signals",
)
bond_yields_page = st.Page(
    "government_bond_yields_dashboard.py",
    title="Government bond yields",
    url_path="government-bond-yields",
)


def main() -> None:
    st.navigation(
        [
            st.Page(daily_watch, title="Daily Watch", default=True),
            regression_page,
            asx_200_page,
            asx_signal_page,
            volume_spike_page,
            bond_yields_page,
        ]
    ).run()


if __name__ == "__main__":
    main()
