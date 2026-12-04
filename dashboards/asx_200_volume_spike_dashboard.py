"""Read-only ASX 200 high-volume and rising-price signal study."""

import streamlit as st

from asx_financials.asx200_signal import Result
from dashboards.asx_200_signal_dashboard import load_study, render_dashboard


@st.cache_data(ttl=3600)
def study() -> tuple[dict[str, dict[str, str]], Result]:
    return load_study("volume_breakout60")


def main() -> None:
    st.set_page_config(page_title="ASX 200 volume spike signals", layout="wide")
    try:
        roster, result = study()
    except (OSError, ValueError) as exc:
        st.error(str(exc))
        return
    except Exception:
        st.error("Could not read PostgreSQL. Check DATABASE_URL and run Alembic migrations.")
        raise
    render_dashboard(
        roster, result, title="ASX 200 volume spike signals",
        signal_description=(
            "A stock signals when today's close is at least 5% above the prior "
            "session's close and today's volume strictly exceeds every volume "
            "in its preceding 60 trading sessions. Today's volume is excluded "
            "from the reference."
        ),
    )


if __name__ == "__main__":
    main()
