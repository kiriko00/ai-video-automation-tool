"""Start the local studio with: uv run streamlit run app.py."""

import streamlit as st

from video_tool.studio import launch

st.set_page_config(page_title="AI Video Automation Tool", page_icon="🎬", layout="wide")
launch()
