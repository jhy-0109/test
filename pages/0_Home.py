"""0 Home."""

import streamlit as st
from birthday_common import select_page

select_page("home")
st.switch_page("app.py")
