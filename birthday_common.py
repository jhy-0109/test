import base64
import binascii
from datetime import datetime, timezone
import csv
import hmac
import io
import os
import re
import unicodedata
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from storage import connect, dashboard_rows, register_student, save_snapshot, sign_in, student_snapshots

ROOT = Path(__file__).resolve().parent


def setting(name, default=""):
    try:
        return str(st.secrets.get(name, os.getenv(name, default)))
    except FileNotFoundError:
        return os.getenv(name, default)


MAX_AUDIO_BYTES = 3 * 1024 * 1024
AUDIO_TYPES = {
    "audio/webm": lambda data: data.startswith(b"\x1a\x45\xdf\xa3"),
    "audio/ogg": lambda data: data.startswith(b"OggS"),
    "audio/mp4": lambda data: data[4:8] == b"ftyp",
    "audio/wav": lambda data: data.startswith(b"RIFF") and data[8:12] == b"WAVE",
}


def init_work_table(engine):
    blob_type = "BYTEA" if engine.dialect.name == "postgresql" else "BLOB"
    with engine.begin() as connection:
        connection.execute(text(f"""
            CREATE TABLE IF NOT EXISTS birthday_submitted_work (
                class_id VARCHAR(24) NOT NULL, student_id VARCHAR(24) NOT NULL,
                work_id VARCHAR(80) NOT NULL, kind VARCHAR(8) NOT NULL,
                label VARCHAR(140) NOT NULL, mime VARCHAR(32) NOT NULL,
                created_at VARCHAR(40) NOT NULL, body {blob_type} NOT NULL,
                PRIMARY KEY (class_id, student_id, work_id)
            )
        """))


