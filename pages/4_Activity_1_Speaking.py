"""4 Activity 1 Speaking."""

import streamlit as st
from birthday_common import lesson_document, select_page

select_page("activity1", lesson=lesson_document("activity1"))
st.switch_page("app.py")
