"""FilingLens dashboard (Streamlit). Tabs are filled in during phases 1-4."""

import streamlit as st

from filinglens import __version__

st.set_page_config(page_title="FilingLens", layout="wide")
st.title("FilingLens")
st.caption(f"AI copilot over SEC filings · v{__version__}")

ask, company, changes = st.tabs(["Ask", "Company", "What changed"])
with ask:
    st.info("Ask questions about filings: arrives in phase 1.")
with company:
    st.info("Financial trends and risk counts: arrives in phase 2.")
with changes:
    st.info("What-changed reports: arrives in phase 3.")