def store_student_work(engine, student, event):
    work_id = event.get("work_id")
    if not isinstance(work_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", work_id):
        return False
    body = event.get("body")
    if not isinstance(body, str):
        return False
    kind = event.get("kind")
    if kind == "writing":
        body = body.strip()
        if not body or len(body) > 12000:
            return False
        mime, content = "text/plain", body.encode("utf-8")
    elif kind == "audio":
        mime = event.get("mime")
        if not isinstance(mime, str):
            return False
        mime = {"video/webm": "audio/webm", "video/mp4": "audio/mp4"}.get(mime, mime)
        if mime not in AUDIO_TYPES or len(body) > 4 * MAX_AUDIO_BYTES // 3:
            return False
        try:
            content = base64.b64decode(body, validate=True)
        except (ValueError, binascii.Error):
            return False
        if not content or len(content) > MAX_AUDIO_BYTES or not AUDIO_TYPES[mime](content):
            return False
    else:
        return False
    label = str(event.get("label", ""))[:140]
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO birthday_submitted_work
            (class_id,student_id,work_id,kind,label,mime,created_at,body)
            VALUES (:class_id,:student_id,:work_id,:kind,:label,:mime,:created_at,:body)
            ON CONFLICT (class_id,student_id,work_id) DO NOTHING
        """), {
            "class_id": student["class_id"],
            "student_id": student["student_id"],
            "work_id": work_id,
            "kind": kind,
            "label": label,
            "mime": mime,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "body": content,
        })
    return True


def teacher_submissions(engine, rows):
    st.subheader("학생 제출물 · 녹음과 작문")
    students = {(row["반"], row["학번"]): row["이름"] for row in rows}
    chosen = st.selectbox(
        "학생 선택", list(students),
        format_func=lambda key: f"{students[key]} · {key[1]} ({key[0]})",
    )
    selected_kind = st.radio("제출물 유형", ["녹음", "작문"], horizontal=True)
    params = {"class_id": chosen[0], "student_id": chosen[1],
              "kind": "audio" if selected_kind == "녹음" else "writing"}
    with engine.connect() as connection:
        records = connection.execute(text("""
            SELECT work_id,kind,label,created_at FROM birthday_submitted_work
            WHERE class_id=:class_id AND student_id=:student_id AND kind=:kind
            ORDER BY created_at DESC, work_id DESC LIMIT 200
        """), params).mappings().all()
    if not records:
        st.caption(f"이 학생이 제출한 {selected_kind} 기록이 아직 없어요.")
        return
    options = {record["work_id"]: record for record in records}

    def display_label(work_id):
        record = options[work_id]
        kind = "녹음" if record["kind"] == "audio" else "작문"
        return f"{kind} · {record['label']} · {record['created_at']}"

    work_id = st.selectbox("제출 기록 (최근 200개)", list(options), format_func=display_label)
    with engine.connect() as connection:
        record = connection.execute(text("""
            SELECT kind,mime,body FROM birthday_submitted_work
            WHERE class_id=:class_id AND student_id=:student_id AND work_id=:work_id
        """), {**params, "work_id": work_id}).mappings().one_or_none()
    if record is None:
        return
    body = bytes(record["body"])
    if record["kind"] == "audio":
        st.audio(body, format=record["mime"])
    else:
        st.text(body.decode("utf-8", errors="replace"))


@st.cache_resource
def database(url):
    engine = connect(url)
    init_work_table(engine)
    return engine


@st.cache_data
def lesson_document(key):
    return (ROOT / "lessons" / f"{key}.html").read_text(encoding="utf-8")


def select_page(key, *, lesson=None):
    # Streamlit session state is shared across multipage navigation. Keep the
    # requested lesson here; query parameters can be stale after switch_page().
    valid_pages = {"home", "introduction", "vocabulary", "grammar", "activity1", "activity2", "review"}
    if key not in valid_pages:
        key = "home"
    st.session_state["birthday_page"] = (key, lesson)


def teacher(engine):
    st.title("🎁 Birthday English · 교사용")
    if st.button("학생 로그인 화면으로"):
        st.query_params.pop("teacher", None)
        st.session_state.pop("teacher", None)
        st.rerun()
    password = setting("TEACHER_PASSWORD")
    if not password:
        st.info("교사용 화면을 열려면 Secrets에 TEACHER_PASSWORD를 설정해 주세요.")
        return
    if not st.session_state.get("teacher"):
        with st.form("teacher_login"):
            entered = st.text_input("교사용 비밀번호", type="password")
            submitted = st.form_submit_button("로그인")
        if submitted:
            if hmac.compare_digest(entered.encode(), password.encode()):
                st.session_state.teacher = True
                st.rerun()
            st.error("비밀번호를 확인해 주세요.")
        return
    if st.button("로그아웃"):
        st.session_state.teacher = False
        st.rerun()
    st.caption("활동별 최근 저장값입니다. 재제출한 점수는 새 기록으로 갱신됩니다.")
    rows = dashboard_rows(engine)
    groups = sorted({row["반"] for row in rows})
    selected = st.selectbox("반 필터", ["전체", *groups])
    rows = [row for row in rows if selected == "전체" or row["반"] == selected]
    if not rows:
        st.info("아직 저장된 학습 기록이 없어요.")
        return
    columns = list(dict.fromkeys(key for row in rows for key in row))
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    st.metric("학생 수", len(rows))
    st.dataframe(rows, hide_index=True)
    st.download_button("학습 기록 CSV 다운로드",
                       buffer.getvalue().encode("utf-8-sig"), "birthday-learning.csv", "text/csv")
    teacher_submissions(engine, rows)


def show_database_error(stage, error):
    original = getattr(error, "orig", None)
    code = getattr(original, "sqlstate", None) or getattr(original, "sqlite_errorname", None)
    code = code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,40}", code) else type(error).__name__
    reason = ""
    if code == "SQLITE_ERROR":
        message = str(original).lower()
        for pattern, label in (
            ("no such table", "테이블 누락"),
            ("no such column", "컬럼 누락"),
            ("has no column named", "컬럼 누락"),
            ("primary key or unique constraint", "고유 키 불일치"),
            ("foreign key mismatch", "외래 키 불일치"),
            ("syntax error", "SQL 문법 오류"),
        ):
            if pattern in message:
                reason = " · " + label
                break
    if code in {"25006", "42501"} or code.startswith("SQLITE_READONLY"):
        detail = "데이터베이스에 쓰기 권한이 없어요. PostgreSQL은 쓰기 권한이 있는 계정인지, SQLite는 서버에서 파일에 쓸 수 있는지 확인해 주세요."
    elif code.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
        detail = "다른 요청이 데이터베이스를 사용 중이에요. 잠시 후 다시 시도해 주세요."
    elif code in {"3F000", "42P01", "42703"}:
        detail = "학습 기록 테이블 구조를 확인해 주세요."
    else:
        detail = "서버의 데이터베이스 설정을 확인해 주세요."
    st.error(f"{stage} 중 데이터베이스 오류가 발생했어요. {detail}")
    st.caption(f"진단 코드 · {code}{reason}")


def student_login(engine):
    cover = "data:image/webp;base64," + base64.b64encode((ROOT / "cover.webp").read_bytes()).decode("ascii")
    st.html("""
    <style>
    [data-testid="stAppViewContainer"] {
        background: center top / cover no-repeat url("__COVER__") #fff3ec;
    }
    [data-testid="stAppViewContainer"] .block-container {
        max-width: 35rem; min-height:100vh;
        padding: clamp(12rem,38vh,25rem) 1rem 1.5rem;
    }
    [data-testid="stHeader"] { background:transparent; }
    .st-key-entry_card {
        background:#fffaf4ec; border:1px solid #f1d4da;
        border-radius:24px; padding:clamp(14px,3vw,24px);
        box-shadow:0 10px 34px #53263735;
    }
    :root{color-scheme:light}
    @media(max-width:760px){
      .st-key-entry_card, .st-key-entry_card p, .st-key-entry_card label,
      .st-key-entry_card h3, .st-key-entry_card input, .st-key-entry_card button{
        color:#3e2834!important;
      }
      .st-key-entry_card input{background:#fff!important}
      .st-key-entry_card button{background:#f4d4df!important}
    }
    .st-key-entry_card [data-testid="stForm"] {
        background:#ffffff94; border-radius:16px; border-color:#eed1d9;
    }
    @media(max-aspect-ratio:4/5){
        [data-testid="stAppViewContainer"] { background-size:100% auto; }
        [data-testid="stAppViewContainer"] .block-container {padding-top:clamp(10rem,36vh,19rem)}
    }
    </style>
    """.replace("__COVER__", cover))
    with st.container(key="entry_card"):
        st.subheader("학생 입장")
        if st.session_state.pop("registration_finished", False):
            st.session_state.student_entry_mode = "로그인"
            st.success("가입이 완료됐어요. 방금 등록한 학번과 이름으로 로그인하세요.")
        mode = st.radio("학생 입장", ["로그인", "회원가입"],
                        horizontal=True, key="student_entry_mode")
        if mode == "회원가입":
            st.write("처음 사용하는 학생은 학번과 이름을 등록하세요.")
        else:
            st.write("가입한 학번과 이름을 입력하세요.")
        with st.form("student_entry_" + mode):
            student_id = st.text_input("학번", max_chars=24, placeholder="예: 20250008")
            raw_name = st.text_input("이름", max_chars=40, placeholder="예: 김하준")
            submitted = st.form_submit_button("가입하기" if mode == "회원가입" else "로그인",
                                              type="primary")
        if st.button("교사용 학습 데이터", key="open_teacher", width="stretch"):
            st.query_params["teacher"] = "1"
            st.rerun()
    if not submitted:
        return
    class_id = setting("CLASS_ID", "class-1")
    student_id = student_id.strip()
    name = unicodedata.normalize("NFC", " ".join(raw_name.split()))
    if not student_id or not name:
        st.error("학번과 이름을 모두 입력해 주세요.")
        return
    if mode == "회원가입":
        try:
            created = register_student(engine, class_id, student_id, name)
        except SQLAlchemyError as error:
            show_database_error("회원가입 저장", error)
            return
        if not created:
            st.error("이미 가입한 학번이거나 입력 형식이 잘못됐어요. 이미 가입했다면 로그인해 주세요.")
            return
        st.session_state.registration_finished = True
        st.rerun()
    try:
        authenticated = sign_in(engine, class_id, student_id, name)
    except SQLAlchemyError as error:
        show_database_error("로그인 확인", error)
        return
    if not authenticated:
        st.error("등록된 학번과 이름을 확인해 주세요. 처음이라면 회원가입부터 진행하세요.")
        return
    st.session_state.student = {"class_id": class_id, "student_id": student_id, "name": name}
    st.session_state.notice = ""
    st.rerun()


def make_writing_pdf(writing):
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.setTitle("My Birthday Writing")
    # The Korean CID font supports Hangul alongside English and common punctuation.
    font = "HYSMyeongJo-Medium"
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    width, height = A4
    margin = 48
    body_width = width - 2 * margin
    lines = []
    for paragraph in writing.expandtabs(4).splitlines():
        line = ""
        for part in re.findall(r"\S+| +", paragraph):
            if line and pdfmetrics.stringWidth(line + part, font, 12) > body_width:
                lines.append(line.rstrip())
                line = ""
                if part.isspace():
                    continue
            for char in part:
                if line and pdfmetrics.stringWidth(line + char, font, 12) > body_width:
                    lines.append(line)
                    line = ""
                line += char
        lines.append(line.rstrip())
    lines_per_page = 40
    for offset in range(0, len(lines), lines_per_page):
        pdf.setFont("Helvetica-Bold", 18)
        pdf.drawString(margin, height - margin, "My Birthday Writing")
        pdf.setFont(font, 12)
        for index, line in enumerate(lines[offset:offset + lines_per_page]):
            pdf.drawString(margin, height - 84 - index * 17, line)
        pdf.setFont("Helvetica", 9)
        pdf.drawRightString(width - margin, 38, str(offset // lines_per_page + 1))
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def student_app(engine, page, document, routes):
    student = st.session_state.get("student")
    if student is None:
        student_login(engine)
        return

    hub = components.declare_component("birthday_hub_mobile_review", path=str(ROOT / "frontend"))

    st.html("""
    <style>
    [data-testid="stHeader"], #MainMenu, footer { display: none; }
    .st-key-save_writing_pdf {
        position:fixed; bottom:max(12px, env(safe-area-inset-bottom)); right:12px;
        z-index:100; width:max-content; padding:4px; border-radius:12px;
        background:#fff5ee; box-shadow:0 2px 12px #42213844;
    }
    .st-key-save_writing_pdf button {min-height:44px; color:#421e31; background:#fff0e2;}
    [data-testid="stAppViewContainer"] .block-container { max-width: none; padding: 0; }
    iframe[title$="birthday_hub_mobile_review"] { display:block; width:100%; border:0; }
    </style>
    """)
    pdf = st.session_state.get("writing_pdf") if page == "activity1" else None
    if pdf is not None:
        st.download_button(
            "↓ 내 글 PDF 저장",
            data=pdf,
            file_name="My_Birthday_Writing.pdf",
            mime="application/pdf",
            on_click="ignore",
            key="save_writing_pdf",
        )

    event = hub(page=page, document=document,
                review_document=lesson_document("activity1") if page == "review" else None,
                student=student,
                saved_metrics=student_snapshots(engine, student),
                notice=st.session_state.get("notice", ""),
                acknowledged=st.session_state.get("event_id"),
                work_saved=st.session_state.get("work_saved", False),
                writing_pdf_ready=pdf is not None,
                key="birthday_main_mobile_review", default=None)
    if not isinstance(event, dict) or event.get("id") == st.session_state.get("event_id"):
        return
    event_id = event.get("id")
    if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", event_id):
        return
    st.session_state.event_id = event_id
    action = event.get("action")
    st.session_state.notice = ""
    st.session_state.work_saved = False
    try:
        if action == "prepare_pdf":
            st.session_state.pop("writing_pdf", None)
            writing = event.get("writing")
            if isinstance(writing, str) and len(writing) <= 12000 and writing.strip():
                st.session_state.writing_pdf = make_writing_pdf(writing)
        if action == "submit_work":
            st.session_state.work_saved = store_student_work(engine, student, event)
            st.session_state.notice = "제출물을 저장했어요." if st.session_state.work_saved else "제출물을 저장하지 못했어요."
        if action in ("save", "logout", "navigate"):
            snapshots = event.get("snapshots")
            if isinstance(snapshots, dict):
                for key in ("vocabulary", "grammar", "activity1", "activity2"):
                    if key in snapshots:
                        save_snapshot(engine, student, key, snapshots[key])
            if action == "logout":
                st.session_state.pop("writing_pdf", None)
                st.session_state.pop("student", None)
    except SQLAlchemyError:
        st.session_state.notice = "기록을 저장하지 못했어요. 잠시 후 다시 시도해 주세요."
    if action == "logout" and not st.session_state.get("student"):
        st.switch_page(routes["home"])
    if action == "navigate":
        destination = event.get("page")
        if isinstance(destination, str) and destination in routes and destination != page:
            st.switch_page(routes[destination])
    st.rerun()
