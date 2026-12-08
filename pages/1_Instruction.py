"""1 Instruction."""

import streamlit as st
from birthday_common import select_page

select_page("introduction")
st.switch_page("app.py")
