import json
import re
from datetime import datetime, timezone

from sqlalchemy import create_engine, text

ID = re.compile(r"[A-Za-z0-9가-힣][A-Za-z0-9가-힣_-]{0,23}")
METRICS = {
    "vocabulary": ("questions", "correct", "reviewed", "seconds"),
    "grammar": ("score", "total", "wh_score", "wh_total", "ord_score",
                "ord_total", "order_score", "order_total", "error_score", "error_total"),
    "activity1": ("reading_score", "writing_completed"),
    "activity2": ("interviews_completed",),
}


LABELS = {
    "vocabulary_questions": "어휘 풀이 수",
    "vocabulary_correct": "어휘 정답 수",
    "vocabulary_reviewed": "복습한 단어 수",
    "vocabulary_seconds": "어휘 학습 시간 (초)",
    "grammar_score": "문법 점수",
    "grammar_total": "문법 배점",
    "grammar_wh_score": "의문사 점수",
    "grammar_wh_total": "의문사 배점",
    "grammar_ord_score": "서수 점수",
    "grammar_ord_total": "서수 배점",
    "grammar_order_score": "어순 점수",
    "grammar_order_total": "어순 배점",
    "grammar_error_score": "오류 찾기 점수",
    "grammar_error_total": "오류 찾기 배점",
    "activity1_reading_score": "Reading 점수 (6점 만점)",
    "activity1_writing_completed": "Writing 기록 있음 (1)",
    "activity2_interviews_completed": "완료 인터뷰 수 (5명)",
}


def connect(url):
    if url.startswith(("postgres://", "postgresql://")):
        url = "postgresql+psycopg://" + url.split("://", 1)[1]
    engine = create_engine(url, pool_pre_ping=True)
    with engine.begin() as connection:
        ensure_schema(connection)
    return engine


def ensure_schema(connection):
    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS birthday_students (
            class_id VARCHAR(24) NOT NULL, student_id VARCHAR(24) NOT NULL,
            salt TEXT NOT NULL, pin_hash TEXT NOT NULL,
            PRIMARY KEY (class_id, student_id)
        )
    """))
    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS birthday_student_names (
            class_id VARCHAR(24) NOT NULL, student_id VARCHAR(24) NOT NULL,
            name VARCHAR(40) NOT NULL,
            PRIMARY KEY (class_id, student_id)
        )
    """))
    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS birthday_snapshots (
            class_id VARCHAR(24) NOT NULL, student_id VARCHAR(24) NOT NULL,
            page VARCHAR(20) NOT NULL, metrics TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY (class_id, student_id, page)
        )
    """))


def register_student(engine, class_id, student_id, name):
    if not (ID.fullmatch(class_id) and ID.fullmatch(student_id)):
        return False
    if not (1 <= len(name) <= 40 and name[0].isalpha()
            and all(char.isalpha() or char in " -'·" for char in name)):
        return False
    params = {"class_id": class_id, "student_id": student_id, "name": name}
    if engine.dialect.name == "sqlite":
        return register_sqlite_student(engine, params)

    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO birthday_students (class_id,student_id,salt,pin_hash)
            VALUES (:class_id,:student_id,'','')
            ON CONFLICT (class_id,student_id) DO NOTHING
        """), params)
        inserted = connection.execute(text("""
            INSERT INTO birthday_student_names (class_id,student_id,name)
            VALUES (:class_id,:student_id,:name)
            ON CONFLICT (class_id,student_id) DO NOTHING
        """), params)
        return inserted.rowcount == 1


def register_sqlite_student(engine, params):
    with engine.begin() as connection:
        # Serialize the existence check and registration, including on older schemas.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        ensure_schema(connection)
        exists = connection.execute(text("""
            SELECT 1 FROM birthday_student_names
            WHERE class_id=:class_id AND student_id=:student_id
            LIMIT 1
        """), params).scalar_one_or_none()
        if exists:
            return False
        connection.execute(text("""
            INSERT INTO birthday_students (class_id,student_id,salt,pin_hash)
            SELECT :class_id,:student_id,'',''
            WHERE NOT EXISTS (
                SELECT 1 FROM birthday_students
                WHERE class_id=:class_id AND student_id=:student_id
            )
        """), params)
        connection.execute(text("""
            INSERT INTO birthday_student_names (class_id,student_id,name)
            VALUES (:class_id,:student_id,:name)
        """), params)
    return True


def sign_in(engine, class_id, student_id, name):
    with engine.connect() as connection:
        saved_name = connection.execute(text("""
            SELECT name FROM birthday_student_names
            WHERE class_id=:class_id AND student_id=:student_id
        """), {"class_id": class_id, "student_id": student_id}).scalar_one_or_none()
    return saved_name is not None and saved_name == name


def save_snapshot(engine, student, page, data):
    if page not in METRICS or not isinstance(data, dict):
        return
    filtered = {key: value for key in METRICS[page]
                if type(value := data.get(key)) is int and 0 <= value <= 10_000_000}
    if not filtered:
        return
    params = {"class_id": student["class_id"], "student_id": student["student_id"],
              "page": page, "metrics": json.dumps(filtered),
              "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO birthday_snapshots VALUES (:class_id,:student_id,:page,:metrics,:updated)
            ON CONFLICT (class_id,student_id,page) DO UPDATE
            SET metrics=excluded.metrics, updated_at=excluded.updated_at
        """), params)


def student_snapshots(engine, student):
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT page, metrics FROM birthday_snapshots
            WHERE class_id=:class_id AND student_id=:student_id
        """), {"class_id": student["class_id"], "student_id": student["student_id"]})
        return {row.page: json.loads(row.metrics) for row in rows}


def dashboard_rows(engine):
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT s.class_id,s.student_id,n.name,p.page,p.metrics,p.updated_at
            FROM birthday_students s LEFT JOIN birthday_student_names n
            ON s.class_id=n.class_id AND s.student_id=n.student_id
            LEFT JOIN birthday_snapshots p
            ON s.class_id=p.class_id AND s.student_id=p.student_id
            ORDER BY s.class_id,s.student_id,p.page
        """)).mappings().all()
    students = {}
    for row in rows:
        key = (row["class_id"], row["student_id"])
        student = students.setdefault(key, {"반": key[0], "학번": key[1], "이름": row["name"] or "", "최근 저장 (UTC)": ""})
        if row["page"]:
            values = json.loads(row["metrics"])
            student.update({
                LABELS[f"{row['page']}_{name}"]: value for name, value in values.items()
                if f"{row['page']}_{name}" in LABELS
            })
            if row["page"] == "vocabulary" and values.get("questions"):
                student["어휘 정답률 (%)"] = round(100 * values.get("correct", 0) / values["questions"], 1)
            if row["page"] == "grammar" and values.get("total"):
                student["문법 정답률 (%)"] = round(100 * values.get("score", 0) / values["total"], 1)
            student["최근 저장 (UTC)"] = max(student["최근 저장 (UTC)"], row["updated_at"])
    return list(students.values())
