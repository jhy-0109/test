"""5 Activity 2 Reading Writing."""

import streamlit as st
from birthday_common import lesson_document, select_page

select_page("activity2", lesson=lesson_document("activity2"))
st.switch_page("app.py")
