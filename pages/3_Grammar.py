"""3 Grammar."""

import streamlit as st
from birthday_common import lesson_document, select_page

select_page("grammar", lesson=lesson_document("grammar"))
st.switch_page("app.py")
