"""Entry point of the Streamlit app (plan 13): the Market page of the analytics layer, and the Deal Radar, Valuation
and Model Health pages of the price model.

    uv run --group app streamlit run app/streamlit_app.py
"""

import deals
import health
import market
import streamlit as st
import valuation

st.set_page_config(page_title="iPhone Price Radar", page_icon="📱", layout="wide")
page = st.navigation(
    [
        st.Page(market.render, title="Market", icon=":material/monitoring:", url_path="market", default=True),
        st.Page(deals.render, title="Deal radar", icon=":material/sell:", url_path="deals"),
        st.Page(valuation.render, title="Valuation", icon=":material/calculate:", url_path="valuation"),
        st.Page(health.render, title="Model health", icon=":material/monitor_heart:", url_path="model-health"),
    ]
)
page.run()
st.caption(
    "Source code and method: [github.com/pnidatunca/iphone-price-radar](https://github.com/pnidatunca/iphone-price-radar)."
    " The free hosting puts the app to sleep when nobody visits; the first visit then takes a moment."
)
