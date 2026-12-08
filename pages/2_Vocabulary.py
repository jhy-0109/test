"""2 Vocabulary."""

import streamlit as st
from birthday_common import lesson_document, select_page

select_page("vocabulary", lesson=lesson_document("vocabulary"))
st.switch_page("app.py")
